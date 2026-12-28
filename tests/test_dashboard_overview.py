"""The dashboard's first page: what waits on a person, then a card per project.

The facts come from one request (``GET /api/overview``), so they are tested as
behaviour against the real app and an isolated tracker. The markup is read from
the source, like the plain ticket card's tests.
"""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from eng_crew import autopilot, basing, budget, overview, tickets, tracker
from eng_crew.providers.base import LLMResult

FRONTEND = Path(__file__).resolve().parents[1] / "eng_crew/dashboard/frontend/src"
CRITERIA = "- it works"


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "overview.db")
    tracker.close_connection()
    tracker._init_db()
    yield tmp_path
    tracker.close_connection()


@pytest.fixture
def client(db: Path) -> Iterator[TestClient]:
    from eng_crew.dashboard.app import app

    with TestClient(app) as c:
        yield c


def _source(relative: str) -> str:
    return (FRONTEND / relative).read_text(encoding="utf-8")


def _project(db: Path, name: str) -> tuple[int, str]:
    path = str(db / name.lower())
    return tracker.add_project(name, path, ""), path


def _ticket(path: str, name: str, *, status: str = "backlog", **fields: Any) -> int:
    ticket_id = tracker.add_backlog_item(
        f"{name}.", f"{name}.", path, "", acceptance_criteria=CRITERIA,
        name=name, summary=f"{name}.", **fields,
    )
    if status != "backlog":
        tickets.move(ticket_id, tickets.READY, "alex")
    if status not in ("backlog", "ready"):
        tickets.move(ticket_id, tickets.IN_PROGRESS, "alex")
    if status in ("in_review", "done"):
        tickets.move(ticket_id, tickets.IN_REVIEW, "alex")
    if status == "done":
        tickets.move(ticket_id, tickets.IN_QA, "alex")
        tickets.move(ticket_id, tickets.DONE, "alex")
    return ticket_id


def _failed(path: str, name: str) -> int:
    ticket_id = _ticket(path, name, status="in_progress")
    run_id = tracker.create_run("task", path, ticket_id=ticket_id)
    tracker.finish_run(run_id, status="failed",
                       final_summary="Verification FAILED: 2 tests failed")
    tickets.move(ticket_id, tickets.REJECTED, "alex",
                 f"run {run_id} finished as failed")
    return ticket_id


def _overview(client: TestClient) -> dict[str, Any]:
    response = client.get("/api/overview")
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def _card(client: TestClient, project_id: int) -> dict[str, Any]:
    return next(p for p in _overview(client)["projects"] if p["id"] == project_id)


def _backdate(ticket_id: int, stamp: str) -> None:
    with tracker._connect() as conn:
        conn.execute("UPDATE ticket_events SET created_at=? WHERE ticket_id=?",
                     (stamp, ticket_id))
        conn.execute("UPDATE backlog_items SET created_at=? WHERE id=?",
                     (stamp, ticket_id))


# ── Waiting on you ───────────────────────────────────────────────────────────

def test_waiting_on_you_lists_what_needs_a_person_across_projects(
    client: TestClient, db: Path,
) -> None:
    alpha_id, alpha = _project(db, "Alpha")
    beta_id, beta = _project(db, "Beta")

    failed = _failed(alpha, "Broken build")
    review = _ticket(alpha, "Lost filter", status="in_review")
    tickets.note(review, "reviewer", "review: changes_requested — the filter is lost")
    over = _ticket(beta, "Costly work", status="ready")
    run_id = tracker.create_run("task", beta, ticket_id=over)
    tracker.log_event(run_id, 0, "coder", LLMResult(
        text="", input_tokens=1, output_tokens=1, cost_usd=2.0,
        provider="claude_cli", model="claude-sonnet-5-6"))
    tracker.finish_run(run_id, status="completed")
    budget.set_budget(over, 1.0, "alex")
    clash = _ticket(beta, "Clashing branches", status="ready")
    tickets.note(clash, "basing", f"{basing.CONFLICT_NOTE_PREFIX} #1 and #2 clash")

    # None of these waits on anybody.
    dropped = _ticket(alpha, "Not wanted", status="in_review")
    tickets.move(dropped, tickets.REJECTED, "alex", "not wanted")
    retried = _failed(alpha, "Queued again")
    tickets.move(retried, tickets.READY, "alex")
    _ticket(alpha, "Just an idea")
    archived = _ticket(alpha, "Archived long ago")   # no build ever ran
    with tracker._connect() as conn:
        conn.execute("UPDATE backlog_items SET status='rejected' WHERE id=?",
                     (archived,))
        conn.execute(
            "INSERT INTO ticket_events (ticket_id, from_status, to_status, actor)"
            " VALUES (?, 'archived', 'rejected', 'migration')", (archived,))

    waiting = {i["ticket_id"]: i for i in _overview(client)["waiting"]}
    assert set(waiting) == {failed, review, over, clash}
    assert [waiting[i]["kind"] for i in (failed, review, over, clash)] == [
        "failed", "review", "budget", "conflict"]
    assert (waiting[failed]["name"], waiting[failed]["project_name"],
            waiting[failed]["project_id"]) == ("Broken build", "Alpha", alpha_id)
    assert waiting[over]["project_id"] == beta_id
    assert "2 tests failed" in waiting[failed]["reason"]
    assert "the filter is lost" in waiting[review]["reason"]
    assert "$2.00" in waiting[over]["reason"]
    assert "conflict" in waiting[clash]["reason"].lower()

    page = _source("pages/Dashboard.tsx")
    assert page.index("Waiting on you") < page.index("<ProjectCard")
    assert "/tasks?ticket=${item.ticket_id}" in page


