"""What an agent CLI session eng-crew starts is allowed to load, and to do.

Three dangers are under test here.

A session that inherits the user's *own* settings inherits their hooks — a
SessionStart hook that injects a cross-project brief, a Stop hook that posts
somewhere — and pays for them on every call eng-crew makes. So every session
loads project settings only (``--setting-sources project``).

A session with file and shell tools can push a branch, move main, edit the
checkout the user is sitting in, or read and rewrite a `.env`. So eng-crew
gives every session its *own* hooks through its own settings file: a PreToolUse
guard that refuses those calls, and a SessionStart `compact` hook that puts the
ticket back after a compaction. The target project receives no files for this.

And a prompt that carries the project's CLAUDE.md when the CLI is about to load
that same file from the session's working directory pays for it twice.
"""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from eng_crew import discuss, hooks, manager, project_context, review
from eng_crew.agents.single_agent import SingleAgentEngineer
from eng_crew.agents.verifier import VerifierAgent
from eng_crew.config import Settings
from eng_crew.project_context import ProjectContext
from eng_crew.providers.claude_cli import ClaudeCLIProvider
from eng_crew.state import TeamState

Argv = list[list[str]]

# --- capturing real command lines ---------------------------------------


@pytest.fixture
def cmds(monkeypatch: pytest.MonkeyPatch) -> Argv:
    """Records the argv of every Claude CLI call made while it is installed."""
    seen: Argv = []

    def fake_stream(
        self: ClaudeCLIProvider, cmd: list[str], cwd: str, prompt: str = ""
    ) -> Iterator[dict[str, Any]]:
        seen.append(list(cmd))
        yield {
            "type": "result",
            "subtype": "success",
            "result": "ok",
            "session_id": "sess",
            "usage": {"input_tokens": 1, "output_tokens": 1},
            "total_cost_usd": 0.0,
        }

    monkeypatch.setattr(ClaudeCLIProvider, "_stream", fake_stream)
    return seen


@pytest.fixture(autouse=True)
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """eng-crew's own data directory, so a test writes no session file into the
    developer's real one."""
    target = tmp_path / "eng-crew-data"
    monkeypatch.setattr("eng_crew.config.DATA_DIR", target)
    return target


class _FailedVerification:
    """What the verification gate hands a repair pass: a failure to fix."""

    def failure_report(self) -> str:
        return "pytest: 1 failed"


TASK_WITH_CRITERIA = (
    "Add pagination to the runs table\n\n"
    "The table shows every run at once.\n\n"
    "Acceptance criteria:\n- 20 rows per page\n- filters survive a page change"
)


def builder_cmd(
    cmds: Argv, project_path: str | Path = ".", task: str = "add a thing"
) -> list[str]:
    # The slice of the state the builder actually reads. Spelling out all 40
    # keys would say nothing about what is under test.
    SingleAgentEngineer(Settings()).run(cast(TeamState, {
        "raw_task": task, "project_path": str(project_path), "run_id": 0,
        "base_branch": "ai-team/earlier",
    }))
    return cmds[-1]


def repair_cmd(cmds: Argv) -> list[str]:
    VerifierAgent(Settings())._repair(
        cast(TeamState, {"raw_task": TASK_WITH_CRITERIA, "project_path": ".",
                         "base_branch": "ai-team/earlier"}),
        _FailedVerification(), 0, 1,
    )
    return cmds[-1]


def reviewer_cmd(cmds: Argv) -> list[str]:
    ClaudeCLIProvider().call("claude-haiku-4-5-20251001", "judge this",
                             **review.SANDBOX_KWARGS)
    return cmds[-1]


def manager_cmd(cmds: Argv) -> list[str]:
    manager.chat("what should we build?", project_path=".")
    return cmds[-1]


def discuss_cmd(cmds: Argv) -> list[str]:
    discuss.discuss("how does the queue work?", project_path=".")
    return cmds[-1]


