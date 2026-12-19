"""A session that names its tools is limited to them.

Under --dangerously-skip-permissions, which every eng-crew agent session runs
with, --allowedTools only *pre-approves* tools: a session given
`--allowedTools Read` still ran Bash. --tools is the flag that decides which
built-in tools exist in the session at all, so it is what a tool list must
become on the command line. These tests read the real argv each role builds.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from eng_crew import calibrate, discuss, manager, mcp_policy, resolve, review, tracker
from eng_crew.agents.simple_executor import SimpleExecutorAgent
from eng_crew.agents.single_agent import SingleAgentEngineer
from eng_crew.agents.verifier import VerifierAgent
from eng_crew.config import Settings
from eng_crew.providers.claude_cli import ClaudeCLIProvider
from eng_crew.state import TeamState

AGENT_SERVER = "weather"


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], str | None]]:
    """Records (argv, the tool list the caller named) for every CLI call."""
    seen: list[tuple[list[str], str | None]] = []
    real_build = ClaudeCLIProvider._build_cmd

    def build(self: ClaudeCLIProvider, model: str, prompt: str,
              kwargs: dict[str, Any]) -> list[str]:
        cmd = real_build(self, model, prompt, kwargs)
        seen.append((list(cmd), kwargs.get("allowed_tools")))
        return cmd

    def fake_stream(self: ClaudeCLIProvider, cmd: list[str], cwd: str,
                    prompt: str = "") -> Iterator[dict[str, Any]]:
        yield {
            "type": "result", "subtype": "success", "result": "ok",
            "session_id": "sess",
            "usage": {"input_tokens": 1, "output_tokens": 1},
            "total_cost_usd": 0.0,
        }

    monkeypatch.setattr(ClaudeCLIProvider, "_build_cmd", build)
    monkeypatch.setattr(ClaudeCLIProvider, "_stream", fake_stream)
    monkeypatch.setattr(tracker, "log_event", lambda *a, **k: None)
    return seen


def _tools_of(cmd: list[str]) -> list[str]:
    assert "--tools" in cmd, f"the session is not restricted to its tools: {cmd}"
    return [t for t in cmd[cmd.index("--tools") + 1].split(",") if t]


def _cmd(**kwargs: Any) -> list[str]:
    return ClaudeCLIProvider()._build_cmd("claude-sonnet-5-5", "do a thing", kwargs)


# --- the roles ------------------------------------------------------------


def _state(tmp_path: Path) -> TeamState:
    return cast(TeamState, {"raw_task": "add a thing", "project_path": str(tmp_path),
                            "run_id": 0})


def _simple(tmp_path: Path) -> None:
    SimpleExecutorAgent(Settings()).run(_state(tmp_path))


def _builder(tmp_path: Path) -> None:
    SingleAgentEngineer(Settings()).run(_state(tmp_path))


def _repair(tmp_path: Path) -> None:
    class _Failed:
        def failure_report(self) -> str:
            return "pytest: 1 failed"

    VerifierAgent(Settings())._repair(_state(tmp_path), _Failed(), 0, 1)


def _manager(tmp_path: Path) -> None:
    manager.chat("what should we build?", project_path=str(tmp_path))


def _discussion(tmp_path: Path) -> None:
    discuss.discuss("how does the queue work?", project_path=str(tmp_path))


def _resolver(tmp_path: Path) -> None:
    resolve._ask_agent({"id": 7, "title": "a ticket"}, "main", ["a.py"], tmp_path,
                       0, Settings(), None)


def _calibration(tmp_path: Path) -> None:
    calibrate.claude_builder(calibrate.BuildRequest(
        ticket_id=7, task="add a thing", worktree=tmp_path,
        project_path=str(tmp_path), base_commit="abc123",
        model="claude-sonnet-5-5", effort="medium", max_turns=5,
    ), Settings())


Calls = list[tuple[list[str], str | None]]

ROLES: dict[str, Callable[[Path], None]] = {
    "simple executor": _simple,
    "single-agent builder": _builder,
    "verifier repair pass": _repair,
    "manager": _manager,
    "discussion agent": _discussion,
    "conflict resolver": _resolver,
    "calibration": _calibration,
}


# --- criterion 1: allowed_tools becomes --tools, exactly -------------------


def test_allowed_tools_become_the_sessions_only_built_in_tools() -> None:
    cmd = _cmd(allowed_tools="Glob,Grep,Read,Edit")
    assert _tools_of(cmd) == ["Glob", "Grep", "Read", "Edit"]
    # --allowedTools cannot restrict under --dangerously-skip-permissions; a
    # tool list on the command line must not lean on it.
    assert "--allowedTools" not in cmd


def test_a_session_that_names_no_tools_keeps_the_default_set() -> None:
    cmd = _cmd()
    assert "--tools" not in cmd
    assert "--allowedTools" not in cmd


# --- criterion 2: each role is limited to the list it names ---------------


@pytest.mark.parametrize("role", sorted(ROLES))
def test_every_session_is_limited_to_the_tools_it_names(
    role: str, calls: Calls, tmp_path: Path
) -> None:
    ROLES[role](tmp_path)
    assert calls, f"the {role} made no CLI call"
    cmd, named = calls[-1]
    assert named, f"the {role} names no tool list"
    assert _tools_of(cmd) == named.split(","), (
        f"the {role} could use built-in tools outside {named}"
    )


# --- criterion 3: a list without Bash means no Bash -----------------------


def test_a_tool_list_without_bash_carries_tools_without_bash() -> None:
    cmd = _cmd(allowed_tools="Read,Grep,Glob")
    tools = _tools_of(cmd)
    assert "Bash" not in tools
    assert tools == ["Read", "Grep", "Glob"]


@pytest.mark.parametrize("role", ["manager", "discussion agent", "simple executor"])
def test_the_read_only_roles_cannot_run_bash(role: str, calls: Calls, tmp_path: Path) -> None:
    ROLES[role](tmp_path)
    cmd, _ = calls[-1]
    assert "Bash" not in _tools_of(cmd), f"the {role} can still run Bash"


# --- criterion 4: MCP tools from the explicit config survive --tools -----


@pytest.mark.parametrize("role", sorted(ROLES))
def test_configured_mcp_servers_still_reach_a_restricted_session(
    role: str, calls: Calls, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENG_CREW_AGENT_MCP_SERVERS",
                       json.dumps({AGENT_SERVER: {"command": "weather-mcp"}}))
    ROLES[role](tmp_path)
    cmd, _ = calls[-1]
    tools = _tools_of(cmd)
    # --tools names built-in tools only; MCP tools come from --mcp-config and
    # are not filtered by it. So the list must stay built-in names, and the
    # configured server must still be on the command line beside it.
    assert not any(t.startswith("mcp__") for t in tools), tools
    payload = json.loads(cmd[cmd.index(mcp_policy.CONFIG_FLAG) + 1])
    assert AGENT_SERVER in payload["mcpServers"], (
        f"the {role} lost its configured MCP server"
    )


def test_the_provider_documents_that_tools_restricts_built_ins_only() -> None:
    import inspect

    from eng_crew.providers import claude_cli

    source = inspect.getsource(claude_cli.ClaudeCLIProvider._build_cmd)
    assert '"--tools"' in source
    assert "built-in" in source and "MCP" in source


# --- criterion 5: the reviewer sandbox is unchanged -----------------------


def test_the_reviewer_sandbox_is_exactly_as_before(calls: Calls) -> None:
    ClaudeCLIProvider().call("claude-haiku-5-5", "judge this", **review.SANDBOX_KWARGS)
    cmd, named = calls[-1]
    assert named is None
    denied = cmd[cmd.index("--disallowedTools") + 1].split(",")
    assert denied == list(review.NO_TOOLS)
    assert "--tools" not in cmd and "--allowedTools" not in cmd
    assert cmd[cmd.index("--max-turns") + 1] == "1"
    assert json.loads(cmd[cmd.index(mcp_policy.CONFIG_FLAG) + 1])["mcpServers"] == {}


# --- criterion 6: the project says how tool lists are enforced -----------


def test_claude_md_says_tool_lists_are_enforced_with_tools() -> None:
    text = (Path(__file__).resolve().parents[1] / "CLAUDE.md").read_text(encoding="utf-8")
    assert "--tools" in text
    assert "rather than `--allowedTools`" in text
