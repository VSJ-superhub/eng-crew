"""Discord's /retry and /resume look before they act.

`/retry <ticket_id>` shows why the ticket failed, what it spent against its
budget, and waits for a button before it moves the ticket from `rejected` to
`ready`; it refuses what `eng_crew.retry` refuses unless `force` is given.
`/resume <project>` shows a Claude usage-limit pause and its reset time, and
continues autopilot only once that time has passed.

The commands are thin wrappers over the functions tested here; the confirm
button is driven with a stand-in interaction, since nothing here talks to
Discord.
"""
from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from eng_crew import autopilot, notify, retry, tickets, tracker, usage_limit
from eng_crew.config import Settings
from eng_crew.providers.base import LLMResult

discord_bot = pytest.importorskip(
    "eng_crew.discord_bot", reason="discord.py not installed (optional [discord] extra)"
)

RED = ("Wrote tests for the criteria.\n\n"
       "[RED] FAILED (red phase) — new tests pass without the change")
PYTEST = "Implemented it.\n\n[VERIFICATION FAILED] FAILED (pytest)"

LIMIT = "You've hit your 5-hour limit · resets 12:50am (America/Chicago)"
CHICAGO = timezone(timedelta(hours=-6), "CST")
WHEN = datetime(2026, 12, 12, 3, 22, tzinfo=UTC)
RESET = datetime(2026, 12, 12, 6, 50, tzinfo=UTC)


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "retry.db")
    tracker.close_connection()
    tracker._init_db()
    notify.forget_posted()
    yield tmp_path
    tracker.close_connection()
    notify.forget_posted()


@pytest.fixture
def cfg(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path, wip_limit=3, ticket_budget_usd=20.0,
                    ticket_review_enabled=False, triage_enabled=False)


@pytest.fixture
def project(tmp_path: Path) -> str:
    root = tmp_path / "proj"
    root.mkdir()
    return str(root)


@pytest.fixture
def launched(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake_popen(cmd: list[str], **kw: Any) -> object:
        calls.append([str(part) for part in cmd])
        return object()

    monkeypatch.setattr("eng_crew.dispatch.subprocess.Popen", fake_popen)
    return calls


@pytest.fixture
def zones(monkeypatch: pytest.MonkeyPatch) -> None:
    real = usage_limit._zone
    monkeypatch.setattr(usage_limit, "_zone",
                        lambda name: CHICAGO if name == "America/Chicago"
                        else (real(name) if name else None))
    monkeypatch.setattr(usage_limit, "_local_zone", lambda: CHICAGO)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch, zones: None) -> dict[str, datetime]:
    clock = {"now": WHEN}
    monkeypatch.setattr(autopilot, "_now", lambda: clock["now"])
    return clock


def _ticket(project: str, title: str = "Add a logout button") -> int:
    return tracker.add_backlog_item(
        title=title, description=title, project_path=project, claude_md_path="",
        priority=50, acceptance_criteria="- a user can log out", created_by="planner",
    )


def failed_run(ticket_id: int, project: str, summary: str, *, cost: float = 0.0) -> int:
    current = str((tracker.get_backlog_item(ticket_id) or {}).get("status")
                  or tickets.BACKLOG)
    tracker.set_ticket_status(ticket_id, current, tickets.IN_PROGRESS, "queue", "build started")
    run_id = tracker.create_run("build it", project, ticket_id=ticket_id)
    if cost:
        tracker.log_event(run_id, 0, "single_agent", LLMResult(text="", cost_usd=cost))
    tracker.finish_run(run_id, status="failed", final_summary=summary)
    tracker.set_ticket_status(ticket_id, tickets.IN_PROGRESS, tickets.REJECTED, "queue",
                              f"run {run_id} finished as failed")
    return run_id


def _status(ticket_id: int) -> str:
    return str((tracker.get_backlog_item(ticket_id) or {}).get("status") or "")


class _Response:
    def __init__(self) -> None:
        self.edits: list[str] = []

    async def defer(self, **kw: Any) -> None:
        return None

    async def edit_message(self, content: str = "", **kw: Any) -> None:
        self.edits.append(content)


