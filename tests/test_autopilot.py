"""Autopilot: the queue pulls its own next ticket.

Approval still happens twice — a person readies a ticket, and a person merges
its branch. What nobody should have to do in between is type `/build` once per
ticket. These tests pin down the pull (the same path `/build` takes), the limits
it stays inside (the WIP limit, blocked prerequisites, a daily spend cap), every
condition that switches it off, and the three things it may never do.
"""
from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from eng_crew import autopilot, notify, tickets, tracker
from eng_crew.config import Settings


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "autopilot.db")
    tracker.close_connection()
    tracker._init_db()
    notify.forget_posted()
    yield tmp_path
    tracker.close_connection()
    notify.forget_posted()


@pytest.fixture
def project(tmp_path: Path) -> str:
    root = tmp_path / "pilotable"
    root.mkdir()
    tracker.ensure_project(str(root))
    return str(root)


@pytest.fixture
def posts(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Discord posts, captured. The payloads this suite asserts on."""
    sent: list[dict[str, Any]] = []

    class Reply:
        status_code = 204
        text = ""

    def fake_post(url: str, json: dict[str, Any] | None = None,
                  **kwargs: Any) -> Reply:
        sent.append(json or {})
        return Reply()

    monkeypatch.setattr("eng_crew.notify.httpx.post", fake_post)
    return sent


@pytest.fixture
def launched(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Capture the build command instead of running it."""
    calls: list[list[str]] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> object:
        calls.append([str(part) for part in cmd])
        return object()

    monkeypatch.setattr("eng_crew.dispatch.subprocess.Popen", fake_popen)
    return calls


def cfg(**kw: Any) -> Settings:
    kw.setdefault("discord_webhook_url", "https://discord.test/api/webhooks/1/tok")
    return Settings(**kw)


def _ticket(project: str, title: str = "Do a thing", priority: int = 50,
            status: str = tickets.READY,
            depends_on: list[int] | None = None) -> int:
    ticket_id = tracker.add_backlog_item(
        title=title, description=title, project_path=project, claude_md_path="",
        priority=priority, acceptance_criteria="- it works", created_by="planner",
        depends_on=depends_on,
    )
    if status != tickets.BACKLOG:
        tracker.set_ticket_status(ticket_id, tickets.BACKLOG, status, "tester", "setup")
    return ticket_id


def _status_of(ticket_id: int) -> str:
    return str((tracker.get_backlog_item(ticket_id) or {}).get("status") or "")


def _built_ticket_ids(calls: list[list[str]]) -> list[str]:
    return [cmd[cmd.index("ticket") + 1] for cmd in calls if "ticket" in cmd]


def _content(posts: list[dict[str, Any]]) -> str:
    return "\n".join(str(p.get("content", "")) for p in posts)


def _charge(run_id: int, amount: float) -> None:
    """Charge a run, the way a finished agent call does."""
    con = tracker._connect()
    con.execute("UPDATE runs SET total_cost_usd=? WHERE id=?", (amount, run_id))
    con.commit()


# ── Criterion 1: a per-project switch, off by default, set from CLI and Discord ──

def test_autopilot_is_off_by_default_and_the_switch_turns_it_on(
    db: Path, project: str, posts: list[dict[str, Any]]
) -> None:
    assert autopilot.state(project, cfg())["enabled"] is False

    autopilot.set_enabled(project, True, actor="alway", settings=cfg())
    assert autopilot.enabled(project) is True

    autopilot.set_enabled(project, False, actor="alway", settings=cfg())
    assert autopilot.enabled(project) is False


def test_the_cli_sets_the_switch(
    db: Path, project: str, posts: list[dict[str, Any]]
) -> None:
    from typer.testing import CliRunner

    from eng_crew.cli import app

    out = CliRunner().invoke(app, ["autopilot", project, "on"]).output
    assert "on" in out.lower()
    assert autopilot.enabled(project) is True

    out = CliRunner().invoke(app, ["autopilot", project, "off"]).output
    assert "off" in out.lower()
    assert autopilot.enabled(project) is False


def test_discord_sets_the_switch(
    db: Path, project: str, posts: list[dict[str, Any]]
) -> None:
    discord_bot = pytest.importorskip(
        "eng_crew.discord_bot",
        reason="discord.py not installed (optional [discord] extra)",
    )
    conf = {"name": "pilotable", "path": project}

    reply = str(discord_bot.autopilot_reply(conf, "on", "alway", cfg()))
    assert "on" in reply.lower() and "pilotable" in reply
    assert autopilot.enabled(project) is True

    reply = str(discord_bot.autopilot_reply(conf, "off", "alway", cfg()))
    assert "off" in reply.lower()
    assert autopilot.enabled(project) is False


# ── Criterion 2: a done ticket (a freed WIP slot) pulls the next ready one ──────

def test_a_ticket_reaching_done_pulls_the_next_ready_ticket(
    db: Path, project: str, posts: list[dict[str, Any]], launched: list[list[str]]
) -> None:
    autopilot.set_enabled(project, True, settings=cfg())
    finishing = _ticket(project, "Finishing", status=tickets.IN_QA)
    waiting = _ticket(project, "Waiting", priority=10)

    tickets.move(finishing, tickets.DONE, "qa", settings=cfg())

    assert _built_ticket_ids(launched) == [str(waiting)]
    assert _status_of(waiting) == tickets.IN_PROGRESS
    # The same path `/build` takes: `eng-crew ticket <id>`, credited to autopilot.
    cmd = launched[-1]
    assert cmd[2:6] == ["-m", "eng_crew", "ticket", str(waiting)]
    assert (tickets.IN_PROGRESS, autopilot.ACTOR) in [
        (e["to_status"], e["actor"]) for e in tickets.events(waiting)
    ]


def test_autopilot_off_pulls_nothing(
    db: Path, project: str, posts: list[dict[str, Any]], launched: list[list[str]]
) -> None:
    finishing = _ticket(project, "Finishing", status=tickets.IN_QA)
    _ticket(project, "Waiting")

    tickets.move(finishing, tickets.DONE, "qa", settings=cfg())

    assert launched == []


def test_autopilot_never_approves_a_backlog_ticket(
    db: Path, project: str, posts: list[dict[str, Any]], launched: list[list[str]]
) -> None:
    """Approval stays at `ready`: autopilot pulls from the ready queue only."""
    autopilot.set_enabled(project, True, settings=cfg())
    unapproved = _ticket(project, "Not approved yet", status=tickets.BACKLOG)

    autopilot.pull(project, settings=cfg())

    assert launched == []
    assert _status_of(unapproved) == tickets.BACKLOG


# ── Criterion 2 (continued): the WIP limit still binds ─────────────────────────

def test_the_pull_stays_inside_the_wip_limit(
    db: Path, project: str, posts: list[dict[str, Any]], launched: list[list[str]]
) -> None:
    autopilot.set_enabled(project, True, settings=cfg())
    _ticket(project, "Held", status=tickets.IN_PROGRESS)
    _ticket(project, "Waiting")

    result = autopilot.pull(project, settings=cfg(wip_limit=1))

    assert not result.started and "WIP" in result.detail
    assert launched == []
    # And it is not a stop condition: the queue tries again when a slot frees.
    assert autopilot.enabled(project) is True


# ── Criterion 2 (continued): a blocked ticket is passed over ───────────────────

def test_a_blocked_ticket_is_passed_over_for_the_next_unblocked_one(
    db: Path, project: str, posts: list[dict[str, Any]], launched: list[list[str]]
) -> None:
    autopilot.set_enabled(project, True, settings=cfg())
    prerequisite = _ticket(project, "Prerequisite", priority=5)
    blocked = _ticket(project, "Blocked", priority=10, depends_on=[prerequisite])
    free = _ticket(project, "Unblocked", priority=20)

    result = autopilot.pull(project, settings=cfg())

    assert result.started and result.ticket_id == prerequisite
    assert _built_ticket_ids(launched) == [str(prerequisite)]
    assert _status_of(blocked) == tickets.READY
    assert _status_of(free) == tickets.READY


def test_a_queue_of_nothing_but_blocked_tickets_starts_nothing(
    db: Path, project: str, posts: list[dict[str, Any]], launched: list[list[str]]
) -> None:
    autopilot.set_enabled(project, True, settings=cfg())
    prerequisite = _ticket(project, "Prerequisite", status=tickets.IN_PROGRESS)
    blocked = _ticket(project, "Blocked", depends_on=[prerequisite])

    result = autopilot.pull(project, settings=cfg())

    assert not result.started
    assert launched == []
    assert _status_of(blocked) == tickets.READY


# ── Criterion 3: a periodic check does the same pull ───────────────────────────

def test_the_periodic_check_pulls_for_every_project_with_autopilot_on(
    db: Path, tmp_path: Path, posts: list[dict[str, Any]], launched: list[list[str]]
) -> None:
    on = tmp_path / "piloted"
    on.mkdir()
    off = tmp_path / "manual"
    off.mkdir()
    tracker.ensure_project(str(on))
    tracker.ensure_project(str(off))
    autopilot.set_enabled(str(on), True, settings=cfg())
    pulled = _ticket(str(on), "Waiting on the pilot")
    ignored = _ticket(str(off), "Waiting on a person")

    results = autopilot.sweep(settings=cfg())

    assert [r.ticket_id for r in results if r.started] == [pulled]
    assert _built_ticket_ids(launched) == [str(pulled)]
    assert _status_of(ignored) == tickets.READY


def test_the_poller_sweeps_and_stops(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sweeps: list[int] = []

    def fake_sweep(settings: Any = None) -> list[autopilot.Pull]:
        sweeps.append(1)
        return []

    monkeypatch.setattr(autopilot, "sweep", fake_sweep)

    thread = autopilot.start_poller(settings=cfg(), interval=0.01)
    try:
        for _ in range(500):
            if sweeps:
                break
            time.sleep(0.01)
    finally:
        autopilot.stop_poller()
    thread.join(timeout=5)

    assert sweeps, "the periodic check never ran"
    assert not thread.is_alive()


# ── Criterion 4: every stop condition switches autopilot off and says why ──────

@pytest.mark.parametrize("kind,cause", [
    (notify.RUN_FAILED, "the tests fail on main"),
    (notify.REJECTED, "not what was asked for"),
    (notify.CONFLICT, "#7 and #8 conflict with each other"),
    (notify.BUDGET_STOPPED, "spent $15.00 of a $15.00 budget"),
])
def test_a_failure_turns_autopilot_off_and_posts_the_cause(
    db: Path, project: str, posts: list[dict[str, Any]], launched: list[list[str]],
    kind: str, cause: str,
) -> None:
    autopilot.set_enabled(project, True, settings=cfg())
    failing = _ticket(project, "Failing", status=tickets.IN_PROGRESS)
    _ticket(project, "Next in the queue")

    notify.ticket_event(failing, kind, cause, settings=cfg())

    assert autopilot.enabled(project) is False
    assert launched == [], "autopilot started work after a failure"
    body = _content(posts)
    assert "utopilot" in body and "off" in body.lower()
    assert cause in body


def test_autopilot_never_retries_a_ticket_by_itself(
    db: Path, project: str, posts: list[dict[str, Any]], launched: list[list[str]]
) -> None:
    """A failed ticket is not rebuilt, and the stop keeps the queue still."""
    autopilot.set_enabled(project, True, settings=cfg())
    failed = _ticket(project, "Failed once", status=tickets.IN_PROGRESS)
    _ticket(project, "Next in the queue")

    notify.ticket_event(failed, notify.RUN_FAILED, "the build broke", settings=cfg())
    # The failing ticket's run settles it to rejected, which frees a WIP slot.
    tickets.move(failed, tickets.REJECTED, "builder", "run 1 finished as failed",
                 settings=cfg())
    autopilot.sweep(settings=cfg())

    assert launched == []
    assert autopilot.enabled(project) is False


def test_a_build_that_cannot_be_launched_stops_autopilot_once(
    db: Path, project: str, posts: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One broken launcher must not walk the whole queue into backlog."""
    def refuse(cmd: list[str], **kwargs: Any) -> object:
        raise OSError("no such executable")

    monkeypatch.setattr("eng_crew.dispatch.subprocess.Popen", refuse)
    autopilot.set_enabled(project, True, settings=cfg())
    first = _ticket(project, "First", priority=10)
    second = _ticket(project, "Second", priority=20)

    result = autopilot.pull(project, settings=cfg())

    assert not result.started
    assert autopilot.enabled(project) is False
    assert _status_of(first) == tickets.BACKLOG
    assert _status_of(second) == tickets.READY


# ── A lost pull race is not a stop ─────────────────────────────────────────────
#
# On 2026-12-11 the dashboard poller and a manual `autopilot --sweep` pulled the
# same ticket at once. The loser found it already in_progress, recorded "a build
# could not be started" and switched autopilot off. Another process winning the
# claim is the queue working, not a failure.

def test_a_pull_that_finds_its_ticket_already_in_progress_does_nothing_and_stays_on(
    db: Path, project: str, posts: list[dict[str, Any]], launched: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    autopilot.set_enabled(project, True, settings=cfg())
    contested = _ticket(project, "Contested")
    real_queue = tickets.queue

    def queue_then_lose_the_claim(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        rows = real_queue(*args, **kwargs)
        # Another process claims the ticket between this pull's read of the
        # queue and its build — the 2026-12-11 race.
        tracker.set_ticket_status(contested, tickets.READY, tickets.IN_PROGRESS,
                                  "user", "build requested")
        return rows

    monkeypatch.setattr(tickets, "queue", queue_then_lose_the_claim)
    posts.clear()

    result = autopilot.pull(project, settings=cfg())

    assert not result.started
    assert launched == []
    assert autopilot.enabled(project) is True
    assert _status_of(contested) == tickets.IN_PROGRESS
    assert [e for e in tickets.events(contested) if e["actor"] == autopilot.ACTOR] == []
    assert "off" not in _content(posts).lower()


def test_two_pulls_at_the_same_time_start_at_most_one_build(
    db: Path, project: str, posts: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second process pulls while the first is still launching its build."""
    autopilot.set_enabled(project, True, settings=cfg())
    first = _ticket(project, "First", priority=10)
    second = _ticket(project, "Second", priority=20)
    calls: list[list[str]] = []
    rival: list[autopilot.Pull] = []

    def popen_while_another_process_pulls(cmd: list[str], **kwargs: Any) -> object:
        calls.append([str(part) for part in cmd])
        if not rival:
            # A different process shares the database but not this process's
            # in-memory guard, so the rival pull starts with an empty one.
            monkeypatch.setattr(autopilot, "_pulling", set())
            rival.append(autopilot.pull(project, settings=cfg()))
        return object()

    monkeypatch.setattr("eng_crew.dispatch.subprocess.Popen",
                        popen_while_another_process_pulls)

    result = autopilot.pull(project, settings=cfg())

    assert len(calls) == 1
    assert result.started and result.ticket_id == first
    assert rival and not rival[0].started
    assert _status_of(second) == tickets.READY
    assert autopilot.enabled(project) is True
    # The pull is not left holding the project: the next one proceeds.
    later = autopilot.pull(project, settings=cfg())
    assert later.started and later.ticket_id == second


def test_a_pull_lease_left_by_a_dead_process_is_taken_over(
    db: Path, project: str, posts: list[dict[str, Any]], launched: list[list[str]]
) -> None:
    autopilot.set_enabled(project, True, settings=cfg())
    waiting = _ticket(project, "Waiting")
    key = autopilot.PULL_LEASE_PREFIX + tracker.normalize_project_path(project)
    tracker.set_app_state(key, "4242:dead")

    held = autopilot.pull(project, settings=cfg())
    assert not held.started and launched == []
    assert autopilot.enabled(project) is True

    con = tracker._connect()
    con.execute("UPDATE app_state SET updated_at='2000-01-01T00:00:00Z' WHERE key=?", (key,))
    con.commit()

    result = autopilot.pull(project, settings=cfg())
    assert result.started and result.ticket_id == waiting
    assert tracker.get_app_state(key) is None


def test_a_stop_is_recorded_on_the_ticket_that_caused_it(
    db: Path, project: str, posts: list[dict[str, Any]], launched: list[list[str]]
) -> None:
    autopilot.set_enabled(project, True, settings=cfg())
    failing = _ticket(project, "Failing", status=tickets.IN_PROGRESS)

    notify.ticket_event(failing, notify.RUN_FAILED, "the build broke", settings=cfg())

    notes = [str(e["note"]) for e in tickets.events(failing)
             if e["actor"] == autopilot.ACTOR]
    assert notes and "off" in notes[-1]


# ── Criterion 5: a daily spend cap per project ─────────────────────────────────

def test_at_the_daily_cap_autopilot_turns_off_and_posts(
    db: Path, project: str, posts: list[dict[str, Any]], launched: list[list[str]]
) -> None:
    autopilot.set_enabled(project, True, settings=cfg())
    autopilot.set_cap(project, 4.0, settings=cfg())
    spent = _ticket(project, "Already built today", status=tickets.IN_PROGRESS)
    tracker.add_ticket_event(spent, tickets.READY, tickets.IN_PROGRESS,
                             autopilot.ACTOR, "build requested")
    run_id = tracker.create_run("Already built today", project, ticket_id=spent)
    tracker.finish_run(run_id, status="completed")
    tracker.update_backlog_item(spent, status=tickets.DONE)
    _charge(run_id, 4.5)
    _ticket(project, "Next in the queue")

    state = autopilot.state(project, cfg())
    assert state["spent_usd"] == pytest.approx(4.5)
    assert state["at_cap"] is True

    result = autopilot.pull(project, settings=cfg())

    assert not result.started
    assert launched == []
    assert autopilot.enabled(project) is False
    body = _content(posts)
    assert "utopilot" in body and "cap" in body.lower()


def test_under_the_daily_cap_the_pull_proceeds(
    db: Path, project: str, posts: list[dict[str, Any]], launched: list[list[str]]
) -> None:
    autopilot.set_enabled(project, True, settings=cfg())
    autopilot.set_cap(project, 50.0, settings=cfg())
    waiting = _ticket(project, "Next in the queue")

    result = autopilot.pull(project, settings=cfg())

    assert result.started and result.ticket_id == waiting
    assert autopilot.enabled(project) is True


def test_only_autopilots_own_builds_count_against_the_cap(
    db: Path, project: str, posts: list[dict[str, Any]], launched: list[list[str]]
) -> None:
    autopilot.set_enabled(project, True, settings=cfg())
    autopilot.set_cap(project, 4.0, settings=cfg())
    by_hand = _ticket(project, "Built by a person", status=tickets.IN_PROGRESS)
    tracker.add_ticket_event(by_hand, tickets.READY, tickets.IN_PROGRESS,
                             "alway", "build requested")
    run_id = tracker.create_run("Built by a person", project, ticket_id=by_hand)
    tracker.finish_run(run_id, status="completed")
    _charge(run_id, 9.0)

    assert autopilot.state(project, cfg())["spent_usd"] == pytest.approx(0.0)
    assert autopilot.state(project, cfg())["at_cap"] is False


# ── Criterion 6: autopilot never merges, never pushes, never ships ────────────

def test_autopilot_may_not_ship_a_ticket(
    db: Path, project: str, posts: list[dict[str, Any]]
) -> None:
    assert autopilot.ACTOR in tickets.ROBOTS
    done = _ticket(project, "Finished", status=tickets.DONE)

    with pytest.raises(tickets.TransitionRefused, match="only a person can ship"):
        tickets.move(done, tickets.SHIPPED, autopilot.ACTOR, settings=cfg())


def test_a_pull_runs_no_git_command(
    db: Path, project: str, posts: list[dict[str, Any]], launched: list[list[str]]
) -> None:
    autopilot.set_enabled(project, True, settings=cfg())
    _ticket(project, "Next in the queue")

    autopilot.pull(project, settings=cfg())

    assert launched, "the pull launched no build at all"
    for cmd in launched:
        joined = " ".join(cmd)
        # Compare the command's own words, not the text of the paths in it: a
        # checkout under a folder named "...-unmerged-..." is not a merge.
        program = Path(cmd[0]).stem.lower()
        words = {part.lower() for part in cmd[1:] if not ("/" in part or "\\" in part)}
        assert program != "git" and "git" not in words, f"autopilot ran a git command: {joined}"
        assert not words & {"push", "merge"}, f"autopilot pushed or merged: {joined}"
