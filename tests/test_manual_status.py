"""Changing a ticket's status by hand.

The lifecycle says what a run may do to a ticket. A person has to be able to
correct what it got wrong — a rejected ticket whose work was merged by hand is
done, whatever the lifecycle's arrows say — without a database write. One
function, ``tickets.change_status``, serves the dashboard, Discord ``/move`` and
``eng-crew move``; ``tickets.move`` keeps its rules for everyone else.
"""
from __future__ import annotations

import itertools
import re
import sqlite3
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from eng_crew import autopilot, git_skill, retro, shipping, tickets, tracker
from eng_crew.config import Settings

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "eng_crew/dashboard/frontend/src"
STATIC = ROOT / "eng_crew/dashboard/static"

CHOICES = ("backlog", "ready", "in_review", "done", "rejected", "shipped")


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "manual.db")
    tracker.close_connection()
    tracker._init_db()
    shipping.forget()
    yield tmp_path
    tracker.close_connection()


@pytest.fixture
def path(db: Path) -> str:
    root = db / "shop"
    root.mkdir()
    return str(root)


@pytest.fixture
def cfg(db: Path) -> Settings:
    return Settings(data_dir=db, wip_limit=3, discord_webhook_url="")


@pytest.fixture
def client(db: Path) -> Iterator[Any]:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from eng_crew.dashboard.app import app

    with TestClient(app) as c:
        yield c