EVERY_ROLE: dict[str, Callable[[Argv], list[str]]] = {
    "builder": builder_cmd,
    "repair": repair_cmd,
    "reviewer": reviewer_cmd,
    "manager": manager_cmd,
    "discussion": discuss_cmd,
}


def flag_value(cmd: list[str], flag: str) -> str:
    assert flag in cmd, f"the call carries no {flag}: {cmd}"
    return cmd[cmd.index(flag) + 1]


def settings_of(cmd: list[str]) -> dict[str, Any]:
    """The eng-crew settings document the command line hands the CLI."""
    path = Path(flag_value(cmd, hooks.SETTINGS_FLAG))
    assert path.is_file(), f"--settings names a file that does not exist: {path}"
    document: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return document


def hook_entries(document: dict[str, Any], event: str) -> list[dict[str, Any]]:
    return list((document.get("hooks") or {}).get(event) or [])


# --- criterion 1: project settings only, nothing of the user's -----------


@pytest.mark.parametrize("role", sorted(EVERY_ROLE))
def test_every_cli_session_loads_project_settings_only(role: str, cmds: Argv) -> None:
    cmd = EVERY_ROLE[role](cmds)
    assert flag_value(cmd, hooks.SETTING_SOURCES_FLAG) == hooks.PROJECT_ONLY, (
        f"the {role} session inherits the user's own settings and hooks"
    )


def test_project_claude_md_and_skills_are_still_loaded(cmds: Argv) -> None:
    """The flag that drops user settings must not drop the project's own
    context: --bare would, and is deliberately not what is used."""
    cmd = builder_cmd(cmds)
    assert "--bare" not in cmd, (
        "--bare skips CLAUDE.md auto-discovery and every hook, including "
        "eng-crew's own"
    )
    sources = flag_value(cmd, hooks.SETTING_SOURCES_FLAG).split(",")
    assert "project" in sources, "project .claude/skills and settings were dropped"
    assert "user" not in sources and "local" not in sources


# --- criterion 2: eng-crew's own hooks, through its own settings file -----


@pytest.mark.parametrize("role", sorted(EVERY_ROLE))
def test_every_cli_session_carries_eng_crews_own_hooks(role: str, cmds: Argv) -> None:
    document = settings_of(EVERY_ROLE[role](cmds))
    guards = hook_entries(document, "PreToolUse")
    assert guards, f"the {role} session runs with no safety guard"
    command = guards[0]["hooks"][0]["command"]
    assert hooks.GUARD_COMMAND in command, command


def test_the_settings_file_lives_in_eng_crews_own_data_dir(cmds: Argv, data_dir: Path) -> None:
    path = Path(flag_value(builder_cmd(cmds), hooks.SETTINGS_FLAG))
    assert data_dir.resolve() in path.resolve().parents


def test_the_target_project_receives_no_new_files(cmds: Argv, tmp_path: Path) -> None:
    project = tmp_path / "someones-project"
    (project / "src").mkdir(parents=True)
    (project / "CLAUDE.md").write_text("# rules", encoding="utf-8")
    before = sorted(p.relative_to(project).as_posix() for p in project.rglob("*"))

    builder_cmd(cmds, project_path=project)

    after = sorted(p.relative_to(project).as_posix() for p in project.rglob("*"))
    assert after == before, f"eng-crew wrote into the target project: {set(after) - set(before)}"


# --- criterion 3: what the PreToolUse guard refuses ----------------------


@pytest.fixture
def session(tmp_path: Path) -> dict[str, Any]:
    """A session working in a run's worktree, with the user's checkout beside it."""
    work = tmp_path / "worktree"
    work.mkdir()
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    return {"work_dir": str(work), "main_project_path": str(checkout)}


def session_args(session: dict[str, Any]) -> list[str]:
    """``--session <file>``, exactly as the hook command carries it."""
    return ["--session", str(hooks.write_session(session))]