class _Interaction:
    """Just enough of a discord.Interaction for a button callback."""

    def __init__(self, name: str = "alway") -> None:
        self.user = type("User", (), {"name": name})()
        self.response = _Response()
        self.edited: list[str] = []

    async def edit_original_response(self, content: str = "", **kw: Any) -> None:
        self.edited.append(content)


# ── /retry: cause, spend, budget, then a button ─────────────────────────────

def test_retry_shows_the_cause_spend_and_budget_and_moves_nothing_yet(db: Path, cfg: Settings,
        project: str) -> None:
    ticket_id = _ticket(project)
    failed_run(ticket_id, project, PYTEST, cost=3.0)

    can_confirm, text = discord_bot.retry_preview(ticket_id, settings=cfg)

    assert can_confirm is True
    assert "[VERIFICATION FAILED] FAILED (pytest)" in text
    assert "$3.00" in text and "$20.00" in text
    assert _status(ticket_id) == tickets.REJECTED


def test_the_confirm_button_is_what_moves_the_ticket_to_ready(
        db: Path, cfg: Settings, project: str) -> None:
    ticket_id = _ticket(project)
    failed_run(ticket_id, project, PYTEST)

    async def press(button: str) -> _Interaction:
        view = discord_bot.RetryView(ticket_id, force=False, build=False, settings=cfg)
        interaction = _Interaction()
        await getattr(view, button).callback(interaction)
        return interaction

    asyncio.run(press("cancel"))
    assert _status(ticket_id) == tickets.REJECTED

    pressed = asyncio.run(press("confirm"))
    assert _status(ticket_id) == tickets.READY
    assert any(f"#{ticket_id}" in text for text in pressed.edited)


def test_retry_refuses_when_no_code_change_is_needed(db: Path, cfg: Settings, project: str) -> None:
    ticket_id = _ticket(project)
    failed_run(ticket_id, project, RED)

    can_confirm, text = discord_bot.retry_preview(ticket_id, settings=cfg)

    assert can_confirm is False
    assert "pass without the change" in text
    assert "force" in text
    assert discord_bot.retry_reply(ticket_id, "alway", settings=cfg).startswith("❌")
    assert _status(ticket_id) == tickets.REJECTED


def test_retry_refuses_the_same_failure_twice_in_a_row(
        db: Path, cfg: Settings, project: str) -> None:
    ticket_id = _ticket(project)
    failed_run(ticket_id, project, PYTEST)
    tracker.set_ticket_status(ticket_id, tickets.REJECTED, tickets.READY, "alway", "retry")
    failed_run(ticket_id, project, PYTEST)

    can_confirm, text = discord_bot.retry_preview(ticket_id, settings=cfg)

    assert can_confirm is False
    assert "twice" in text
    assert _status(ticket_id) == tickets.REJECTED


def test_retry_refuses_a_ticket_a_person_rejected(db: Path, cfg: Settings, project: str) -> None:
    ticket_id = _ticket(project)
    tracker.set_ticket_status(ticket_id, tickets.BACKLOG, tickets.IN_REVIEW, "queue", "landed")
    tracker.set_ticket_status(ticket_id, tickets.IN_REVIEW, tickets.REJECTED, "alway",
                              "not what I asked for")

    can_confirm, text = discord_bot.retry_preview(ticket_id, settings=cfg)

    assert can_confirm is False
    assert "alway" in text
    assert _status(ticket_id) == tickets.REJECTED


def test_force_offers_the_button_and_records_the_override(
        db: Path, cfg: Settings, project: str) -> None:
    ticket_id = _ticket(project)
    failed_run(ticket_id, project, RED)

    can_confirm, text = discord_bot.retry_preview(ticket_id, force=True, settings=cfg)
    assert can_confirm is True
    assert "pass without the change" in text   # the reason is still shown

    reply = discord_bot.retry_reply(ticket_id, "alway", force=True, settings=cfg)

    assert not reply.startswith("❌")
    assert _status(ticket_id) == tickets.READY
    assert any((e.get("note") or "").startswith(retry.NOTE_PREFIX)
               and "forced" in e["note"] and e["actor"] == "alway"
               for e in tickets.events(ticket_id))


