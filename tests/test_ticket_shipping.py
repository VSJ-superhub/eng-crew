"""Noticing that a ticket's work has landed on the project's main branch.

A ticket whose run somebody merged by hand used to sit in `in_review` for
ever, holding a WIP slot nothing would ever free. These tests pin the two
ways that merge can be recognised (the run's own commit reachable from the
default branch, and a squash or cherry-pick carrying the run's "Run <id>"
line), the cases that must change nothing, and the path spellings that must
all count as the same project.
"""
from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from eng_crew import autopilot, git_skill, run_marker, shipping, tickets, tracker
from eng_crew.config import Settings


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "tickets.db")
    tracker.close_connection()
    tracker._init_db()
    shipping.forget()
    yield tmp_path
    tracker.close_connection()


# --- fixtures: a real little repository ----------------------------------

def git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", *args], cwd=repo, capture_output=True,
                         encoding="utf-8", errors="replace")
    assert out.returncode == 0, out.stderr
    return str(out.stdout).strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    git(root, "init", "-b", "main")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "config", "user.name", "Test")
    (root / "README.md").write_text("start\n", encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-m", "first")
    return root


def ticket_in_review(project: str, *, title: str = "land the thing") -> int:
    ticket_id = tracker.add_backlog_item(
        title, "the details", project, "", acceptance_criteria="- it works")
    tickets.move(ticket_id, tickets.READY, "tester")
    tickets.move(ticket_id, tickets.IN_PROGRESS, "tester")
    tickets.move(ticket_id, tickets.IN_REVIEW, "builder")
    return int(ticket_id)


def run_line(run_id: int) -> str:
    """The commit line the pipeline writes for this run."""
    marker = (tracker.get_run_detail(run_id) or {}).get("commit_marker") or ""
    return run_marker.commit_line(run_id, "verified", marker)


def run_on_branch(repo: Path, ticket_id: int, *, body: str) -> tuple[int, str]:
    """A run of ``ticket_id`` with its own branch and commit. Returns id, branch."""
    run_id = tracker.create_run("build the thing", str(repo), ticket_id=ticket_id)
    branch = f"ai-team/ticket-{ticket_id}"
    git(repo, "checkout", "-b", branch)
    (repo / f"feature-{ticket_id}.txt").write_text(body, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", f"eng-crew: do the thing\n\n{run_line(run_id)}")
    git(repo, "checkout", "main")
    tracker.update_run_branch(run_id, branch)
    return int(run_id), branch


def status_of(ticket_id: int) -> str:
    return str((tracker.get_backlog_item(ticket_id) or {}).get("status") or "")


def moves(ticket_id: int) -> list[dict[str, Any]]:
    """The status changes, without the notes (a note repeats the status)."""
    return [e for e in tickets.events(ticket_id)
            if e["from_status"] != e["to_status"]]


def statuses(ticket_id: int) -> list[str]:
    return [str(e["to_status"]) for e in moves(ticket_id)]


# --- criterion 1: a direct merge ships the ticket ------------------------

def test_a_run_merged_into_main_ships_the_ticket(db: Path, repo: Path) -> None:
    ticket_id = ticket_in_review(str(repo))
    _, branch = run_on_branch(repo, ticket_id, body="merged by hand\n")
    git(repo, "merge", "--no-ff", "--no-edit", branch)
    sha = git(repo, "rev-parse", branch)

    shipped = shipping.sweep(str(repo), force=True)

    assert [s["ticket_id"] for s in shipped] == [ticket_id]
    assert status_of(ticket_id) == tickets.SHIPPED
    final = moves(ticket_id)[-1]
    assert final["to_status"] == tickets.SHIPPED
    assert final["actor"] == "system"
    assert sha[:12] in final["note"]
    # Through the lifecycle, not around it.
    assert statuses(ticket_id)[-3:] == [tickets.IN_QA, tickets.DONE, tickets.SHIPPED]


def test_a_ticket_already_in_qa_or_done_is_shipped_too(db: Path, repo: Path) -> None:
    ticket_id = ticket_in_review(str(repo))
    run_on_branch(repo, ticket_id, body="done already\n")
    tickets.move(ticket_id, tickets.IN_QA, "reviewer")
    tickets.move(ticket_id, tickets.DONE, "qa")
    git(repo, "merge", "--no-ff", "--no-edit", f"ai-team/ticket-{ticket_id}")

    shipping.sweep(str(repo), force=True)

    assert status_of(ticket_id) == tickets.SHIPPED


# --- criterion 2: a squash or cherry-pick carries the Run line -----------

def test_a_squashed_merge_is_recognised_by_its_run_line(db: Path, repo: Path) -> None:
    ticket_id = ticket_in_review(str(repo))
    run_id, branch = run_on_branch(repo, ticket_id, body="squashed\n")
    # The branch itself is never merged: its content arrives as a new commit
    # on main that keeps the run's trailer, the way a squash merge does.
    (repo / "squashed.txt").write_text("squashed\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", f"squash: do the thing\n\n{run_line(run_id)}")
    landed = git(repo, "rev-parse", "HEAD")
    assert not git_skill.is_contained_in(repo, branch, "main")

    shipping.sweep(str(repo), force=True)

    assert status_of(ticket_id) == tickets.SHIPPED
    assert landed[:12] in moves(ticket_id)[-1]["note"]


def test_a_merge_on_origin_is_seen_before_it_is_pulled(db: Path, repo: Path) -> None:
    ticket_id = ticket_in_review(str(repo))
    _, branch = run_on_branch(repo, ticket_id, body="merged on the host\n")
    git(repo, "update-ref", "refs/remotes/origin/main", branch)

    shipped = shipping.sweep(str(repo), force=True)

    assert [s["branch"] for s in shipped] == ["origin/main"]
    assert status_of(ticket_id) == tickets.SHIPPED


def test_a_merged_ticket_does_not_block_autopilot(
        db: Path, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ticket_id = ticket_in_review(str(repo))
    _, branch = run_on_branch(repo, ticket_id, body="merged\n")
    git(repo, "merge", "--no-ff", "--no-edit", branch)
    shipping.forget()
    monkeypatch.setattr(autopilot, "enabled", lambda path: True)
    monkeypatch.setattr(autopilot, "_usage_limit_hold", lambda cfg: "")

    monkeypatch.setattr(tracker, "list_autopilot_projects",
                        lambda: [{"project_path": str(repo)}])

    [result] = autopilot.sweep(settings=Settings(wip_limit=1))

    assert status_of(ticket_id) == tickets.SHIPPED
    assert result.detail == "no unblocked ticket is ready"


def test_a_longer_run_id_is_not_mistaken_for_this_one(db: Path, repo: Path) -> None:
    ticket_id = ticket_in_review(str(repo))
    run_id, _ = run_on_branch(repo, ticket_id, body="not mine\n")
    # Only a run from before markers is found by its number.
    with tracker._connect() as conn:
        conn.execute("UPDATE runs SET commit_marker='' WHERE id=?", (run_id,))
    (repo / "other.txt").write_text("other\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", f"other work\n\nRun {run_id}7 - verified.")

    assert shipping.sweep(str(repo), force=True) == []
    assert status_of(ticket_id) == tickets.IN_REVIEW


# --- criterion 3: an unmerged ticket is left alone -----------------------

def test_a_ticket_whose_commit_is_not_on_main_is_left_alone(db: Path, repo: Path) -> None:
    ticket_id = ticket_in_review(str(repo))
    run_on_branch(repo, ticket_id, body="still on its branch\n")

    assert shipping.sweep(str(repo), force=True) == []
    assert status_of(ticket_id) == tickets.IN_REVIEW
    assert statuses(ticket_id)[-1] == tickets.IN_REVIEW


def test_a_branch_that_committed_nothing_is_not_a_merge(db: Path, repo: Path) -> None:
    """A run can leave a branch with no commit on it — its tip is then a trunk
    commit, and asking only "is the tip on main?" would read that as shipped.
    """
    ticket_id = ticket_in_review(str(repo))
    run_id = tracker.create_run("build the thing", str(repo), ticket_id=ticket_id)
    git(repo, "branch", f"ai-team/empty-{run_id}")
    tracker.update_run_branch(run_id, f"ai-team/empty-{run_id}")

    assert shipping.sweep(str(repo), force=True) == []
    assert status_of(ticket_id) == tickets.IN_REVIEW


def test_a_ticket_not_in_flight_is_not_touched(db: Path, repo: Path) -> None:
    ticket_id = tracker.add_backlog_item(
        "still a plan", "d", str(repo), "", acceptance_criteria="- it works")
    tickets.move(ticket_id, tickets.READY, "tester")
    _, branch = run_on_branch(repo, ticket_id, body="merged anyway\n")
    git(repo, "merge", "--no-ff", "--no-edit", branch)

    assert shipping.sweep(str(repo), force=True) == []
    assert status_of(ticket_id) == tickets.READY


# --- criterion 5: a broken or missing repo is skipped --------------------

def test_a_project_that_is_not_a_repo_is_skipped(
        db: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    plain = tmp_path / "no-repo"
    plain.mkdir()
    ticket_id = ticket_in_review(str(plain))

    with caplog.at_level("INFO", logger="eng_crew.shipping"):
        assert shipping.sweep(str(plain), force=True) == []

    assert status_of(ticket_id) == tickets.IN_REVIEW
    assert any("no-repo" in r.getMessage() for r in caplog.records)


def test_a_failing_git_command_is_skipped_with_a_log_line(
        db: Path, repo: Path, caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch) -> None:
    ticket_id = ticket_in_review(str(repo))
    _, branch = run_on_branch(repo, ticket_id, body="merged\n")
    git(repo, "merge", "--no-ff", "--no-edit", branch)

    def explode(*a: Any, **kw: Any) -> str | None:
        raise git_skill.GitError("fatal: not a git repository")

    monkeypatch.setattr(git_skill, "rev_parse", explode)

    with caplog.at_level("WARNING", logger="eng_crew.shipping"):
        assert shipping.sweep(str(repo), force=True) == []

    assert status_of(ticket_id) == tickets.IN_REVIEW
    assert any("not a git repository" in r.getMessage() for r in caplog.records)


# --- criterion 4: it runs by itself, rate-limited ------------------------

def test_listing_tickets_runs_the_check_but_only_once_per_interval(
        db: Path, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ticket_id = ticket_in_review(str(repo))
    _, branch = run_on_branch(repo, ticket_id, body="merged\n")
    git(repo, "merge", "--no-ff", "--no-edit", branch)

    calls: list[str] = []
    real = shipping.check_project
    shipping.forget()                  # the setup moves already armed it

    def counted(path: str, **kw: Any) -> list[dict[str, Any]]:
        calls.append(path)
        return real(path, **kw)

    monkeypatch.setattr(shipping, "check_project", counted)

    # Listing a project's tickets is what triggers it — nobody ran a command.
    board = tickets.board(str(repo))
    assert len(calls) == 1
    assert status_of(ticket_id) == tickets.SHIPPED
    assert board["wip"]["in_flight"] == 0

    tickets.board(str(repo))
    tickets.queue(str(repo))
    tickets.roadmap(str(repo))
    assert len(calls) == 1, "a page load must not run git again"

    shipping.forget()
    tickets.queue(str(repo))
    assert len(calls) == 2


def test_the_dashboard_queue_endpoint_runs_the_check(db: Path, repo: Path) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from eng_crew.dashboard.app import app

    ticket_id = ticket_in_review(str(repo))
    _, branch = run_on_branch(repo, ticket_id, body="merged\n")
    git(repo, "merge", "--no-ff", "--no-edit", branch)
    shipping.forget()

    # create_run already registered the project; the dashboard reads it by id.
    project = tracker.get_project_by_path(str(repo)) or {}
    project_id = project.get("id") or tracker.add_project("p", str(repo), "")
    with TestClient(app) as client:
        body = client.get(f"/api/projects/{project_id}/queue").json()

    assert body["wip"]["in_flight"] == 0
    assert [t["status"] for t in body["tickets"] if t["id"] == ticket_id] == [
        tickets.SHIPPED]


def test_the_cli_can_run_the_check_on_demand(db: Path, repo: Path) -> None:
    from typer.testing import CliRunner

    from eng_crew import cli

    ticket_id = ticket_in_review(str(repo))
    _, branch = run_on_branch(repo, ticket_id, body="merged\n")
    shipping.sweep(str(repo))          # arm the rate limiter: nothing merged yet
    git(repo, "merge", "--no-ff", "--no-edit", branch)

    result = CliRunner().invoke(cli.app, ["shipped", str(repo)])

    assert result.exit_code == 0, result.output
    assert str(ticket_id) in result.output
    assert status_of(ticket_id) == tickets.SHIPPED


# --- criterion 6: one project, however its path is spelled ---------------

VARIANTS = ["C:/Users/x/Projects/thing", "C:\\Users\\x\\Projects\\thing",
            "C:/Users/x/Projects/thing/", "C:/Users/x/Projects/thing\\"]


@pytest.mark.parametrize("spelling", VARIANTS)
def test_tickets_are_found_however_the_path_is_spelled(db: Path, spelling: str) -> None:
    ticket_id = ticket_in_review(VARIANTS[0])

    found = tracker.list_project_tickets(spelling)
    assert [t["id"] for t in found] == [ticket_id]
    assert tracker.count_tickets_in_flight(spelling) == 1
    assert tickets.wip(spelling)["in_flight"] == 1


@pytest.mark.parametrize("spelling", VARIANTS)
def test_the_ready_queue_matches_any_spelling(db: Path, spelling: str) -> None:
    ticket_id = tracker.add_backlog_item(
        "queued", "d", VARIANTS[1], "", acceptance_criteria="- it works")
    tickets.move(ticket_id, tickets.READY, "tester")

    assert [t["id"] for t in tracker.list_ready_tickets(spelling)] == [ticket_id]
    assert [t["id"] for t in tickets.queue(spelling)] == [ticket_id]


@pytest.mark.skipif(os.path.normcase("A") != "a",
                    reason="only a case-insensitive filesystem folds case")
def test_a_windows_path_matches_in_any_letter_case(db: Path) -> None:
    ticket_id = ticket_in_review("C:/Users/x/Projects/Thing")

    assert [t["id"] for t in
            tracker.list_project_tickets("c:/users/x/projects/thing")] == [ticket_id]
    assert tracker.count_tickets_in_flight("C:\\USERS\\X\\PROJECTS\\THING") == 1


def test_two_different_projects_still_count_separately(db: Path) -> None:
    first = ticket_in_review("/a/one")
    ticket_in_review("/a/two")

    assert [t["id"] for t in tracker.list_project_tickets("/a/one/")] == [first]
    assert tracker.count_tickets_in_flight("/a/one") == 1