@pytest.fixture
def launched(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Every build anything tries to start."""
    calls: list[Any] = []

    def fake_popen(cmd: Any, *args: Any, **kwargs: Any) -> object:
        calls.append(cmd)
        return object()

    def fake_pull(project_path: str, *args: Any, **kwargs: Any) -> None:
        calls.append(("pull", project_path))

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(autopilot, "pull", fake_pull)
    return calls


def make(path: str, status: str = "backlog", *, criteria: str = "- it works") -> int:
    """A ticket already in ``status``, put there without the lifecycle."""
    ticket_id = tracker.add_backlog_item(
        "land the thing", "details", path, "", acceptance_criteria=criteria)
    if status != "backlog":
        assert tracker.set_ticket_status(ticket_id, "backlog", status, "setup")
    return int(ticket_id)


def status_of(ticket_id: int) -> str:
    return str((tracker.get_backlog_item(ticket_id) or {})["status"])


# ── Any step between the six statuses ────────────────────────────────────────

@pytest.mark.parametrize("from_status,to_status",
                         list(itertools.permutations(CHOICES, 2)))
def test_a_person_can_move_between_any_two_statuses(
    path: str, from_status: str, to_status: str,
) -> None:
    ticket_id = make(path, from_status)

    ticket = tickets.change_status(ticket_id, to_status, "alway", "merged by hand")

    assert ticket["status"] == to_status
    assert status_of(ticket_id) == to_status


def test_the_choices_are_the_six_statuses_without_the_current_one(
    client: Any, path: str,
) -> None:
    ticket_id = make(path, "rejected")

    body = client.get(f"/api/tickets/{ticket_id}/manual-status").json()

    assert [(o["status"], o["label"]) for o in body["options"]] == [
        ("backlog", "Backlog"), ("ready", "Ready"), ("in_review", "In review"),
        ("done", "Done"), ("shipped", "Shipped"),
    ]
    assert body["current"] == {"status": "rejected", "label": "Rejected"}
    needs = {o["status"]: o["needs_reason"] for o in body["options"]}
    assert needs == {"backlog": False, "ready": False, "in_review": True,
                     "done": True, "shipped": True}


def test_the_dashboard_changes_a_rejected_ticket_to_done(
    client: Any, path: str,
) -> None:
    ticket_id = make(path, "rejected")

    resp = client.post(f"/api/tickets/{ticket_id}/manual-status",
                       json={"status": "done", "reason": "merged by hand"})

    assert resp.status_code == 200, resp.text
    assert resp.json()["ticket"]["status"] == "done"
    assert status_of(ticket_id) == "done"


# ── A reason for a step the lifecycle does not have ──────────────────────────

@pytest.mark.parametrize("reason", ["", "   "])
def test_an_unusual_step_needs_a_reason(client: Any, path: str, reason: str) -> None:
    ticket_id = make(path, "rejected")

    with pytest.raises(tickets.TransitionRefused, match="give a reason"):
        tickets.change_status(ticket_id, "done", "alway", reason)
    resp = client.post(f"/api/tickets/{ticket_id}/manual-status",
                       json={"status": "done", "reason": reason})

    assert resp.status_code == 409
    assert "give a reason" in resp.json()["error"]
    assert status_of(ticket_id) == "rejected"


def test_a_normal_step_needs_no_reason(path: str) -> None:
    ticket_id = make(path, "rejected")

    tickets.change_status(ticket_id, "backlog", "alway")

    assert status_of(ticket_id) == "backlog"


# ── The record ───────────────────────────────────────────────────────────────

def test_each_manual_change_is_recorded_and_marked(path: str) -> None:
    ticket_id = make(path, "rejected")

    tickets.change_status(ticket_id, "done", "alway", "merged by hand")

    event = tickets.events(ticket_id)[-1]
    assert (event["actor"], event["from_status"], event["to_status"],
            event["note"], event["manual"]) == (
        "alway", "rejected", "done", "merged by hand", 1)
    assert [e["manual"] for e in tickets.events(ticket_id)[:-1]] == [0, 0]


def test_an_old_database_gains_the_manual_mark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = tmp_path / "old.db"
    con = sqlite3.connect(old)
    con.execute(
        "CREATE TABLE ticket_events (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " ticket_id INTEGER NOT NULL, from_status TEXT NOT NULL DEFAULT '',"
        " to_status TEXT NOT NULL, actor TEXT NOT NULL DEFAULT 'system',"
        " note TEXT NOT NULL DEFAULT '', created_at TEXT)")
    con.commit()
    con.close()
    monkeypatch.setattr(tracker, "DB_PATH", old)
    tracker.close_connection()
    try:
        tracker._init_db()
        ticket_id = make(str(tmp_path), "rejected")
        tickets.change_status(ticket_id, "done", "alway", "merged by hand")
        assert tickets.events(ticket_id)[-1]["manual"] == 1
    finally:
        tracker.close_connection()


def test_the_history_surfaces_say_a_change_was_manual(path: str) -> None:
    from eng_crew import tracker_views

    ticket_id = make(path, "rejected")
    tickets.change_status(ticket_id, "done", "alway", "merged by hand")

    rendered = tracker_views.render_ticket(ticket_id)

    assert rendered is not None
    _, body = rendered
    assert "by alway (manual change) — merged by hand" in body
    page = (FRONTEND / "pages/ProjectTasks.tsx").read_text(encoding="utf-8")
    assert "e.manual" in page and "manual change" in page


# ── Who may, and what the lifecycle keeps ────────────────────────────────────

@pytest.mark.parametrize("robot", sorted(tickets.ROBOTS) + ["", " Autopilot "])
def test_a_robot_cannot_make_a_manual_change(path: str, robot: str) -> None:
    ticket_id = make(path, "rejected")

    with pytest.raises(tickets.TransitionRefused, match="only a person"):
        tickets.change_status(ticket_id, "done", robot, "because")

    assert status_of(ticket_id) == "rejected"
    # The ordinary move is as strict as it was.
    with pytest.raises(tickets.TransitionRefused, match="can only move to"):
        tickets.move(ticket_id, "done", "alway", "because")


# ── Builds ───────────────────────────────────────────────────────────────────

def test_a_change_is_refused_while_a_build_runs(client: Any, path: str) -> None:
    ticket_id = make(path, "ready")
    tickets.move(ticket_id, tickets.IN_PROGRESS, "alway")
    run_id = tracker.create_run("task", path, ticket_id=ticket_id)

    resp = client.post(f"/api/tickets/{ticket_id}/manual-status",
                       json={"status": "done", "reason": "merged by hand"})

    assert resp.status_code == 409
    assert f"run {run_id}" in resp.json()["error"]
    assert status_of(ticket_id) == "in_progress"
    offered = client.get(f"/api/tickets/{ticket_id}/manual-status").json()
    assert "build" in offered["refusal"]


def test_a_change_is_refused_while_a_build_starts(path: str) -> None:
    ticket_id = make(path, "ready")
    tickets.move(ticket_id, tickets.IN_PROGRESS, "alway")      # no run row yet

    with pytest.raises(tickets.TransitionRefused, match="build of ticket"):
        tickets.change_status(ticket_id, "backlog", "alway")


def test_a_build_that_is_over_does_not_hold_the_ticket(path: str) -> None:
    ticket_id = make(path, "ready")
    tickets.move(ticket_id, tickets.IN_PROGRESS, "alway")
    run_id = tracker.create_run("task", path, ticket_id=ticket_id)
    tracker.finish_run(run_id, status="failed")

    tickets.change_status(ticket_id, "backlog", "alway")

    assert status_of(ticket_id) == "backlog"


@pytest.mark.parametrize("wanted,why", [("in_progress", "only a build"),
                                        ("in_qa", "cannot be selected"),
                                        ("nonsense", "not a ticket status")])
def test_statuses_that_cannot_be_selected(path: str, wanted: str, why: str) -> None:
    ticket_id = make(path, "ready")

    with pytest.raises(tickets.TransitionRefused, match=why):
        tickets.change_status(ticket_id, wanted, "alway", "because")


def test_a_ticket_with_no_criteria_cannot_become_ready(path: str) -> None:
    ticket_id = make(path, "done", criteria="")

    with pytest.raises(tickets.TransitionRefused, match="acceptance criteria"):
        tickets.change_status(ticket_id, "ready", "alway", "build it again")


def test_a_manual_change_starts_no_build(
    path: str, launched: list[Any], cfg: Settings,
) -> None:
    tracker.ensure_project(path)
    autopilot.set_enabled(path, True, "alway")
    make(path, "ready")
    ticket_id = make(path, "in_review")

    # Both free a WIP slot, which a normal move would hand to autopilot.
    tickets.change_status(ticket_id, "ready", "alway", "again", settings=cfg)
    tickets.change_status(ticket_id, "in_review", "alway", "again", settings=cfg)
    tickets.change_status(ticket_id, "done", "alway", "merged", settings=cfg)

    assert launched == []


def test_the_control_warns_that_autopilot_can_build(client: Any, path: str) -> None:
    ticket_id = make(path, "rejected")
    tracker.ensure_project(path)
    url = f"/api/tickets/{ticket_id}/manual-status"
    assert client.get(url).json()["autopilot"] is False

    autopilot.set_enabled(path, True, "alway")
    assert client.get(url).json()["autopilot"] is True

    control = (FRONTEND / "components/ChangeStatus.tsx").read_text(encoding="utf-8")
    assert "target === 'ready' && options.autopilot" in control
    assert "Autopilot is on" in control
    # Above the button that makes the change, so it is read before.
    assert control.index("Autopilot is on") < control.index("type='submit'")


# ── Ship, and what the automatic check leaves alone ──────────────────────────

def test_a_manual_ship_writes_the_retro(path: str) -> None:
    ticket_id = make(path, "rejected")

    tickets.change_status(ticket_id, "shipped", "alway", "released by hand")

    written = [m for m in tracker.get_memories(path, limit_project=50, limit_global=0)
               if retro.is_retro(m)]
    assert len(written) == 1


def test_the_shipped_check_leaves_a_status_set_by_hand(
    path: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticket_id = make(path, "shipped")
    run_id = tracker.create_run("task", path, ticket_id=ticket_id)
    tracker.finish_run(run_id, status="completed")
    monkeypatch.setattr(git_skill, "is_git_repo", lambda p: True)
    monkeypatch.setattr(shipping, "default_refs", lambda p: ["main"])
    monkeypatch.setattr(shipping, "landed_runs",
                        lambda p, ref, ids: {run_id: "a" * 40})

    tickets.change_status(ticket_id, "in_review", "alway", "not released yet")
    assert shipping.sweep(path, force=True) == []
    assert status_of(ticket_id) == "in_review"

    # Once the lifecycle moves it again, the check applies again.
    tickets.move(ticket_id, tickets.IN_QA, "alway")
    assert shipping.sweep(path, force=True)
    assert status_of(ticket_id) == "shipped"


def test_no_review_is_shown_as_running_after_a_manual_change(path: str) -> None:
    from eng_crew import review

    ticket_id = make(path, "rejected")
    run_id = tracker.create_run("task", path, ticket_id=ticket_id)
    tracker.finish_run(run_id, status="completed")

    tickets.change_status(ticket_id, "in_review", "alway", "check it again")

    assert "by hand" in (review.why_unreviewed(ticket_id) or "")


def test_a_manual_rejection_is_a_person_turning_the_work_down(path: str) -> None:
    from eng_crew import retry

    ticket_id = make(path, "in_review")

    tickets.change_status(ticket_id, "rejected", "alway", "run 4 finished as failed")

    assert retry.rejected_by_person(ticket_id)


# ── Discord and the command line ─────────────────────────────────────────────

@pytest.fixture
def shared(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """Every call of the one shared function, which still does its work."""
    calls: list[tuple[Any, ...]] = []
    real = tickets.change_status

    def spy(ticket_id: int, to_status: str, actor: str, reason: str = "",
            **kwargs: Any) -> dict[str, Any]:
        calls.append((ticket_id, to_status, actor, reason))
        return real(ticket_id, to_status, actor, reason, **kwargs)

    monkeypatch.setattr(tickets, "change_status", spy)
    return calls


@pytest.fixture
def discord_bot() -> Any:
    # Asked for before `launched`: importing discord runs a subprocess.
    return pytest.importorskip("eng_crew.discord_bot")


def test_discord_move_takes_the_same_statuses_and_a_reason(
    discord_bot: Any, path: str, shared: list[tuple[Any, ...]], launched: list[Any],
) -> None:
    assert discord_bot.MOVE_STATUSES == CHOICES
    command = discord_bot.bot.tree.get_command("move")
    assert [c.value for c in command.parameters[1].choices] == list(CHOICES)
    reason = {p.name: p for p in command.parameters}["reason"]
    assert reason.required is False

    ticket_id = make(path, "rejected")
    refused = discord_bot.move_reply(ticket_id, "done", "alway")
    assert refused.startswith("❌") and "give a reason" in refused

    reply = discord_bot.move_reply(ticket_id, "done", "alway", "merged by hand")

    assert reply.startswith("✅") and "Done" in reply
    assert status_of(ticket_id) == "done"
    assert shared[-1] == (ticket_id, "done", "alway", "merged by hand")
    assert launched == []


def test_the_command_line_moves_a_ticket(
    path: str, shared: list[tuple[Any, ...]],
) -> None:
    from typer.testing import CliRunner

    from eng_crew.cli import app

    ticket_id = make(path, "rejected")
    refused = CliRunner().invoke(app, ["move", str(ticket_id), "done"])
    assert refused.exit_code == 1
    assert "give a reason" in " ".join(refused.output.split())

    done = CliRunner().invoke(
        app, ["move", str(ticket_id), "done", "--reason", "merged by hand"])

    assert done.exit_code == 0, done.output
    assert status_of(ticket_id) == "done"
    assert shared[-1] == (ticket_id, "done", "cli", "merged by hand")


def test_the_manager_offers_the_same_statuses() -> None:
    from eng_crew import manager

    found = manager.operation_command("move ticket 12 to done")

    assert found is not None
    assert found.command == "/move ticket_id:12 status:done"
    assert "backlog|ready|in_review|done|rejected|shipped" in manager.COMMANDS_TEXT


# ── The control ──────────────────────────────────────────────────────────────

def _source(relative: str) -> str:
    return (FRONTEND / relative).read_text(encoding="utf-8")


@pytest.mark.parametrize("page,ticket", [("pages/Backlog.tsx", "item"),
                                         ("pages/ProjectTasks.tsx", "ticket")])
def test_both_pages_have_the_control(page: str, ticket: str) -> None:
    source = _source(page)
    assert "import ChangeStatus from '../components/ChangeStatus'" in source
    assert f"<ChangeStatus ticketId={{{ticket}.id}}" in source


def test_the_control_is_labelled_keyboard_ready_and_fits_a_phone() -> None:
    control = _source("components/ChangeStatus.tsx")

    assert "Change status" in control
    assert "<select" in control and "<label" in control and "<form" in control
    assert "onSubmit" in control and "'Escape'" in control
    assert "o.label" in control                       # names, not enum values
    assert "w-full" in control and "flex-wrap" in control
    assert "focus-visible:ring" in control
    assert "role='alert'" in control and "errorText" in control
    assert "Loading" in control and "Try again" in control


def test_the_committed_bundle_has_the_control() -> None:
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    [name] = re.findall(r"/assets/(index-[\w-]+\.js)", index)
    bundle = (STATIC / "assets" / name).read_text(encoding="utf-8")
    for marker in ("Change status", "Autopilot is on", "/manual-status"):
        assert marker in bundle, marker


# ── The documents ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", ["CLAUDE.md", "README.md"])
def test_the_documents_describe_the_manual_change(name: str) -> None:
    text = " ".join((ROOT / name).read_text(encoding="utf-8").split())
    assert "Change status" in text
    assert "eng-crew move" in text