def test_retry_warns_when_the_budget_is_nearly_spent(db: Path, cfg: Settings, project: str) -> None:
    ticket_id = _ticket(project)
    failed_run(ticket_id, project, PYTEST, cost=17.0)

    can_confirm, text = discord_bot.retry_preview(ticket_id, settings=cfg)

    assert can_confirm is True
    assert "⚠️" in text
    assert f"eng-crew budget {ticket_id}" in text


# ── build:true ──────────────────────────────────────────────────────────────

def test_build_true_starts_the_build_at_once(db: Path, cfg: Settings, project: str,
        launched: list[list[str]]) -> None:
    ticket_id = _ticket(project)
    failed_run(ticket_id, project, PYTEST)

    reply = discord_bot.retry_reply(ticket_id, "alway", build=True, settings=cfg)

    assert reply.startswith("🚀")
    assert _status(ticket_id) == tickets.IN_PROGRESS
    assert len(launched) == 1


def test_without_build_the_ticket_waits_for_autopilot_or_build(db: Path, cfg: Settings,
        project: str, launched: list[list[str]]) -> None:
    ticket_id = _ticket(project)
    failed_run(ticket_id, project, PYTEST)

    reply = discord_bot.retry_reply(ticket_id, "alway", settings=cfg)

    assert _status(ticket_id) == tickets.READY
    assert launched == []
    assert f"/build {ticket_id}" in reply


def test_build_true_is_held_by_the_wip_limit(db: Path, project: str, launched: list[list[str]],
        tmp_path: Path) -> None:
    cfg = Settings(data_dir=tmp_path, wip_limit=1, ticket_review_enabled=False,
                   triage_enabled=False)
    busy = _ticket(project, "Something else")
    tracker.set_ticket_status(busy, tickets.BACKLOG, tickets.IN_PROGRESS, "queue", "x")
    ticket_id = _ticket(project)
    failed_run(ticket_id, project, PYTEST)

    reply = discord_bot.retry_reply(ticket_id, "alway", build=True, settings=cfg)

    assert "WIP limit" in reply
    assert _status(ticket_id) == tickets.READY
    assert launched == []


# ── /resume ─────────────────────────────────────────────────────────────────

def _autopilot_project(project: str) -> dict[str, str]:
    tracker.ensure_project(project)
    tracker.set_project_autopilot(project, enabled=True)
    return {"name": "proj", "path": project}


def _ready(project: str) -> int:
    ticket_id = _ticket(project, "Waiting for the limit")
    tracker.set_ticket_status(ticket_id, tickets.BACKLOG, tickets.READY, "alway", "approved")
    return ticket_id


def test_resume_before_the_reset_says_so_and_starts_nothing(db: Path, cfg: Settings, project: str,
        launched: list[list[str]], clock: dict[str, datetime]) -> None:
    target = _autopilot_project(project)
    waiting = _ready(project)
    autopilot.pause_for_usage_limit(LIMIT, settings=cfg)
    clock["now"] = RESET - timedelta(minutes=5)

    reply = discord_bot.resume_reply(target, "alway", settings=cfg)

    assert "12:50 AM" in reply
    assert "nothing" in reply.lower()
    assert launched == []
    assert _status(waiting) == tickets.READY
    assert autopilot.paused_until() is not None


def test_resume_after_the_reset_continues_autopilot_at_once(db: Path, cfg: Settings, project: str,
        launched: list[list[str]], clock: dict[str, datetime]) -> None:
    target = _autopilot_project(project)
    waiting = _ready(project)
    autopilot.pause_for_usage_limit(LIMIT, settings=cfg)
    clock["now"] = RESET + timedelta(minutes=1)

    reply = discord_bot.resume_reply(target, "alway", settings=cfg)

    assert f"#{waiting}" in reply
    assert _status(waiting) == tickets.IN_PROGRESS
    assert len(launched) == 1
    assert autopilot.usage_limit_pause() is None