def test_the_list_says_so_when_nothing_is_waiting(
    client: TestClient, db: Path,
) -> None:
    _, path = _project(db, "Alpha")
    _ticket(path, "Just an idea")

    assert _overview(client)["waiting"] == []
    page = _source("pages/Dashboard.tsx")
    assert "recent.length === 0" in page
    assert "Nothing is waiting on you." in page


def test_an_old_ticket_goes_to_the_closed_older_list_newest_first(
    client: TestClient, db: Path,
) -> None:
    _, path = _project(db, "Alpha")
    old = _failed(path, "Failed long ago")
    _backdate(old, "2020-01-01T00:00:00Z")
    new = _failed(path, "Failed today")

    assert [(i["ticket_id"], i["older"]) for i in _overview(client)["waiting"]] == [
        (new, False), (old, True)]
    page = _source("pages/Dashboard.tsx")
    assert "Older than 7 days ({count(older.length)})" in page
    assert "Nothing new is waiting on you." in page


def test_a_ticket_a_person_closed_does_not_wait(client: TestClient, db: Path) -> None:
    _, path = _project(db, "Alpha")
    closed = _failed(path, "Closed one")
    tickets.note(closed, "alex", "Closed: no code change needed.")
    robot = _failed(path, "Robot note")
    tickets.note(robot, "autopilot", "closed the queue")
    again = _failed(path, "Failed again")
    tickets.note(again, "alex", "Closed: not now")
    tickets.move(again, tickets.READY, "alex")
    tickets.move(again, tickets.IN_PROGRESS, "alex")
    run_id = tracker.create_run("task", path, ticket_id=again)
    tracker.finish_run(run_id, status="failed", final_summary="it broke")
    tickets.move(again, tickets.REJECTED, "alex", f"run {run_id} finished as failed")

    assert {i["ticket_id"] for i in _overview(client)["waiting"]} == {robot, again}


@pytest.mark.parametrize(("line", "plain"), [
    ("[VERIFICATION FAILED] FAILED (ruff)", "The lint check failed."),
    ("[VERIFICATION FAILED] FAILED (truncated output; pytest, mypy, ruff)",
     "The tests, type check and lint check failed. "
     "The agent also stopped before it finished."),
    ("[VERIFICATION FAILED] FAILED (some tool)", "The some tool failed."),
    ("[VERIFICATION FAILED] FAILED — agent output was truncated before completion",
     "The agent stopped before it finished."),
    ("[RED] FAILED (red phase) — new tests pass without the change",
     "The new tests pass without the change, so they prove nothing."),
    ("[UNTESTED] FAILED (untested) — the run added no tests",
     "The build added no tests for its checks."),
    ("[TEST LOCK] FAILED (test lock) — test files rewritten during repair: a.py",
     "The repair changed tests that it must not change."),
    ("You've hit your 5-hour limit · resets 6pm (America/Chicago)",
     "The build stopped at the Claude usage limit."),
    ("Something else broke", "Something else broke"),
])
def test_a_failure_is_said_in_plain_words(line: str, plain: str) -> None:
    assert overview.plain_failure(line) == plain


# ── Project cards ────────────────────────────────────────────────────────────

