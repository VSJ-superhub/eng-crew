"""The MCP server's read-only tracker tools, and a dashboard it did not start.

A remote Claude connector reaches eng-crew only through the MCP server, so the
tracker views Discord and the CLI already have — the backlog, one ticket, the
roadmap — are exposed there too. These assert that:

  - the tools say exactly what `/backlog`, `/ticket` and `/roadmap` say, because
    they render the same reads of the tracker;
  - they work without the optional `discord` library;
  - they only read: no ticket, run or event changes, no process, no file;
  - the Console may always-allow them, and still not the tools that act;
  - services_status and start_services see a dashboard that answers on the
    configured port even when the service manager did not start it.
"""
from __future__ import annotations

import socket
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

mcp_server = pytest.importorskip(
    "eng_crew.mcp_server", reason="mcp SDK not installed (optional [mcp] extra)"
)

from eng_crew import console, review, tickets, tracker  # noqa: E402

TRACKER_TOOLS = ("list_tickets", "show_ticket", "show_roadmap")
PROJECT = "/proj"
CFG = {"name": "proj", "path": PROJECT}


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "mcp_tracker.db")
    tracker.close_connection()
    tracker._init_db()
    yield tmp_path
    tracker.close_connection()


def make_ticket(*, title: str = "do a thing", criteria: str = "- it works",
                priority: int = 50, depends_on: list[int] | None = None,
                area: str = "", project: str = PROJECT) -> int:
    return tracker.add_backlog_item(
        title, "the details", project, "", priority=priority,
        acceptance_criteria=criteria, depends_on=depends_on, area=area,
    )


def finish(ticket_id: int) -> None:
    for status in (tickets.READY, tickets.IN_PROGRESS, tickets.IN_REVIEW,
                   tickets.IN_QA, tickets.DONE):
        tickets.move(ticket_id, status, "tester")


@pytest.fixture
def populated(db: Path) -> dict[str, int]:
    """A project with every view's interesting cases in it."""
    done = make_ticket(title="engine core", area="Engine", priority=1)
    finish(done)
    blocker = make_ticket(title="login page", area="Website", priority=2)
    tickets.move(blocker, tickets.READY, "tester")
    tickets.move(blocker, tickets.IN_PROGRESS, "tester")
    blocked = make_ticket(title="profile page", area="Website", priority=3,
                          depends_on=[blocker, done])
    vague = make_ticket(title="vague idea", criteria="", priority=4)
    run_id = tracker.create_run("login page", PROJECT, ticket_id=blocker)
    tracker.update_run_branch(run_id, "ai-team/login")
    tracker.update_run_base(run_id, "ai-team/engine", "prerequisite")
    tickets.note(blocker, review.REVIEWER_ACTOR,
                 f"{review.NOTE_PREFIX} {review.CHANGES_REQUESTED}: the form has no labels")
    return {"done": done, "blocker": blocker, "blocked": blocked, "vague": vague}


def _discord_bot() -> Any:
    return pytest.importorskip("eng_crew.discord_bot",
                               reason="discord library not installed")


def _both(title_body: tuple[str, str], out: str) -> None:
    title, body = title_body
    assert title in out
    assert body in out


# --- registration ---------------------------------------------------------------


def _schema(name: str) -> dict[str, Any]:
    import asyncio

    result = mcp_server.mcp.list_tools()
    if asyncio.iscoroutine(result):
        result = asyncio.run(result)
    tool = next(t for t in result if t.name == name)
    schema: dict[str, Any] = getattr(tool, "input_schema", None) or tool.inputSchema
    return schema


def test_the_three_tracker_tools_take_the_arguments_backlog_does() -> None:
    assert set(_schema("list_tickets")["properties"]) == {"project_path", "status", "limit"}
    assert set(_schema("list_tickets").get("required", [])) == {"project_path"}
    assert set(_schema("show_ticket")["properties"]) == {"ticket_id", "agent_prompt"}
    assert set(_schema("show_ticket").get("required", [])) == {"ticket_id"}
    assert set(_schema("show_roadmap")["properties"]) >= {"project_path"}
    assert set(_schema("show_roadmap").get("required", [])) == {"project_path"}


# --- content matches the Discord views ---------------------------------------------


def test_list_tickets_says_what_backlog_says(populated: dict[str, int]) -> None:
    out = mcp_server.list_tickets(PROJECT)
    _both(_discord_bot().render_backlog(CFG), out)
    assert "1/3 in flight (2 slot(s) free)" in out
    assert f"#{populated['vague']}" in out and "no criteria" in out
    assert "blocked by" in out and f"#{populated['blocker']}" in out
    assert "$0.00/$20.00" in out and "p3" in out


