"""The MCP server's set_autopilot tool.

A remote Claude connector reaches eng-crew only through the MCP server, so the
switch the CLI (`eng-crew autopilot <path> on|off`) and Discord (`/autopilot`)
already have is exposed there too. These assert that:

  - the tool turns a registered project's autopilot on and off through
    ``autopilot.set_enabled``, the function the CLI and Discord call;
  - the change is made in the name of a person, never an eng-crew robot;
  - an unknown project is refused with a reason, and is not registered;
  - the reply states the new autopilot state.
"""
from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

mcp_server = pytest.importorskip(
    "eng_crew.mcp_server", reason="mcp SDK not installed (optional [mcp] extra)"
)

from eng_crew import autopilot, console, tickets, tracker  # noqa: E402


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A registered project in an empty database, autopilot off."""
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "mcp_autopilot.db")
    tracker.close_connection()
    tracker._init_db()
    proj = tmp_path / "proj"
    proj.mkdir()
    tracker.ensure_project(str(proj))
    assert not autopilot.enabled(str(proj))
    yield str(proj)
    tracker.close_connection()


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every call the tool makes to autopilot.set_enabled, passed through."""
    seen: list[dict[str, Any]] = []
    real = autopilot.set_enabled

    def spy(project_path: str, on: bool, actor: str = "user", **kwargs: Any) -> Any:
        seen.append({"path": project_path, "on": on, "actor": actor})
        return real(project_path, on, actor, **kwargs)

    monkeypatch.setattr(autopilot, "set_enabled", spy)
    return seen


def _schema() -> dict[str, Any]:
    import asyncio

    result = mcp_server.mcp.list_tools()
    if asyncio.iscoroutine(result):
        result = asyncio.run(result)
    tool = next(t for t in result if t.name == "set_autopilot")
    schema: dict[str, Any] = getattr(tool, "input_schema", None) or tool.inputSchema
    return schema


def test_set_autopilot_takes_a_project_and_a_state() -> None:
    schema = _schema()
    assert set(schema["properties"]) == {"project_path", "state"}
    assert set(schema.get("required", [])) == {"project_path", "state"}


# --- on ---------------------------------------------------------------------------


def test_set_autopilot_on_turns_it_on_through_the_cli_and_discord_path(
        project: str, calls: list[dict[str, Any]]) -> None:
    out = mcp_server.set_autopilot(project, "on")

    assert autopilot.enabled(project)
    assert [c["on"] for c in calls] == [True]
    assert "autopilot is on" in out.lower()
    assert "cap" in out


def test_set_autopilot_accepts_any_case_and_spacing(project: str) -> None:
    mcp_server.set_autopilot(project, "  ON ")
    assert autopilot.enabled(project)


# --- off --------------------------------------------------------------------------


def test_set_autopilot_off_turns_it_off_through_the_cli_and_discord_path(
        project: str, calls: list[dict[str, Any]]) -> None:
    autopilot.set_enabled(project, True, "tester")
    calls.clear()

    out = mcp_server.set_autopilot(project, "off")

    assert not autopilot.enabled(project)
    assert [c["on"] for c in calls] == [False]
    assert "autopilot is off" in out.lower()


# --- actor ------------------------------------------------------------------------


def test_the_change_is_recorded_in_a_persons_name_not_a_robots(
        project: str, calls: list[dict[str, Any]],
        caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger=autopilot.log.name):
        mcp_server.set_autopilot(project, "on")

    actor = calls[0]["actor"]
    assert actor and actor.strip().lower() not in tickets.ROBOTS
    assert any("autopilot on" in r.getMessage() and f"by {actor}" in r.getMessage()
               for r in caplog.records)


# --- refusals ---------------------------------------------------------------------


def test_an_unknown_project_is_refused_with_a_reason_and_not_registered(
        project: str, tmp_path: Path, calls: list[dict[str, Any]]) -> None:
    stranger = tmp_path / "never-registered"
    stranger.mkdir()
    before = tracker.list_projects(active_only=False)

    out = mcp_server.set_autopilot(str(stranger), "on")

    assert out.startswith("Error:")
    assert "no project" in out and str(stranger) in out
    assert "list_projects" in out
    assert calls == []
    assert tracker.get_project_by_path(str(stranger)) is None
    assert tracker.list_projects(active_only=False) == before


def test_a_state_other_than_on_or_off_is_refused(
        project: str, calls: list[dict[str, Any]]) -> None:
    out = mcp_server.set_autopilot(project, "maybe")

    assert out.startswith("Error:")
    assert "'on' or 'off'" in out
    assert calls == []
    assert not autopilot.enabled(project)


# --- Console classification -------------------------------------------------------


def test_the_console_asks_every_time_before_switching_autopilot() -> None:
    """Switching autopilot on lets the queue spend: never an Always allow."""
    assert "set_autopilot" not in console.OWN_READ_ONLY_TOOLS
    action, _note = console._OWN_TOOLS["set_autopilot"]
    assert action
    rules, label = console.always_rules("mcp__project-starter__set_autopilot", {})
    assert not rules and label is None