def test_resume_with_no_pause_says_so_and_starts_nothing(db: Path, cfg: Settings, project: str,
        launched: list[list[str]], clock: dict[str, datetime]) -> None:
    target = _autopilot_project(project)
    _ready(project)

    reply = discord_bot.resume_reply(target, "alway", settings=cfg)

    assert "no" in reply.lower() and "pause" in reply.lower()
    assert launched == []


# ── one /retry, folded onto main's ──────────────────────────────────────────

def _bot_source() -> str:
    return Path(discord_bot.__file__).read_text(encoding="utf-8")


def test_the_bot_defines_one_retry_reply_and_one_cmd_retry_and_ruff_finds_no_f811() -> None:
    import ast
    import shutil
    import subprocess

    tree = ast.parse(_bot_source())
    names = [node.name for node in ast.walk(tree)
             if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
    assert names.count("retry_reply") == 1
    assert names.count("cmd_retry") == 1
    # ...and that one is the folded /retry, with the pre-flight check's force.
    import inspect
    assert "force" in inspect.signature(discord_bot.retry_reply).parameters
    assert "force" in inspect.signature(discord_bot.cmd_retry.callback).parameters
    assert [c.name for c in discord_bot.bot.tree.get_commands()].count("retry") == 1

    ruff = shutil.which("ruff")
    if ruff:
        found = subprocess.run([ruff, "check", "--select", "F811", "--no-cache",
                                discord_bot.__file__], capture_output=True, text=True)
        assert found.returncode == 0, found.stdout + found.stderr


def test_slash_retry_offers_force_and_build_and_shows_the_check_before_moving() -> None:
    import inspect

    command = discord_bot.bot.tree.get_command("retry")
    assert {"ticket_id", "force", "build"} <= {p.name for p in command.parameters}
    source = inspect.getsource(command.callback)
    # The command itself only previews; the Retry button is what moves anything.
    assert "retry_preview" in source and "RetryView" in source
    assert "retry_reply" not in source.replace("RetryView", "")
    assert discord_bot.bot.tree.get_command("resume") is not None


def test_discord_and_the_cli_share_the_check_in_eng_crew_retry(
        db: Path, cfg: Settings, project: str, monkeypatch: pytest.MonkeyPatch) -> None:
    ticket_id = _ticket(project)
    failed_run(ticket_id, project, PYTEST)
    seen: list[str] = []
    real_check = retry.check

    def spy(tid: int, settings: Any = None) -> retry.Check:
        seen.append("check")
        return real_check(tid, settings)

    monkeypatch.setattr(retry, "check", spy)
    discord_bot.retry_preview(ticket_id, settings=cfg)
    discord_bot.retry_reply(ticket_id, "alway", settings=cfg)
    assert seen == ["check", "check"]


def test_retry_without_build_never_reaches_build_reply(
        db: Path, cfg: Settings, project: str, monkeypatch: pytest.MonkeyPatch) -> None:
    ticket_id = _ticket(project)
    failed_run(ticket_id, project, PYTEST)
    built: list[int] = []

    def _build_reply(tid: int, actor: str, settings: Any = None) -> str:
        built.append(tid)
        return "🚀 built"

    monkeypatch.setattr(discord_bot, "build_reply", _build_reply)

    discord_bot.retry_reply(ticket_id, "alway", settings=cfg)
    assert built == [] and _status(ticket_id) == tickets.READY

    tracker.set_ticket_status(ticket_id, tickets.READY, tickets.IN_PROGRESS, "queue", "x")
    failed_run(ticket_id, project, "Implemented.\n\n[VERIFICATION FAILED] FAILED (build)")
    assert discord_bot.retry_reply(ticket_id, "alway", build=True, settings=cfg) == "🚀 built"
    assert built == [ticket_id]


def test_task_reply_stays_removed_beside_the_new_resume() -> None:
    assert hasattr(discord_bot, "resume_reply")
    assert not hasattr(discord_bot, "task_reply")
    assert "def task_reply" not in _bot_source()