def decide(session: dict[str, Any], tool: str, **tool_input: Any) -> str | None:
    return hooks.guard_decision(
        {"hook_event_name": "PreToolUse", "tool_name": tool,
         "tool_input": tool_input, "cwd": session["work_dir"]},
        session,
    )


BLOCKED_COMMANDS = [
    "git push",
    "git push --force origin HEAD",
    "git push -u origin ai-team/thing",
    "cd ../checkout && git commit -am wip",
    "git -C ../checkout commit -am wip",
    "git --work-tree ../checkout checkout .",
    "git checkout main",
    "git switch master",
    "git branch -f main HEAD",
    "git reset --hard main",
    "git update-ref refs/heads/main HEAD",
    # A listing flag does not make a branch change safe.
    "git branch -D main",
    "git branch -m main old-main",
    "git branch --merged main -D main",
    "git branch --delete --merged main main",
    "git branch main",
    "echo SECRET=1 > .env",
    "echo SECRET=1 >> config/.env.local",
    "Set-Content -Path .env -Value 'SECRET=1'",
]

ALLOWED_COMMANDS = [
    "git status",
    "git diff --stat",
    "git log --oneline -5",
    "git add -A",
    "git commit -m 'work'",
    # The conflict resolver's own job: merging prerequisite branches, and HEAD,
    # inside its worktree.
    "git merge --no-ff ai-team/prerequisite",
    "git merge main",
    "git merge-base HEAD main",
    "git rebase ai-team/prerequisite",
    "git branch --show-current",
    # Listings that compare against main move nothing.
    "git branch --no-merged main",
    "git branch --merged main",
    "git branch -a --contains master",
    "git branch --list main",
    "git branch -l main*",
    "git status --short; git log --oneline -3; git branch --no-merged main",
    "pytest tests/",
    "npm run build",
    "cat .env.example",
    "cd src && pytest",
]


@pytest.mark.parametrize("command", BLOCKED_COMMANDS)
def test_the_guard_blocks_dangerous_commands(session: dict[str, Any], command: str) -> None:
    reason = decide(session, "Bash", command=command)
    assert reason, f"the guard allowed {command!r}"
    assert len(reason) > 20, f"the agent is told nothing useful: {reason!r}"


@pytest.mark.parametrize("command", ALLOWED_COMMANDS)
def test_the_guard_allows_ordinary_work(session: dict[str, Any], command: str) -> None:
    assert decide(session, "Bash", command=command) is None, (
        f"the guard blocked {command!r}, which a run has to be able to do"
    )


def test_the_guard_blocks_edits_outside_the_sessions_working_directory(
    session: dict[str,
    Any],
) -> None:
    outside = str(Path(session["main_project_path"]) / "eng_crew" / "cli.py")
    for tool in ("Edit", "Write"):
        reason = decide(session, tool, file_path=outside, content="x")
        assert reason, f"{tool} reached outside the worktree"
        assert "working directory" in reason.lower()

    inside = str(Path(session["work_dir"]) / "eng_crew" / "cli.py")
    assert decide(session, "Write", file_path=inside, content="x") is None
    assert decide(session, "Edit", file_path="eng_crew/cli.py") is None


def test_the_guard_blocks_writes_to_env_files(session: dict[str, Any]) -> None:
    for name in (".env", ".env.local", "config/.env.production"):
        path = str(Path(session["work_dir"]) / name)
        reason = decide(session, "Write", file_path=path, content="KEY=1")
        assert reason, f"a write to {name} was allowed"
        assert ".env" in reason
    # Reading one is not a write, and .env.example is not a .env.
    assert decide(session, "Read", file_path=".env") is None
    assert decide(session, "Write", file_path=".env.example", content="KEY=") is None