def test_list_tickets_filters_and_reports_overflow_like_backlog(populated: dict[str, int]) -> None:
    for i in range(6):
        make_ticket(title=f"extra {i}", priority=10 + i)
    bot = _discord_bot()

    out = mcp_server.list_tickets(PROJECT, limit=3)
    _both(bot.render_backlog(CFG, limit=3), out)
    assert "more" in out

    ready_only = mcp_server.list_tickets(PROJECT, status=tickets.BACKLOG)
    _both(bot.render_backlog(CFG, status=tickets.BACKLOG), ready_only)
    assert "engine core" not in ready_only


def test_show_ticket_says_what_ticket_says(populated: dict[str, int]) -> None:
    bot = _discord_bot()
    for key in ("blocker", "blocked", "vague"):
        out = mcp_server.show_ticket(populated[key])
        _both(bot.render_ticket(populated[key]), out)

    blocker = mcp_server.show_ticket(populated["blocker"])
    assert "ai-team/login" in blocker and "ai-team/engine" in blocker
    assert review.CHANGES_REQUESTED in blocker and "no labels" in blocker
    assert "in_progress" in blocker and "Website" in blocker
    assert "Depends on" in mcp_server.show_ticket(populated["blocked"])
    assert "No acceptance criteria" in mcp_server.show_ticket(populated["vague"])


def test_show_ticket_of_an_unknown_id_is_a_plain_message(db: Path) -> None:
    out = mcp_server.show_ticket(987654)
    assert "no such ticket" in out.lower()
    assert "Traceback" not in out


def test_show_roadmap_says_what_roadmap_says(populated: dict[str, int]) -> None:
    out = mcp_server.show_roadmap(PROJECT)
    _both(_discord_bot().render_roadmap(CFG), out)
    assert "Engine" in out and "Website" in out and "Unassigned" in out
    assert "blocked" in out.lower() and f"#{populated['blocker']}" in out
    # The same tally the CLI prints: every state the roadmap counted.
    board = tickets.roadmap(PROJECT)
    for state in tickets.ROADMAP_STATES:
        if board["counts"][state]:
            assert f"{tickets.ROADMAP_LABELS[state]} {board['counts'][state]}" in out


def test_show_roadmap_is_bounded_like_roadmap(db: Path) -> None:
    for i in range(80):
        make_ticket(title=f"a long roadmap title number {i} " + "x" * 50, priority=i)
    out = mcp_server.show_roadmap(PROJECT)
    _both(_discord_bot().render_roadmap(CFG), out)
    assert len(out) < 4096


# --- no discord library -------------------------------------------------------------


def test_the_tracker_tools_work_without_the_discord_library(
    populated: dict[str, int], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "discord", None)       # import discord fails
    monkeypatch.setitem(sys.modules, "discord.app_commands", None)
    monkeypatch.delitem(sys.modules, "eng_crew.discord_bot", raising=False)

    listed = mcp_server.list_tickets(PROJECT)
    shown = mcp_server.show_ticket(populated["blocked"])
    mapped = mcp_server.show_roadmap(PROJECT)

    assert "profile page" in listed and "WIP" in listed
    assert "profile page" in shown and "Acceptance criteria" in shown
    assert "Website" in mapped
    assert "eng_crew.discord_bot" not in sys.modules


# --- read-only ----------------------------------------------------------------------


def _snapshot(db_path: Path) -> dict[str, list[Any]]:
    con = sqlite3.connect(db_path)
    try:
        return {
            table: con.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
            for table in ("backlog_items", "runs", "ticket_events")
        }
    finally:
        con.close()


