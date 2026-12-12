"""A Claude usage limit is a pause, not a ticket failure.

Run 100426 (#100871) stopped after 9 s with "You've hit your 5-hour limit ·
resets 12:50am (America/Chicago)". eng-crew rejected the ticket and switched
autopilot off, although nothing was wrong with the ticket: the limit is
account-wide and temporary. These tests pin the other behaviour down — the
ticket goes back to `ready`, the run reads as paused, autopilot waits for the
reset time and then continues by itself (three times a day at most), and a
build the limit cut off mid-way continues in the worktree it left.
"""
from __future__ import annotations

import subprocess
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from eng_crew import autopilot, notify, retro, tickets, tracker, usage_limit
from eng_crew.config import Settings
from eng_crew.providers.claude_cli import CLIErrorResult

#: The message run 100426 stopped on, word for word.
LIMIT = "You've hit your 5-hour limit · resets 12:50am (America/Chicago)"

#: Chicago in December, without depending on the machine having tzdata.
CHICAGO = timezone(timedelta(hours=-6), "CST")

#: 21:22 in Chicago on 2026-12-11 — when run 100426 hit its limit.
WHEN = datetime(2026, 12, 12, 3, 22, tzinfo=UTC)

#: 00:50 on 2026-12-12 in Chicago, which is when that limit reset.
RESET = datetime(2026, 12, 12, 6, 50, tzinfo=UTC)


@pytest.fixture(autouse=True)
def zones(monkeypatch: pytest.MonkeyPatch) -> None:
    """Chicago resolves on any machine; everything else is the fixed local zone."""
    real = usage_limit._zone

    def zone(name: str | None) -> Any:
        if name == "America/Chicago":
            return CHICAGO
        return real(name) if name else None

    monkeypatch.setattr(usage_limit, "_zone", zone)
    monkeypatch.setattr(usage_limit, "_local_zone", lambda: CHICAGO)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, datetime]:
    """The time autopilot reads. Tests move ``clock["now"]`` forward."""
    clock = {"now": WHEN}
    monkeypatch.setattr(autopilot, "_now", lambda: clock["now"])
    return clock


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "limit.db")
    tracker.close_connection()
    tracker._init_db()
    notify.forget_posted()
    yield tmp_path
    tracker.close_connection()
    notify.forget_posted()


