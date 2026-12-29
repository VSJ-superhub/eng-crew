"""A run's commit is told apart from the same run number on another computer.

Run ids count up per database, so two people who build one shared repository
both have a "Run 12". Each run therefore carries a random marker, stored with
it and written into its commit line, and a run with a marker is matched by that
marker alone. Runs recorded before markers keep matching their legacy
``Run <id> - ...`` commits — but never a line that carries a marker.
"""
from __future__ import annotations

import getpass
import importlib
import re
import socket
import sqlite3
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from eng_crew import git_skill, pipeline, shipping, tickets, tracker

#: What a commit line carries, as a reader of the trunk sees it.
MARKER = re.compile(r"\[eng-crew:([0-9a-f]{24})\]")


def git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", *args], cwd=repo, capture_output=True,
                         encoding="utf-8", errors="replace")
    assert out.returncode == 0, out.stderr
    return str(out.stdout).strip()


def ticket_in_review(project: str) -> int:
    ticket_id = tracker.add_backlog_item(
        "land the thing", "the details", project, "", acceptance_criteria="- it works")
    tickets.move(ticket_id, tickets.READY, "tester")
    tickets.move(ticket_id, tickets.IN_PROGRESS, "tester")
    tickets.move(ticket_id, tickets.IN_REVIEW, "builder")
    return int(ticket_id)


def status_of(ticket_id: int) -> str:
    return str((tracker.get_backlog_item(ticket_id) or {}).get("status") or "")


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "tickets.db")
    tracker.close_connection()
    tracker._init_db()
    shipping.forget()
    yield tmp_path
    tracker.close_connection()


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


def build(repo: Path, ticket_id: int) -> tuple[int, str]:
    """A run of the ticket, committed the way the pipeline commits it."""
    run_id = int(tracker.create_run("build the thing", str(repo), ticket_id=ticket_id))
    branch = f"ai-team/ticket-{ticket_id}"
    git(repo, "checkout", "-b", branch)
    (repo / f"feature-{ticket_id}.txt").write_text("work\n", encoding="utf-8")
    assert pipeline._commit_run_output(
        str(repo), "do the thing", run_id, {"verification_passed": True})
    git(repo, "checkout", "main")
    tracker.update_run_branch(run_id, branch)
    return run_id, branch