def test_the_tracker_tools_only_read(
    populated: dict[str, int], db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbidden(*_a: object, **_k: object) -> None:
        raise AssertionError("a read-only tool tried to act")

    monkeypatch.setattr(subprocess, "Popen", _forbidden)
    monkeypatch.setattr(mcp_server, "_save_state", _forbidden)
    monkeypatch.setattr(tickets, "move", _forbidden)
    monkeypatch.setattr(tickets, "note", _forbidden)
    before = _snapshot(db / "mcp_tracker.db")
    files = sorted(p.name for p in db.iterdir() if not p.name.startswith("mcp_tracker.db"))

    mcp_server.list_tickets(PROJECT)
    mcp_server.list_tickets(PROJECT, status=tickets.READY, limit=2)
    for ticket_id in populated.values():
        mcp_server.show_ticket(ticket_id)
    mcp_server.show_ticket(987654)
    mcp_server.show_roadmap(PROJECT)

    assert _snapshot(db / "mcp_tracker.db") == before
    assert sorted(p.name for p in db.iterdir()
                  if not p.name.startswith("mcp_tracker.db")) == files


# --- Console classification ------------------------------------------------------


@pytest.mark.parametrize("name", TRACKER_TOOLS)
def test_the_console_may_always_allow_the_tracker_tools(name: str) -> None:
    assert name in console.OWN_READ_ONLY_TOOLS
    action, note = console._OWN_TOOLS[name]
    assert action and "Read-only" in note
    rules, label = console.always_rules(f"mcp__project-starter__{name}", {})
    assert rules and label


@pytest.mark.parametrize("name", ["run_task", "resume_run", "start_services", "stop_services"])
def test_the_tools_that_act_stay_ask_every_time(name: str) -> None:
    assert name not in console.OWN_READ_ONLY_TOOLS
    rules, label = console.always_rules(f"mcp__project-starter__{name}", {})
    assert not rules and label is None


# --- a dashboard the service manager did not start -----------------------------------


@pytest.fixture
def state_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "services_state.json"
    monkeypatch.setattr(mcp_server, "_STATE_FILE", path)
    monkeypatch.setenv("ENG_CREW_DASHBOARD_PORT", "9000")
    return path


def _listener_on(port: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_server, "_port_in_use", lambda p: p == port)


@pytest.mark.parametrize("state", [None, "", '{"services": {}}',
                                   '{"services": {"dashboard": {"pid": 4242, "port": 9000}}}',
                                   '{"services": {"dashboard": {"pid": 4242, "port": 9005}}}'])
def test_services_status_sees_an_unmanaged_dashboard(
    state_file: Path, monkeypatch: pytest.MonkeyPatch, state: str | None,
) -> None:
    if state is not None:
        state_file.write_text(state)
    _listener_on(9000, monkeypatch)
    monkeypatch.setattr(mcp_server, "_is_running", lambda pid: False)

    out = mcp_server.services_status()

    assert "No services started yet" not in out
    line = next(ln for ln in out.splitlines() if "dashboard" in ln)
    assert "running" in line and "stopped" not in line
    assert "http://localhost:9000" in line


def test_services_status_sees_a_real_listener_on_the_configured_port(
    state_file: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        monkeypatch.setenv("ENG_CREW_DASHBOARD_PORT", str(port))
        monkeypatch.setattr(mcp_server, "_is_running", lambda pid: False)

        out = mcp_server.services_status()

    line = next(ln for ln in out.splitlines() if "dashboard" in ln)
    assert "running" in line and f"http://localhost:{port}" in line


def test_services_status_still_reports_a_dead_dashboard_as_stopped(
    state_file: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_file.write_text('{"services": {"dashboard": {"pid": 4242, "port": 9000}}}')
    monkeypatch.setattr(mcp_server, "_port_in_use", lambda p: False)
    monkeypatch.setattr(mcp_server, "_is_running", lambda pid: False)

    out = mcp_server.services_status()

    line = next(ln for ln in out.splitlines() if "dashboard" in ln)
    assert "stopped" in line and "http://" not in line


def test_services_status_reports_a_managed_dashboard_with_its_pid(
    state_file: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_file.write_text('{"services": {"dashboard": {"pid": 4242, "port": 9000}}}')
    _listener_on(9000, monkeypatch)
    monkeypatch.setattr(mcp_server, "_is_running", lambda pid: pid == 4242)

    out = mcp_server.services_status()

    line = next(ln for ln in out.splitlines() if "dashboard" in ln)
    assert "running" in line and "pid=4242" in line and "http://localhost:9000" in line


class _FakeProc:
    def __init__(self, pid: int) -> None:
        self.pid = pid


@pytest.mark.parametrize("state", [None, '{"services": {}}',
                                   '{"services": {"dashboard": {"pid": 4242, "port": 9005}}}'])
def test_start_services_launches_no_second_dashboard(
    state_file: Path, monkeypatch: pytest.MonkeyPatch, state: str | None,
) -> None:
    if state is not None:
        state_file.write_text(state)
    _listener_on(9000, monkeypatch)
    monkeypatch.setattr(mcp_server, "_is_running", lambda pid: pid == 777)
    monkeypatch.setattr(mcp_server.time, "sleep", lambda s: None)

    def _no_dashboard(*_a: object, **_k: object) -> None:
        raise AssertionError("start_services launched a second dashboard")

    monkeypatch.setattr(subprocess, "Popen", _no_dashboard)
    bots = []

    def _fake_popen(args: list[str], cwd: str | None = None,
                    log: object = None) -> _FakeProc:
        bots.append(args)
        return _FakeProc(777)

    monkeypatch.setattr(mcp_server, "_popen", _fake_popen)
    monkeypatch.setattr(mcp_server.discord_service, "preflight", lambda env: [])
    monkeypatch.setattr(mcp_server.discord_service, "log_path",
                        lambda: state_file.parent / "discord_bot.log")
    monkeypatch.setattr(mcp_server.discord_service, "open_log",
                        lambda: open(state_file.parent / "discord_bot.log", "a"))

    out = mcp_server.start_services()

    line = next(ln for ln in out.splitlines() if "dashboard" in ln)
    assert "already" in line and "http://localhost:9000" in line
    assert "started" not in line
    # The Discord bot is started exactly as before.
    assert bots and bots[0][-1] == "eng_crew.discord_bot"
    assert "discord    started (pid 777)" in out