@pytest.fixture
def posts(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []

    class Reply:
        status_code = 204
        text = ""

    def fake_post(url: str, json: dict[str, Any] | None = None, **kw: Any) -> Reply:
        sent.append(json or {})
        return Reply()

    monkeypatch.setattr("eng_crew.notify.httpx.post", fake_post)
    return sent


@pytest.fixture
def launched(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> object:
        calls.append([str(part) for part in cmd])
        return object()

    monkeypatch.setattr("eng_crew.dispatch.subprocess.Popen", fake_popen)
    return calls


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Builds autopilot starts, recorded at the dispatch seam. For a test that
    also runs the real pipeline, whose git calls need the real subprocess."""
    from eng_crew import dispatch

    started: list[int] = []

    def fake_build(ticket_id: int, **kwargs: Any) -> dispatch.Dispatch:
        started.append(int(ticket_id))
        return dispatch.Dispatch(True, "started", started=True)

    monkeypatch.setattr(dispatch, "build_ticket", fake_build)
    return started


def cfg(**kw: Any) -> Settings:
    kw.setdefault("discord_webhook_url", "https://discord.test/api/webhooks/1/tok")
    kw.setdefault("ticket_review_enabled", False)
    kw.setdefault("wip_limit", 10)
    return Settings(**kw)


def _project(tmp_path: Path, name: str = "proj", *, on: bool = True) -> str:
    root = tmp_path / name
    root.mkdir(exist_ok=True)
    tracker.ensure_project(str(root))
    if on:
        tracker.set_project_autopilot(str(root), enabled=True)
    return str(root)


def _ticket(project: str, title: str = "Do a thing") -> int:
    ticket_id = tracker.add_backlog_item(
        title=title, description=title, project_path=project, claude_md_path="",
        priority=50, acceptance_criteria="- it works", created_by="planner",
    )
    tracker.set_ticket_status(ticket_id, tickets.BACKLOG, tickets.READY, "tester", "setup")
    return ticket_id


def _status(ticket_id: int) -> str:
    return str((tracker.get_backlog_item(ticket_id) or {}).get("status") or "")


def _content(posts: list[dict[str, Any]]) -> str:
    return "\n".join(str(p.get("content", "")) for p in posts)


def _git(*args: str, cwd: str | Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git("init", "-q", "-b", "main", cwd=root)
    _git("config", "user.email", "t@example.com", cwd=root)
    _git("config", "user.name", "Test", cwd=root)
    (root / "app.py").write_text("print('v1')\n", encoding="utf-8")
    _git("add", "app.py", cwd=root)
    _git("commit", "-qm", "init", cwd=root)
    return root


class LimitAtStart:
    """A graph whose very first agent call meets the usage limit."""

    def invoke(self, state: dict[str, Any]) -> dict[str, Any]:
        raise CLIErrorResult(LIMIT)


# ── Criterion 1: the ticket goes back to ready, the run reads as paused ───────

def test_a_limit_at_start_puts_the_ticket_back_to_ready_and_the_run_is_paused(
    db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    posts: list[dict[str, Any]], clock: dict[str, datetime],
) -> None:
    from eng_crew import pipeline
    from eng_crew import run as run_mod

    project = _project(tmp_path, on=False)
    ticket_id = _ticket(project)
    monkeypatch.setattr(pipeline, "_build_graph", lambda settings: LimitAtStart())

    run_mod.run_ticket(ticket_id, actor="tester", settings=cfg())

    assert _status(ticket_id) == tickets.READY, "a usage limit is not a rejection"
    run = tracker.get_ticket_run(ticket_id)
    assert run is not None, "the build recorded no run"
    assert run["status"] == usage_limit.RUN_STATUS
    assert run["status"] != "failed"
    history = [e.get("to_status") for e in tickets.events(ticket_id)]
    assert tickets.REJECTED not in history
    assert any("usage limit" in (e.get("note") or "") for e in tickets.events(ticket_id))


# ── Criterion 2: autopilot pauses for every project, posts once ────────────────

def test_a_limit_pauses_autopilot_for_every_project_and_posts_once(
    db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    posts: list[dict[str, Any]], built: list[int],
    clock: dict[str, datetime],
) -> None:
    from eng_crew import pipeline
    from eng_crew import run as run_mod

    first = _project(tmp_path, "first")
    second = _project(tmp_path, "second")
    building = _ticket(first, "the build that met the limit")
    _ticket(first, "next in the first queue")
    _ticket(second, "next in the second queue")
    monkeypatch.setattr(pipeline, "_build_graph", lambda settings: LimitAtStart())

    run_mod.run_ticket(building, actor="autopilot", settings=cfg())

    # Not switched off — paused, until the reset time read from the message.
    assert autopilot.enabled(first) and autopilot.enabled(second)
    assert autopilot.paused_until() == RESET
    for project in (first, second):
        pulled = autopilot.pull(project, settings=cfg())
        assert not pulled.started
        assert "usage limit" in pulled.detail
    assert built == []

    # A second build meeting the same limit does not post a second time.
    other = tickets.queue(second, limit=1)[0]["id"]
    run_mod.run_ticket(int(other), actor="autopilot", settings=cfg())

    assert len(posts) == 1, _content(posts)
    text = _content(posts)
    assert "12:50 AM" in text, "the reset time, in the user's own time zone"
    assert "America/Chicago" in text
    assert "is off" not in text.lower()


# ── The reset time: read from the message, else one hour ───────────────────────

def test_the_reset_time_is_read_from_the_message_in_its_own_zone() -> None:
    reset = usage_limit.reset_at(LIMIT, now=WHEN)
    assert reset == RESET
    assert reset.utcoffset() == timedelta(hours=-6)
    # A time already past today is tomorrow's.
    assert usage_limit.reset_at(
        "You've hit your session limit · resets 9pm (America/Chicago)", now=WHEN,
    ) == datetime(2026, 12, 13, 3, 0, tzinfo=UTC)
    # No zone in the message: the user's own zone.
    assert usage_limit.reset_at(
        "Claude usage limit reached · resets 11:15pm", now=WHEN,
    ) == datetime(2026, 12, 12, 5, 15, tzinfo=UTC)
    # A date as well as a time.
    assert usage_limit.reset_at(
        "You've hit your weekly limit · resets Dec 14, 9am (America/Chicago)", now=WHEN,
    ) == datetime(2026, 12, 14, 15, 0, tzinfo=UTC)


def test_the_reset_time_falls_back_to_one_hour_when_none_can_be_read() -> None:
    an_hour_later = WHEN + timedelta(hours=1)
    assert usage_limit.reset_at("You've hit your usage limit", now=WHEN) == an_hour_later
    assert usage_limit.reset_at("usage limit · resets soon", now=WHEN) == an_hour_later


def test_only_limit_text_is_a_usage_limit() -> None:
    assert usage_limit.find(CLIErrorResult(LIMIT)) is not None
    wrapped = RuntimeError("the graph failed")
    wrapped.__cause__ = CLIErrorResult(LIMIT)
    assert usage_limit.find(wrapped) is not None
    assert usage_limit.find(CLIErrorResult("Credit balance is too low")) is None
    assert usage_limit.find(RuntimeError(LIMIT)) is None, "only the CLI's error result"


# ── Criterion 3: continue by itself, three times a day at most ─────────────────

def test_after_the_reset_time_autopilot_continues_by_itself(
    db: Path, tmp_path: Path, posts: list[dict[str, Any]],
    launched: list[list[str]], clock: dict[str, datetime],
) -> None:
    project = _project(tmp_path)
    waiting = _ticket(project)
    autopilot.pause_for_usage_limit(LIMIT, settings=cfg())

    clock["now"] = RESET - timedelta(minutes=1)
    assert not autopilot.pull(project, settings=cfg()).started

    clock["now"] = RESET + timedelta(seconds=1)
    pulled = autopilot.pull(project, settings=cfg())

    assert pulled.started and pulled.ticket_id == waiting
    assert autopilot.paused_until() is None
    assert autopilot.enabled(project)
    assert len(launched) == 1


def test_after_three_automatic_continues_in_a_day_it_stops_and_asks_a_person(
    db: Path, tmp_path: Path, posts: list[dict[str, Any]],
    launched: list[list[str]], clock: dict[str, datetime],
) -> None:
    project = _project(tmp_path)
    for n in range(4):
        _ticket(project, f"ticket {n}")

    for n in range(autopilot.MAX_LIMIT_CONTINUES_PER_DAY):
        autopilot.pause_for_usage_limit(
            "You've hit your session limit · resets in a while", settings=cfg(),
        )
        clock["now"] = clock["now"] + timedelta(hours=1, minutes=1)
        assert autopilot.pull(project, settings=cfg()).started, f"continue {n + 1}"
    assert len(launched) == 3
    assert autopilot.enabled(project)

    posted_before = len(posts)
    autopilot.pause_for_usage_limit(
        "You've hit your session limit · resets in a while", settings=cfg(),
    )

    assert not autopilot.enabled(project), "a fourth limit in one day needs a person"
    clock["now"] = clock["now"] + timedelta(hours=2)
    assert not autopilot.pull(project, settings=cfg()).started
    assert len(launched) == 3
    stopped = _content(posts[posted_before:])
    assert len(posts) == posted_before + 1
    assert "3" in stopped and "person" in stopped.lower()


# ── Criterion 4: a build cut off mid-way continues where it stopped ────────────

def test_a_limit_mid_build_keeps_the_work_and_the_next_build_reuses_it(
    db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    posts: list[dict[str, Any]], clock: dict[str, datetime],
) -> None:
    from eng_crew import pipeline
    from eng_crew import run as run_mod

    repo = _repo(tmp_path)
    tracker.ensure_project(str(repo))
    ticket_id = _ticket(str(repo))
    seen: list[dict[str, Any]] = []

    class HalfThenLimit:
        def invoke(self, state: dict[str, Any]) -> dict[str, Any]:
            seen.append(dict(state))
            (Path(state["project_path"]) / "half.py").write_text("x = 1\n", encoding="utf-8")
            raise CLIErrorResult(LIMIT)

    class Finish:
        def invoke(self, state: dict[str, Any]) -> dict[str, Any]:
            seen.append(dict(state))
            assert (Path(state["project_path"]) / "half.py").is_file(), "the work is gone"
            return {**state, "final_summary": "done", "verification_passed": True}

    graphs = iter([HalfThenLimit(), Finish()])
    monkeypatch.setattr(pipeline, "_build_graph", lambda settings: next(graphs))

    run_mod.run_ticket(ticket_id, actor="tester", settings=cfg())
    assert _status(ticket_id) == tickets.READY
    paused = tracker.get_ticket_run(ticket_id)
    assert paused is not None, "the build recorded no run"
    assert paused["status"] == usage_limit.RUN_STATUS
    assert Path(seen[0]["project_path"], "half.py").is_file(), "the worktree was kept"

    run_mod.run_ticket(ticket_id, actor="tester", settings=cfg())

    assert seen[1]["project_path"] == seen[0]["project_path"], "same worktree"
    assert seen[1]["git_branch"] == seen[0]["git_branch"], "same branch"
    assert _status(ticket_id) == tickets.IN_REVIEW


# ── Criterion 5: not a failure, not spend ──────────────────────────────────────

def test_a_limit_is_not_in_the_tickets_failure_history_or_its_spend(
    db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    posts: list[dict[str, Any]], clock: dict[str, datetime],
) -> None:
    from eng_crew import pipeline
    from eng_crew import run as run_mod

    project = _project(tmp_path, on=False)
    ticket_id = _ticket(project)
    monkeypatch.setattr(pipeline, "_build_graph", lambda settings: LimitAtStart())

    run_mod.run_ticket(ticket_id, actor="tester", settings=cfg())
    run_mod.run_ticket(ticket_id, actor="tester", settings=cfg())

    facts = retro.history(ticket_id, cfg())
    assert facts is not None, "the ticket has no history"
    assert facts["failed_runs"] == []
    assert facts["builds"] == 0, "a build the limit stopped is not a build attempt"
    assert facts["rejections"] == 0
    assert tracker.ticket_spend(ticket_id) == 0.0