def on_main(repo: Path, message: str, name: str = "theirs.txt") -> str:
    (repo / name).write_text(message, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def body(repo: Path, ref: str) -> str:
    return git(repo, "log", "-1", "--format=%B", ref)


def forget_marker(run_id: int) -> None:
    """Make a run look like one recorded before markers existed."""
    with tracker._connect() as conn:
        conn.execute("UPDATE runs SET commit_marker='' WHERE id=?", (run_id,))


# --- criterion 1: another installation's Run 12 is not this one's ------------

def test_another_installations_same_run_number_changes_nothing(
        db: Path, repo: Path) -> None:
    ticket_id = ticket_in_review(str(repo))
    run_id, _ = build(repo, ticket_id)
    # A collaborator's run with the same number, with a marker of its own, and
    # one from before markers: neither is this run's work.
    on_main(repo, f"eng-crew: theirs\n\nRun {run_id} - verified "
                  f"[eng-crew:{'0' * 24}].")
    on_main(repo, f"eng-crew: theirs\n\nRun {run_id} - verified.", "older.txt")

    assert shipping.sweep(str(repo), force=True) == []
    assert status_of(ticket_id) == tickets.IN_REVIEW


# --- criterion 2: a unique marker that survives every way of landing ---------

def test_every_run_commits_its_own_marker(db: Path, repo: Path) -> None:
    first_id, first = build(repo, ticket_in_review(str(repo)))
    second_id, second = build(repo, ticket_in_review(str(repo)))

    markers = []
    for run_id, branch in ((first_id, first), (second_id, second)):
        stored = (tracker.get_run_detail(run_id) or {})["commit_marker"]
        assert f"Run {run_id} - verified [eng-crew:{stored}]." in body(repo, branch)
        markers.append(stored)
    assert markers[0] != markers[1]


@pytest.mark.parametrize("how", ["merge", "squash", "cherry-pick"])
def test_a_marked_run_ships_however_it_lands(db: Path, repo: Path, how: str) -> None:
    ticket_id = ticket_in_review(str(repo))
    run_id, branch = build(repo, ticket_id)
    assert MARKER.search(body(repo, branch))
    on_main(repo, "somebody else's work", "moved-on.txt")
    if how == "merge":
        git(repo, "merge", "--no-ff", "--no-edit", branch)
    elif how == "squash":
        git(repo, "merge", "--squash", branch)
        # A squash keeps the squashed commits' messages, indented into one body.
        squashed = "\n".join(
            f"    {line}" for line in body(repo, branch).splitlines())
        git(repo, "commit", "-m", f"Squashed commit of the following:\n\n{squashed}")
    else:
        git(repo, "cherry-pick", branch)

    shipped = shipping.sweep(str(repo), force=True)

    assert [s["ticket_id"] for s in shipped] == [ticket_id]
    assert status_of(ticket_id) == tickets.SHIPPED


def test_one_git_search_answers_for_marked_and_older_runs(
        db: Path, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marked = ticket_in_review(str(repo))
    _, marked_branch = build(repo, marked)
    older = ticket_in_review(str(repo))
    older_id, older_branch = build(repo, older)
    forget_marker(older_id)
    git(repo, "merge", "--no-ff", "--no-edit", marked_branch)
    on_main(repo, f"eng-crew: old work\n\nRun {older_id} - verified.")

    searches: list[str] = []
    real = git_skill.search_commits

    def counted(path: Any, ref: str, patterns: list[str], **kw: Any) -> Any:
        searches.append(ref)
        return real(path, ref, patterns, **kw)

    monkeypatch.setattr(git_skill, "search_commits", counted)

    shipped = shipping.sweep(str(repo), force=True)

    assert sorted(s["ticket_id"] for s in shipped) == sorted([marked, older])
    assert searches == ["main"]


# --- criterion 3: a run from before markers ships as it always did -----------

def test_an_older_run_ships_from_its_legacy_line(db: Path, repo: Path) -> None:
    ticket_id = ticket_in_review(str(repo))
    run_id = int(tracker.create_run("build", str(repo), ticket_id=ticket_id))
    forget_marker(run_id)
    landed = on_main(repo, f"eng-crew: old work\n\nRun {run_id} - verified.")

    shipped = shipping.sweep(str(repo), force=True)

    assert [s["commit"] for s in shipped] == [landed]
    assert status_of(ticket_id) == tickets.SHIPPED


def test_a_run_with_no_stored_marker_commits_the_legacy_line(
        db: Path, repo: Path) -> None:
    """A run recorded before the upgrade can still be committing after it."""
    run_id = int(tracker.create_run("build", str(repo)))
    forget_marker(run_id)
    (repo / "late.txt").write_text("late\n", encoding="utf-8")

    assert pipeline._commit_run_output(
        str(repo), "late", run_id, {"verification_passed": False})

    assert body(repo, "HEAD").endswith(f"Run {run_id} - verification FAILED.")


# --- criterion 4: no marker stored, no marked line ---------------------------

def test_an_older_run_does_not_match_a_marked_line(db: Path, repo: Path) -> None:
    ticket_id = ticket_in_review(str(repo))
    run_id = int(tracker.create_run("build", str(repo), ticket_id=ticket_id))
    forget_marker(run_id)
    on_main(repo, f"eng-crew: theirs\n\nRun {run_id} - verified "
                  f"[eng-crew:{'a1' * 12}].")

    assert shipping.sweep(str(repo), force=True) == []
    assert status_of(ticket_id) == tickets.IN_REVIEW


# --- criterion 5: the marker says nothing about the computer -----------------

def test_the_marker_is_random_hex_and_nothing_else(
        db: Path, repo: Path) -> None:
    run_ids = [int(tracker.create_run("t", str(repo))) for _ in range(20)]
    markers = [(tracker.get_run_detail(i) or {})["commit_marker"] for i in run_ids]

    assert len(set(markers)) == len(markers)
    for marker in markers:
        # Hex only: no path separator can be in it, nor a name.
        assert re.fullmatch(r"[0-9a-f]{24}", marker)
        for personal in (socket.gethostname(), getpass.getuser()):
            assert personal.lower() not in marker


# --- criterion 6: an existing tracking.db keeps what it has ------------------

def test_an_existing_database_keeps_its_runs_and_tickets(
        db: Path, repo: Path) -> None:
    ticket_id = ticket_in_review(str(repo))
    run_id = int(tracker.create_run("build", str(repo), ticket_id=ticket_id))
    tracker.finish_run(run_id, status="completed")
    tracker._init_db()          # what every open already repairs, done first
    path = db / "tickets.db"
    tracker.close_connection()

    def rows() -> dict[str, list[dict[str, Any]]]:
        con = sqlite3.connect(path)
        con.row_factory = sqlite3.Row
        try:
            return {
                table: [dict(r) for r in con.execute(
                    f"SELECT * FROM {table} ORDER BY id")]
                for table in ("runs", "backlog_items", "ticket_events")
            }
        finally:
            con.close()

    # The database as the version before this change left it.
    con = sqlite3.connect(path)
    con.execute("ALTER TABLE runs DROP COLUMN commit_marker")
    con.commit()
    con.close()
    before = rows()

    tracker._init_db()
    tracker._init_db()          # and opening it again changes nothing either
    tracker.close_connection()
    after = rows()

    assert [r.pop("commit_marker") for r in after["runs"]] == [""]
    assert after == before


# --- the other reader of the line: the file-map evaluation script ------------

def test_the_eval_script_reads_only_this_databases_commits(
        db: Path, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # By name at run time: scripts/ is not a package, and a plain import makes
    # mypy see the script under two module names.
    eval_file_map = importlib.import_module("scripts.eval_file_map")

    run_id = int(tracker.create_run("change the app", str(repo)))
    (repo / "app.py").write_text("v = 1\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "add app")
    # A collaborator's run with the same number, then this database's own.
    (repo / "app.py").write_text("v = 2\n", encoding="utf-8")
    git(repo, "commit", "-am", f"eng-crew: theirs\n\nRun {run_id} - verified "
                               f"[eng-crew:{'0' * 24}].")
    marker = (tracker.get_run_detail(run_id) or {})["commit_marker"]
    (repo / "app.py").write_text("v = 3\n", encoding="utf-8")
    git(repo, "commit", "-am", f"eng-crew: mine\n\nRun {run_id} - verified "
                               f"[eng-crew:{marker}].")
    mine = git(repo, "rev-parse", "HEAD")

    monkeypatch.setattr(eval_file_map, "DB", db / "tickets.db")

    assert [s.commit for s in eval_file_map.collect(None)] == [mine]