def test_each_project_card_shows_the_project_status(
    client: TestClient, db: Path,
) -> None:
    project_id, path = _project(db, "Alpha")
    building = _ticket(path, "Being built", status="in_progress")
    first = _ticket(path, "Finished one", status="done")
    unfinished = _ticket(path, "Unfinished one")
    _ticket(path, "Blocked one", status="ready", priority=1,
            depends_on=[unfinished])
    next_up = _ticket(path, "Next one", status="ready", priority=5)
    _ticket(path, "Later one", status="ready", priority=9)

    card = _card(client, project_id)
    assert card["building"] == [{"ticket_id": building, "name": "Being built"}]
    assert card["counts"] == {"ready": 3, "in_progress": 1, "done": 1}
    assert card["next"] == {"ticket_id": next_up, "name": "Next one"}
    assert card["autopilot"]["enabled"] is False
    assert card["last_activity"]
    assert first != next_up

    autopilot.set_enabled(path, True, "alex")
    assert _card(client, project_id)["autopilot"]["enabled"] is True

    # "Unfinished one" is the only backlog ticket; one with no criteria, or
    # replaced by another, is not one a person can approve.
    assert card["to_approve"] == [{"ticket_id": unfinished, "name": "Unfinished one"}]
    tracker.add_backlog_item("Vague.", "Vague.", path, "", name="Vague", summary="Vague.")
    tickets.mark_replaced(_ticket(path, "Doubled"), next_up, "alex", duplicate=True)
    assert _card(client, project_id)["to_approve"] == card["to_approve"]
    assert "/tasks?ticket=${t.ticket_id}" in _source("components/ProjectCard.tsx")

    # The page it opens says which ticket needs approval, and offers it.
    queue = client.get(f"/api/projects/{project_id}/queue").json()["tickets"]
    assert [t["id"] for t in queue if t["needs_approval"]] == [unfinished]
    page = _source("pages/ProjectTasks.tsx")
    assert "ticket.needs_approval && (" in page and "label='Approve'" in page

    source = _source("components/ProjectCard.tsx")
    for wanted in ("to={`/projects/${project.id}/tasks`}", "project.building",
                   "counts.ready", "counts.in_progress", "counts.done",
                   "project.next", "project.to_approve", "autopilot.enabled", "last_activity"):
        assert wanted in source


def test_the_page_shows_the_plain_name_not_the_task_text(
    client: TestClient, db: Path,
) -> None:
    project_id, path = _project(db, "Alpha")
    long_task = ("Rewrite the whole importer so that every row is validated "
                 "before it is written\n\n- and more detail here")
    ticket_id = tracker.add_backlog_item(
        long_task, long_task, path, "", acceptance_criteria=CRITERIA)
    with tracker._connect() as conn:
        conn.execute("UPDATE backlog_items SET name='' WHERE id=?", (ticket_id,))
    tickets.move(ticket_id, tickets.READY, "alex")
    named = _ticket(path, "Short name", status="in_progress")

    card = _card(client, project_id)
    assert card["building"] == [{"ticket_id": named, "name": "Short name"}]
    assert card["next"]["name"] == tickets.fallback_name(long_task)
    assert "more detail" not in str(_overview(client))
    assert "task_text" not in _source("pages/Dashboard.tsx")
    assert "task_text" not in _source("components/ProjectCard.tsx")


def test_recent_projects_come_first_and_quiet_ones_are_closed(
    client: TestClient, db: Path,
) -> None:
    _, old = _project(db, "Aaa")
    _project(db, "Bbb")
    _, older_activity = _project(db, "Ccc")
    _, newest = _project(db, "Ddd")
    _backdate(_ticket(old, "Old work", status="ready"), "2020-01-01T00:00:00Z")
    recent = _ticket(older_activity, "Recent work", status="ready")
    with tracker._connect() as conn:
        conn.execute(
            "UPDATE ticket_events SET created_at="
            "strftime('%Y-%m-%dT%H:%M:%SZ','now','-2 days') WHERE ticket_id=?",
            (recent,))
        conn.execute(
            "UPDATE backlog_items SET created_at="
            "strftime('%Y-%m-%dT%H:%M:%SZ','now','-2 days') WHERE id=?",
            (recent,))
    _ticket(newest, "Newest work", status="ready")

    projects = _overview(client)["projects"]
    assert [p["name"] for p in projects] == ["Ddd", "Ccc", "Aaa", "Bbb"]
    assert [p["quiet"] for p in projects] == [False, False, True, True]

    page = _source("pages/Dashboard.tsx")
    assert "<details" in page
    assert "Quiet projects" in page
    assert "<details open" not in page


# ── Activity ─────────────────────────────────────────────────────────────────