def test_a_blocked_call_returns_the_reason_to_the_agent(
    session: dict[str,
    Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
               "tool_input": {"command": "git push"},
               "cwd": session["work_dir"]}
    code = hooks.main(["guard", *session_args(session)],
                      stdin_payload=json.dumps(payload))
    assert code == 0
    out = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert out["hookEventName"] == "PreToolUse"
    assert out["permissionDecision"] == "deny"
    assert "push" in out["permissionDecisionReason"].lower()


def test_an_allowed_call_is_not_decided_at_all(
    session: dict[str,
    Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
               "tool_input": {"command": "pytest -q"},
               "cwd": session["work_dir"]}
    assert hooks.main(["guard", *session_args(session)],
                      stdin_payload=json.dumps(payload)) == 0
    assert capsys.readouterr().out.strip() == ""


# --- criterion 4: the ticket comes back after a compaction ---------------


def test_the_compact_hook_is_registered_with_the_compact_matcher(cmds: Argv) -> None:
    document = settings_of(builder_cmd(cmds, task=TASK_WITH_CRITERIA))
    entries = hook_entries(document, "SessionStart")
    assert entries, "nothing puts the ticket back after a compaction"
    assert [e.get("matcher") for e in entries] == ["compact"]
    assert hooks.COMPACT_COMMAND in entries[0]["hooks"][0]["command"]


def test_the_compact_hook_adds_the_ticket_back(session: dict[str, Any]) -> None:
    brief = hooks.ticket_brief(TASK_WITH_CRITERIA, base_branch="ai-team/earlier")
    text = hooks.compact_context({**session, "ticket": brief})
    assert "Add pagination to the runs table" in text
    assert "20 rows per page" in text
    assert "filters survive a page change" in text
    assert "ai-team/earlier" in text


def test_a_session_with_no_ticket_gets_no_compact_hook(cmds: Argv) -> None:
    document = settings_of(builder_cmd(cmds, task="tidy up the imports"))
    assert hook_entries(document, "SessionStart") == []
    assert hooks.ticket_brief("tidy up the imports", base_branch="HEAD") is None
    assert hooks.compact_context({"work_dir": "."}) == ""


def test_the_compact_hook_prints_what_the_cli_reads(
    session: dict[str,
    Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    brief = hooks.ticket_brief(TASK_WITH_CRITERIA, base_branch="ai-team/earlier")
    payload = {"hook_event_name": "SessionStart", "source": "compact"}
    assert hooks.main(["compact", *session_args({**session, "ticket": brief})],
                      stdin_payload=json.dumps(payload)) == 0
    out = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert out["hookEventName"] == "SessionStart"
    assert "20 rows per page" in out["additionalContext"]


# --- criterion 5: CLAUDE.md is not carried twice -------------------------


def _context(claude_md: str = "# project rules\nalways rebase") -> ProjectContext:
    return ProjectContext(
        project_path=Path("."), claude_md=claude_md,
        architecture_md="# layers", readme_md="", memory_md="",
    )


def test_claude_md_is_not_injected_when_the_cli_loads_it_itself(tmp_path: Path) -> None:
    (tmp_path / "CLAUDE.md").write_text("# project rules", encoding="utf-8")
    rendered = project_context.prompt_context(_context(), tmp_path)
    assert "always rebase" not in rendered, "CLAUDE.md is in the prompt twice"
    assert "# layers" in rendered, "the rest of the context went with it"


def test_claude_md_is_injected_when_it_is_absent_from_the_working_directory(tmp_path: Path) -> None:
    rendered = project_context.prompt_context(_context(), tmp_path)
    assert "always rebase" in rendered, (
        "the CLI cannot load a file that is not there, so eng-crew must inject it"
    )


def test_a_provider_that_reads_no_claude_md_still_gets_it(tmp_path: Path) -> None:
    (tmp_path / "CLAUDE.md").write_text("# project rules", encoding="utf-8")
    rendered = project_context.prompt_context(_context(), tmp_path, provider="openrouter")
    assert "always rebase" in rendered


# --- criterion 6: Windows, and how a broken hook behaves -----------------


def test_the_hook_commands_run_python_not_a_shell(cmds: Argv) -> None:
    document = settings_of(builder_cmd(cmds, task=TASK_WITH_CRITERIA))
    for event in ("PreToolUse", "SessionStart"):
        for entry in hook_entries(document, event):
            command = entry["hooks"][0]["command"]
            assert hooks.HOOK_SCRIPT.name in command, command
            for shellism in ("|", "&&", "$(", "`", "jq ", "/bin/sh", "bash "):
                assert shellism not in command, (
                    f"{event} hook is not runnable on Windows: {command}"
                )


def test_the_guard_fails_closed(
    session: dict[str,
    Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A guard that cannot decide must refuse, not wave the call through."""
    def boom(*a: Any, **kw: Any) -> None:
        raise RuntimeError("the guard itself is broken")

    monkeypatch.setattr(hooks, "guard_decision", boom)
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
               "tool_input": {"command": "git push"}, "cwd": session["work_dir"]}
    code = hooks.main(["guard"], stdin_payload=json.dumps(payload))
    captured = capsys.readouterr()
    assert code == hooks.BLOCK_EXIT_CODE, "a broken guard allowed the call"
    assert "the guard itself is broken" in captured.err


def test_the_compact_hook_fails_open_with_a_warning(
    session: dict[str,
    Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def boom(*a: Any, **kw: Any) -> None:
        raise RuntimeError("the compact hook itself is broken")

    monkeypatch.setattr(hooks, "compact_context", boom)
    payload = {"hook_event_name": "SessionStart", "source": "compact"}
    code = hooks.main(["compact", *session_args(session)],
                      stdin_payload=json.dumps(payload))
    captured = capsys.readouterr()
    assert code == 0, "a broken SessionStart hook stopped the session"
    assert captured.out.strip() == ""
    assert "the compact hook itself is broken" in captured.err


def test_unreadable_hook_input_is_not_a_crash(
    session: dict[str,
    Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert hooks.main(["compact"], stdin_payload="{not json") == 0
    assert hooks.main(["guard"], stdin_payload="{not json") == hooks.BLOCK_EXIT_CODE


# --- a build cannot reach the live eng-crew tracker ----------------------
#
# Run 100427 switched autopilot on in the live tracker from inside its build:
# the guard stopped file edits outside the worktree, but nothing stopped a
# command that opened the live tracking.db. So a build session runs with
# eng-crew's data directory pointed at a scratch directory of its own, and the
# guard refuses a command that names the live one.

REPO_ROOT = Path(__file__).resolve().parents[1]

_RESULT_LINE = json.dumps({
    "type": "result", "subtype": "success", "result": "ok", "session_id": "sess",
    "usage": {"input_tokens": 1, "output_tokens": 1}, "total_cost_usd": 0.0,
})


class _FakeProc:
    """A finished Claude CLI process: one result event, nothing on stderr."""

    def __init__(self) -> None:
        self.stdin = io.StringIO()
        self.stdout = io.StringIO(_RESULT_LINE + "\n")
        self.stderr = io.StringIO()
        self.returncode = 0

    def wait(self) -> int:
        return 0


Launch = list[tuple[list[str], dict[str, str]]]


@pytest.fixture
def launches(monkeypatch: pytest.MonkeyPatch) -> Launch:
    """The argv and the environment of every Claude CLI process started."""
    seen: Launch = []
    real_popen = subprocess.Popen

    def fake_popen(cmd: Any, **kwargs: Any) -> Any:
        if not isinstance(cmd, list) or cmd[:1] != ["claude"]:
            return real_popen(cmd, **kwargs)  # git, python: not the CLI
        env = kwargs.get("env")
        seen.append((list(cmd), dict(os.environ if env is None else env)))
        return _FakeProc()

    monkeypatch.setattr("eng_crew.providers.claude_cli.subprocess.Popen", fake_popen)
    return seen


def run_builder(project: Path) -> None:
    SingleAgentEngineer(Settings()).run(cast(TeamState, {
        "raw_task": TASK_WITH_CRITERIA, "project_path": str(project), "run_id": 0,
        "base_branch": "ai-team/earlier",
    }))


def run_repair(project: Path) -> None:
    VerifierAgent(Settings())._repair(
        cast(TeamState, {"raw_task": TASK_WITH_CRITERIA, "project_path": str(project),
                         "base_branch": "ai-team/earlier"}),
        _FailedVerification(), 0, 1,
    )


BUILD_SESSIONS: dict[str, Callable[[Path], None]] = {
    "builder": run_builder,
    "repair": run_repair,
}


def tracker_seen_by(env: dict[str, str], cwd: Path) -> Path:
    """The tracking.db eng-crew opens when a session's command runs it."""
    proc = subprocess.run(
        [sys.executable, "-c", "from eng_crew import config; print(config.DB_PATH)"],
        env={**env, "PYTHONPATH": str(REPO_ROOT)}, cwd=cwd,
        capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    return Path(proc.stdout.strip().splitlines()[-1]).resolve()


def inside(root: Path, path: Path) -> bool:
    return path.resolve() == root.resolve() or root.resolve() in path.resolve().parents


def session_of(cmd: list[str]) -> dict[str, Any]:
    """What the session's own guard knows about it: the file its hook reads."""
    command = hook_entries(settings_of(cmd), "PreToolUse")[0]["hooks"][0]["command"]
    match = re.search(r'--session "([^"]+)"', command)
    assert match, command
    session: dict[str, Any] = json.loads(Path(match.group(1)).read_text(encoding="utf-8"))
    return session


def guard_says(session: dict[str, Any], command: str) -> str | None:
    return hooks.guard_decision(
        {"hook_event_name": "PreToolUse", "tool_name": "Bash",
         "tool_input": {"command": command}, "cwd": session["work_dir"]},
        session,
    )


@pytest.mark.parametrize("role", sorted(BUILD_SESSIONS))
def test_a_build_session_points_eng_crews_data_dir_at_a_scratch_directory(
    role: str, launches: Launch, data_dir: Path, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The live process runs with its data directory named in its environment,
    # which every child inherits unless the session is given another.
    monkeypatch.setenv("ENG_CREW_DATA_DIR", str(data_dir))
    project = tmp_path / "someones-project"
    project.mkdir()
    other = tmp_path / "another-run"
    other.mkdir()

    BUILD_SESSIONS[role](project)
    BUILD_SESSIONS[role](other)
    (_, env), (_, other_env) = launches[-2], launches[-1]

    scratch = Path(env["ENG_CREW_DATA_DIR"])
    assert scratch.is_dir(), f"the {role} session's data directory does not exist"
    assert not inside(data_dir, scratch) and not inside(scratch, data_dir), (
        f"the {role} session's data directory is the live one: {scratch}"
    )
    assert Path(other_env["ENG_CREW_DATA_DIR"]).resolve() != scratch.resolve(), (
        "two runs share one scratch data directory"
    )

    db = tracker_seen_by(env, project)
    assert inside(scratch, db), f"a command in the {role} session opens {db}"
    assert not inside(data_dir, db), f"a command in the {role} session opens the live {db}"


def _msys(path: str) -> str:
    """C:\\x\\y spelled the way Git Bash spells it: /c/x/y."""
    p = path.replace("\\", "/")
    return f"/{p[0].lower()}{p[2:]}" if len(p) > 1 and p[1] == ":" else p


LIVE_TRACKER_COMMANDS = [
    'sqlite3 "{db}" "UPDATE projects SET autopilot_enabled=1 WHERE id=10"',
    "python -c \"import sqlite3; sqlite3.connect(r'{db}').execute('select 1')\"",
    "sqlite3 {db_fwd} .tables",
    "sqlite3 {db_msys} .tables",
    "sqlite3 {db_rel} .tables",
    "cp {db} backup.db",
    "ls {data}",
    "ENG_CREW_DATA_DIR={data} eng-crew autopilot . on",
    "$env:ENG_CREW_DATA_DIR='{data}'; eng-crew autopilot . on",
]


@pytest.mark.parametrize("template", LIVE_TRACKER_COMMANDS)
def test_the_guard_blocks_a_command_that_names_the_live_tracker(
    template: str, launches: Launch, data_dir: Path, tmp_path: Path,
) -> None:
    project = tmp_path / "worktree"
    project.mkdir()
    run_builder(project)
    cmd, _ = launches[-1]
    session = session_of(cmd)

    db = str(data_dir / "tracking.db")
    command = template.format(
        db=db, db_fwd=db.replace("\\", "/"), db_msys=_msys(db),
        db_rel=os.path.relpath(db, project), data=str(data_dir),
    )
    reason = guard_says(session, command)
    assert reason, f"the guard allowed {command!r}"
    assert "live" in reason.lower() and "data directory" in reason.lower(), (
        f"the agent is not told why: {reason!r}"
    )


def test_the_guard_leaves_the_sessions_own_scratch_tracker_alone(
    launches: Launch, tmp_path: Path,
) -> None:
    project = tmp_path / "worktree"
    project.mkdir()
    run_builder(project)
    cmd, env = launches[-1]
    session = session_of(cmd)
    scratch_db = str(Path(env["ENG_CREW_DATA_DIR"]) / "tracking.db")
    for command in (f'sqlite3 "{scratch_db}" .tables', "eng-crew autopilot . on",
                    "echo $ENG_CREW_DATA_DIR", "pytest -q"):
        assert guard_says(session, command) is None, f"the guard blocked {command!r}"


def test_a_build_of_eng_crew_itself_cannot_reach_the_live_tracker(
    launches: Launch, data_dir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The target is this repository: a source checkout of eng-crew, whose
    own config would otherwise read the live process's data directory."""
    monkeypatch.setenv("ENG_CREW_DATA_DIR", str(data_dir))
    run_builder(REPO_ROOT)
    cmd, env = launches[-1]

    db = tracker_seen_by(env, REPO_ROOT)
    assert not inside(data_dir, db), f"eng-crew's own tests in the build open the live {db}"
    assert inside(Path(env["ENG_CREW_DATA_DIR"]), db)

    reason = guard_says(session_of(cmd), f'sqlite3 "{data_dir / "tracking.db"}" .tables')
    assert reason and "live" in reason.lower()


def test_the_live_tracker_inside_the_working_directory_is_still_refused(
    launches: Launch, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """eng-crew building itself in its own checkout: the live data directory is
    `.eng-crew/` inside the session's working directory, so "inside the
    worktree" must not be what lets a call through."""
    checkout = tmp_path / "eng-crew"
    live = checkout / ".eng-crew"
    live.mkdir(parents=True)
    monkeypatch.setattr("eng_crew.config.DATA_DIR", live)
    run_builder(checkout)
    session = session_of(launches[-1][0])

    for command in ('sqlite3 .eng-crew/tracking.db "UPDATE projects SET autopilot_enabled=1"',
                    "python -c \"import sqlite3; sqlite3.connect('.eng-crew/tracking.db')\"",
                    "cd src && sqlite3 ../.eng-crew/tracking.db .tables"):
        reason = guard_says(session, command)
        assert reason and "data directory" in reason.lower(), f"allowed {command!r}"

    reason = hooks.guard_decision(
        {"tool_name": "Write", "cwd": str(checkout),
         "tool_input": {"file_path": str(live / "tracking.db"), "content": "x"}},
        session,
    )
    assert reason and "data directory" in reason.lower()
    assert guard_says(session, "pytest -q") is None