def test_activity_has_the_runs_and_approval_stays_on_the_first_page(
    client: TestClient, db: Path,
) -> None:
    project_id, path = _project(db, "Alpha")
    ticket_id = _ticket(path, "Needs a plan", status="in_progress")
    run_id = tracker.create_run("a very long task", path, ticket_id=ticket_id)
    tracker.update_run_status(run_id, "awaiting_approval")

    [item] = _overview(client)["waiting"]
    assert (item["kind"], item["run_id"], item["name"], item["project_id"]) == (
        "approval", run_id, "Needs a plan", project_id)
    assert "/run/${item.run_id}" in _source("pages/Dashboard.tsx")

    # What the Activity page reads when its live stream drops.
    status = client.get("/api/status")
    assert status.status_code == 200
    assert set(status.json()) == {"active_runs", "recent_runs", "cost_by_model"}

    activity = _source("pages/Activity.tsx")
    for wanted in ("<RunsTable", "Cost by model", "Entroly", "getEntrolyStatus",
                   "/api/status/stream"):
        assert wanted in activity
    home = _source("pages/Dashboard.tsx")
    for moved in ("RunsTable", "Entroly", "cost_by_model"):
        assert moved not in home
    assert "path='activity'" in _source("App.tsx")
    assert "to: '/activity'" in _source("components/Layout.tsx")


def test_the_run_pages_read_the_duration_and_cost_the_server_sends(
    client: TestClient, db: Path,
) -> None:
    _, path = _project(db, "Alpha")
    run_id = tracker.create_run("a task", path)
    tracker.finish_run(run_id, status="completed")

    [listed] = client.get("/api/status").json()["recent_runs"]
    shown = client.get(f"/api/run/{run_id}").json()["run"]
    for run in (listed, shown):
        assert run["finished_at"]
        assert {"started_at", "total_cost_usd"} <= set(run)
        assert not {"duration_secs", "cost_usd"} & set(run)

    for relative in ("components/RunsTable.tsx", "pages/RunDetail.tsx"):
        source = _source(relative)
        assert "runSeconds(" in source and ".total_cost_usd" in source
        assert "duration_secs" not in source


def test_the_run_page_is_headed_by_the_plain_name(
    client: TestClient, db: Path,
) -> None:
    _, path = _project(db, "Alpha")
    ticket_id = _ticket(path, "Short name")
    task = "Rewrite the whole importer so that every row is checked\n\n- a detail"
    built = tracker.create_run(task, path, ticket_id=ticket_id)
    loose = tracker.create_run(task, path)

    page = client.get(f"/api/run/{built}").json()
    assert (page["name"], page["summary"]) == ("Short name", "Short name.")
    assert page["run"]["task_text"] == task
    page = client.get(f"/api/run/{loose}").json()
    assert (page["name"], page["summary"]) == (tickets.fallback_name(task), "")

    source = _source("pages/RunDetail.tsx")
    assert ">{name}</h1>" in source
    assert source.index("<details className='pt-4'>") < source.index("{run.task_text}")
    assert "<details open" not in source


def test_every_place_that_names_a_ticket_shows_its_number() -> None:
    for relative, numbers in {
        "pages/ProjectTasks.tsx": ["ticket.id"],
        "pages/Backlog.tsx": ["item.id"],
        "pages/Dashboard.tsx": ["item.ticket_id"],
        "components/ProjectCard.tsx": ["current.ticket_id", "project.next.ticket_id"],
    }.items():
        source = _source(relative)
        for number in numbers:
            assert f">#{{{number}}}</span>" in source


# ── Live, and finished ───────────────────────────────────────────────────────

def test_one_request_serves_all_projects_and_the_page_keeps_reading_it(
    client: TestClient, db: Path,
) -> None:
    _, alpha = _project(db, "Alpha")
    _project(db, "Beta")
    assert [p["name"] for p in _overview(client)["projects"]] == ["Alpha", "Beta"]

    _ticket(alpha, "New work", status="ready")
    card = next(p for p in _overview(client)["projects"] if p["name"] == "Alpha")
    assert card["counts"]["ready"] == 1

    page = _source("pages/Dashboard.tsx")
    assert "getOverview" in page
    assert "setTimeout(" in page and "clearTimeout(" in page
    for per_project in ("getTicketQueue", "getProjects", "getStatus", "getRoadmap"):
        assert per_project not in page
    assert "/api/overview" in _source("api/client.ts")


def test_the_page_has_loading_empty_and_error_states_and_fits_a_phone() -> None:
    page = _source("pages/Dashboard.tsx")
    card = _source("components/ProjectCard.tsx")

    assert "animate-pulse" in page                    # loading, shaped like it
    assert "No projects yet" in page                  # empty
    assert "role='alert'" in page and "Try again" in page   # error
    assert "grid-cols-1" in page                      # one column on a phone
    assert "focus-visible:ring" in card
    assert "overflow-x-auto" in _source("components/Layout.tsx")
