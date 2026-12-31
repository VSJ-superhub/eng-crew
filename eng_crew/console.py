"""The Console: a live Claude Code session the user drives from the dashboard.

Every other agent eng-crew starts runs unattended, with
``--dangerously-skip-permissions`` and the guard hook as its fence. The Console
is the opposite: a person is at the browser, so the session *asks*. It is
launched with ``--permission-prompt-tool stdio``, which makes the CLI send a
``can_use_tool`` control request on its stdout before any tool its permission
rules do not already allow, and wait for the answer on its stdin. That request
becomes a card in the chat; the tool does not run until somebody answers it.

The promises, in the order they matter:

* **Silence is a denial.** A request nobody answers within
  ``ENG_CREW_CONSOLE_PERMISSION_TIMEOUT_SECONDS`` is denied.
* **A closed tab is never a yes.** Nothing here knows whether a browser is
  watching — the transcript is a list the dashboard reads, not a connection the
  session depends on — so a disconnect changes nothing, and a reload or a
  reconnect finds the same transcript and the same pending card.
* **Same policy as every other agent.** Explicit MCP configuration with
  ``--strict-mcp-config`` (eng-crew's own server never among them), project
  settings only, eng-crew's PreToolUse guard, and an explicit ``--effort``.
* **eng-crew's own tools only on request.** With
  ``ENG_CREW_CONSOLE_ENG_CREW_MCP=true`` — and for the Console alone — the
  session gets eng-crew's own MCP server. A call that starts, stops or spends
  offers no Always allow, and stopping the dashboard is refused outright: the
  Console runs inside it. A build it dispatches is an ordinary ticket, charged
  to that ticket's budget, never to this session's cap.
* **Bounded spend.** Each turn's cost is recorded; a session at its cap
  (``ENG_CREW_CONSOLE_SESSION_CAP_USD``) starts no new turn, and a turn is
  capped with ``--max-budget-usd`` at what the session has left.
* **No secrets on screen.** Values from eng-crew's and the project's ``.env``
  are redacted from the transcript and from the permission log. The tool itself
  still receives its real input.

Off unless ``ENG_CREW_CONSOLE_ENABLED=true``.

Each turn is one CLI process: the message goes in on a stream-json stdin, the
process stays open for permission answers and an interrupt, and stdin is closed
once the turn's ``result`` arrives. The next turn ``--resume``s the CLI session
the first one started, so the conversation continues while each turn's cost is
exactly its own ``result``.
"""
from __future__ import annotations

import difflib
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import hooks, mcp_policy, models

#: A JSON object, as the CLI and the dashboard exchange them.
Json = dict[str, Any]

# --- configuration -------------------------------------------------------------

ENABLED_ENV = "ENG_CREW_CONSOLE_ENABLED"
TIMEOUT_ENV = "ENG_CREW_CONSOLE_PERMISSION_TIMEOUT_SECONDS"
CAP_ENV = "ENG_CREW_CONSOLE_SESSION_CAP_USD"
MODEL_ENV = "ENG_CREW_CONSOLE_MODEL"
EFFORT_ENV = "ENG_CREW_CONSOLE_EFFORT"
MAX_TURNS_ENV = "ENG_CREW_CONSOLE_MAX_TURNS"
ENG_CREW_MCP_ENV = "ENG_CREW_CONSOLE_ENG_CREW_MCP"

DEFAULT_TIMEOUT_SECONDS = 300.0
DEFAULT_CAP_USD = 5.0
DEFAULT_MAX_TURNS = 50

#: What the page and every refused endpoint say while the Console is off.
ENABLE_HINT = (
    "The Console is off. To switch it on, set ENG_CREW_CONSOLE_ENABLED=true in "
    "eng-crew's .env and restart the dashboard."
)

#: How much of one tool result the chat keeps. The agent saw all of it.
MAX_RESULT_CHARS = 8000

#: How long an interrupted or finished process gets to exit before it is killed.
EXIT_GRACE_SECONDS = 10.0

_TRUE = {"1", "true", "yes", "on"}


def _setting(env: str, attr: str, default: Any) -> Any:
    """The environment, read live (so a change needs no restart), then the
    settings object (which reads .env), then the default."""
    value = os.environ.get(env)
    if value is not None and value.strip() != "":
        return value
    try:
        from .config import settings

        value = getattr(settings, attr, None)
    except Exception:                                          # pragma: no cover
        value = None
    return default if value is None or value == "" else value


def _flag(env: str, attr: str) -> bool:
    value = _setting(env, attr, False)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in _TRUE


def enabled() -> bool:
    return _flag(ENABLED_ENV, "console_enabled")


def eng_crew_mcp_enabled() -> bool:
    """Whether Console sessions get eng-crew's own MCP server. Off by default."""
    return _flag(ENG_CREW_MCP_ENV, "console_eng_crew_mcp")


def _float(env: str, attr: str, default: float) -> float:
    try:
        return float(_setting(env, attr, default))
    except (TypeError, ValueError):
        return default


def permission_timeout() -> float:
    return max(_float(TIMEOUT_ENV, "console_permission_timeout_seconds",
                      DEFAULT_TIMEOUT_SECONDS), 0.0)


def session_cap_usd() -> float:
    """The most one Console session may spend. 0 means no cap."""
    return max(_float(CAP_ENV, "console_session_cap_usd", DEFAULT_CAP_USD), 0.0)


def model() -> str:
    return str(_setting(MODEL_ENV, "console_model", models.SONNET))


def effort() -> str:
    level = str(_setting(EFFORT_ENV, "console_effort", models.DEFAULT_EFFORT)).strip().lower()
    return level if level in models.EFFORTS else models.DEFAULT_EFFORT


def max_turns() -> int:
    try:
        return max(int(_float(MAX_TURNS_ENV, "console_max_turns", DEFAULT_MAX_TURNS)), 1)
    except (TypeError, ValueError):                            # pragma: no cover
        return DEFAULT_MAX_TURNS


def settings_summary() -> Json:
    return {
        "enabled": enabled(),
        "model": model(),
        "effort": effort(),
        "session_cap_usd": session_cap_usd(),
        "permission_timeout_seconds": permission_timeout(),
        "eng_crew_mcp": eng_crew_mcp_enabled(),
    }


class ConsoleDisabled(RuntimeError):
    """The Console is off; nothing may start."""

    def __init__(self) -> None:
        super().__init__(ENABLE_HINT)


class ConsoleBusy(RuntimeError):
    """A turn is already running in this session."""


class SpendCapReached(RuntimeError):
    """The session has spent its cap; no new turn starts."""


# --- secrets ---------------------------------------------------------------------

#: A variable whose name says its value is a credential.
_SECRET_NAME = re.compile(
    r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|WEBHOOK|CREDENTIAL|PRIVATE|DSN|COOKIE|SIGNATURE)",
    re.IGNORECASE,
)
#: A value that looks like a token whatever its name: long, no spaces.
_TOKEN_LIKE = re.compile(r"[A-Za-z0-9_\-\.+/=:]{20,}")
REDACTED = "[redacted]"
_ENV_FILE_NAMES = (".env", ".env.local", ".env.development", ".env.production")
#: Shorter than this, a "secret" is more likely a word that appears everywhere.
_MIN_SECRET_CHARS = 8


def _is_secret(name: str, value: str) -> bool:
    if len(value) < _MIN_SECRET_CHARS or os.path.exists(value):
        return False
    if _SECRET_NAME.search(name):
        return True
    # A long opaque value is a credential whatever it is called — but a URL or
    # a path under a plain name is configuration, and masking it would blank
    # out every mention of localhost in the chat.
    return bool(_TOKEN_LIKE.fullmatch(value)) and not re.match(r"[a-z]+://", value) \
        and "/" not in value and "\\" not in value


def _env_values(path: Path) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    found = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        name = name.replace("export ", "").strip()
        value = value.strip().strip("'\"")
        if _is_secret(name, value):
            found.append(value)
    return found


def secret_values(project_path: str | None = None) -> list[str]:
    """Every credential in eng-crew's .env files and the project's, and any
    credential-named variable in this process's environment (which is where a
    .env usually ends up).

    Longest first, so a value containing a shorter one is redacted whole.
    """
    paths: list[Path] = []
    try:
        from .config import env_files

        paths += list(env_files())
    except Exception:                                          # pragma: no cover
        pass
    if project_path:
        paths += [Path(project_path) / name for name in _ENV_FILE_NAMES]
    values = {v for p in paths for v in _env_values(p)}
    values |= {v for k, v in os.environ.items()
               if _SECRET_NAME.search(k) and _is_secret(k, v)}
    return sorted(values, key=len, reverse=True)


def redact(value: Any, secrets_: list[str]) -> Any:
    """``value`` with every known secret masked, however deep it sits."""
    if isinstance(value, str):
        for secret in secrets_:
            if secret in value:
                value = value.replace(secret, REDACTED)
        return value
    if isinstance(value, dict):
        return {k: redact(v, secrets_) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v, secrets_) for v in value]
    return value


# --- what a tool call is about to do -------------------------------------------------

_SHELL_TOOLS = {"bash", "powershell", "shell"}


def _diff(old: str, new: str, path: str) -> str:
    lines = difflib.unified_diff(
        old.splitlines(keepends=True), new.splitlines(keepends=True),
        fromfile=f"a/{path}", tofile=f"b/{path}", n=3,
    )
    return "".join(line if line.endswith("\n") else line + "\n" for line in lines)


def preview(tool: str, tool_input: Json, cwd: str) -> Json:
    """The parts of a tool call a person decides on: the command, the file and
    the diff the edit would make, the URL. Computed from the real input."""
    name = tool.lower()
    out: dict[str, Any] = {}
    if not isinstance(tool_input, dict):
        return out
    short = own_tool(tool)
    if short is not None:
        action, note = _OWN_TOOLS.get(short, (f"Use eng-crew's {short} tool", ""))
        out["action"] = action
        if note:
            out["note"] = note
        out["fields"] = [
            {"label": _OWN_FIELD_LABELS.get(k, k.replace("_", " ").capitalize()),
             "value": (json.dumps(tool_input[k], indent=2, default=str)
                       if isinstance(tool_input[k], (list, dict)) else str(tool_input[k]))}
            for k in [*_OWN_FIELD_ORDER, *sorted(set(tool_input) - set(_OWN_FIELD_ORDER))]
            if tool_input.get(k) not in (None, "")
        ]
        shown = _github_write(short, tool_input)
        if shown:
            out["fields"].append({"label": "Goes to GitHub", "value": shown})
        return out
    if name in _SHELL_TOOLS or (tool_input.get("command") and not tool_input.get("file_path")):
        out["command"] = str(tool_input.get("command") or "")
        if tool_input.get("description"):
            out["description"] = str(tool_input["description"])
        return out
    path = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
    if path:
        out["path"] = path
    if tool == "Edit":
        out["diff"] = _diff(str(tool_input.get("old_string") or ""),
                            str(tool_input.get("new_string") or ""), path)
    elif tool == "MultiEdit":
        out["diff"] = "".join(
            _diff(str(e.get("old_string") or ""), str(e.get("new_string") or ""), path)
            for e in tool_input.get("edits") or [] if isinstance(e, dict)
        )
    elif tool == "Write":
        current = ""
        target = Path(path) if os.path.isabs(path) else Path(cwd) / path
        try:
            if target.is_file():
                current = target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
        out["diff"] = _diff(current, str(tool_input.get("content") or ""), path)
        out["new_file"] = not current
    for key in ("url", "query", "pattern"):
        if tool_input.get(key):
            out[key] = str(tool_input[key])
    return out


def _github_write(short: str, tool_input: Json) -> str:
    """The stored list or change a GitHub write would send, for its card."""
    if short not in ("publish_issues", "apply_issue_update"):
        return ""
    try:
        from . import github_publish

        if short == "publish_issues":
            return github_publish.render_draft(int(tool_input["draft_id"]))
        return github_publish.render_change(int(tool_input["change_id"]))
    except Exception as exc:
        return f"It could not be shown: {exc}"


def summary(tool: str, tool_input: Json, limit: int = 300) -> str:
    """One line naming what the call would act on, for the permission log."""
    if not isinstance(tool_input, dict):
        return tool
    if own_tool(tool) is not None:
        values = [str(tool_input[k]) for k in _OWN_FIELD_ORDER
                  if tool_input.get(k) not in (None, "")]
        text = " · ".join(" ".join(v.split()) for v in values)
        return (f"{tool}: {text}" if text else tool)[:limit]
    target = (
        tool_input.get("command")
        or tool_input.get("file_path")
        or tool_input.get("notebook_path")
        or tool_input.get("url")
        or tool_input.get("query")
        or tool_input.get("pattern")
        or json.dumps(tool_input, default=str)
    )
    text = " ".join(str(target).split())
    return f"{tool}: {text}"[:limit]


# --- eng-crew's own tools ---------------------------------------------------------------
#
# With ENG_CREW_CONSOLE_ENG_CREW_MCP=true the session has eng-crew's own MCP
# server. Its tools are called mcp__project-starter__<name>. A call that starts,
# stops or spends asks every time — Allow once or Deny, never Always allow — and
# so does any tool the server adds later until it is named read-only here.

#: eng-crew tools that only read: these may be always-allowed for a session.
OWN_READ_ONLY_TOOLS = frozenset({
    "list_projects", "services_status", "list_tickets", "show_ticket", "show_roadmap",
    "show_issue_draft",
    "list_pull_requests",
})

#: What each eng-crew tool does, for the permission card: (action, note).
_OWN_TOOLS: dict[str, tuple[str, str]] = {
    "new_project": (
        "Set up a new project",
        "This prepares the project folder and its git repository, registers the "
        "project and starts the planner, which files backlog tickets. It starts no "
        "build. The planner's model call is not counted in this Console session's "
        "spend cap.",
    ),
    "run_task": (
        "File a ticket and build it",
        "This files an ordinary eng-crew ticket and starts its build. The build has "
        "its own budget, independent review, WIP limit and retro. Its cost goes to "
        "that ticket's budget, not to this Console session's spend cap.",
    ),
    "resume_run": (
        "Resume an interrupted run",
        "The run continues on its ticket's budget, not this Console session's spend cap.",
    ),
    "start_services": (
        "Start eng-crew services",
        "Starts the dashboard and, when a Discord token is set, the Discord bot.",
    ),
    "stop_services": (
        "Stop eng-crew services",
        "The Console runs inside the dashboard, so it may stop only the Discord bot.",
    ),
    "set_autopilot": (
        "Turn a project's autopilot on or off",
        "On, the project's queue builds its next ready ticket whenever a slot frees, "
        "charged to that ticket's budget and the project's daily autopilot cap.",
    ),
    "draft_issues": (
        "Draft GitHub issues",
        "One paid model call drafts the list, which is not counted in this Console "
        "session's spend cap. Nothing is written to GitHub.",
    ),
    "show_issue_draft": ("Show an issue draft", "Read-only."),
    "edit_issue_draft": ("Change an issue draft", "Nothing is written to GitHub."),
    "publish_issues": (
        "Create GitHub issues",
        "This writes to GitHub, where the whole group sees it. Read the list first.",
    ),
    "preview_issue_update": (
        "Prepare a change to a GitHub issue", "Nothing is written to GitHub."),
    "apply_issue_update": (
        "Change a GitHub issue",
        "This writes to GitHub, where the whole group sees it. Read the change first.",
    ),
    "check_pull_request": (
        "Check a pull request",
        "This runs the tests of somebody else's pull request on this computer and "
        "asks the reviewer about it. It is not full isolation. The review has its own "
        "cost limit and does not count in this Console session's spend cap.",
    ),
    "merge_pull_request": (
        "Approve and merge a pull request",
        "This approves the pull request on GitHub and merges it into the default "
        "branch. You cannot undo it here. Allow it only if you decided to merge.",
    ),
    "request_pull_request_changes": (
        "Ask for changes on a pull request",
        "This posts your reasons on GitHub as a review that asks for changes.",
    ),
    "list_pull_requests": ("List the pull requests that wait for you", "Read-only."),
    "list_projects": ("List the registered projects", "Read-only."),
    "services_status": ("Check which eng-crew services are running", "Read-only."),
    "list_tickets": ("List a project's tickets", "Read-only. The same view as Discord's /backlog."),
    "show_ticket": ("Show one ticket in full", "Read-only. The same view as Discord's /ticket."),
    "show_roadmap": ("Show a project's roadmap", "Read-only. The same view as Discord's /roadmap."),
}
_OWN_FIELD_ORDER = ("name", "goal", "users", "tech_stack", "constraints", "task",
                    "service", "run_id", "draft_id", "approval", "change_id", "number",
                    "override_reason", "reasons",
                    "title", "body", "assignee", "blocked_by", "close_reason", "comment",
                    "tasks", "project_path", "state", "acceptance_criteria",
                    "base_branch")
_OWN_FIELD_LABELS = {
    "override_reason": "Override reason", "reasons": "Reasons",
    "name": "Name", "goal": "Goal", "users": "Users", "tech_stack": "Tech stack",
    "constraints": "Constraints",
    "task": "Task", "service": "Service", "run_id": "Run", "ticket_id": "Ticket",
    "project_path": "Project", "state": "Autopilot",
    "acceptance_criteria": "Acceptance criteria", "base_branch": "Base branch",
    "draft_id": "Draft", "approval": "Approval code", "change_id": "Change",
    "number": "Number", "title": "Title", "body": "Text", "blocked_by": "Blocked by",
    "close_reason": "Close as", "tasks": "Tasks",
}

#: The reason the agent reads when it asks the Console to stop the dashboard.
STOP_DASHBOARD_REFUSAL = (
    "Refused by eng-crew: the Console runs inside the dashboard, so stopping the "
    "dashboard (or 'all' services) would end this session. Stop only the Discord bot "
    "with service='discord', or ask the user to stop the dashboard from a terminal."
)


def own_tool(tool: str) -> str | None:
    """The eng-crew tool's own name (``run_task``) when ``tool`` is one of eng-crew's
    MCP tools under any spelling of the server, else ``None``."""
    if not str(tool).startswith("mcp__"):
        return None
    server, sep, name = str(tool)[len("mcp__"):].partition("__")
    if not sep or not name or not mcp_policy.is_own_server(server):
        return None
    return name


def policy_refusal(tool: str, tool_input: Json) -> str | None:
    """A reason eng-crew refuses this call outright, before any card is shown."""
    if own_tool(tool) != "stop_services":
        return None
    service = tool_input.get("service") if isinstance(tool_input, dict) else None
    if str(service or "all").strip().lower() in ("dashboard", "all"):
        return STOP_DASHBOARD_REFUSAL
    return None


# --- what "Always allow for this session" covers --------------------------------------
#
# A shell command is a chain: `pytest -q; curl -d @.env …` runs curl as surely as
# pytest. So a session rule never names a whole command. The command is split into
# its parts — on ; && || | & and newlines, and into every $(…), `…` and (…) it
# contains — and each part gets a rule of its own, the way the Claude Code
# terminal's "don't ask again" rules work. A command is allowed by the session only
# when every part is; a part the splitter cannot read with confidence, or one that
# can run arbitrary code, has no rule and so always asks.

#: Programs that run whatever code they are handed. Allowing one is allowing anything.
_INTERPRETERS = frozenset({
    "python", "python3", "py", "pythonw", "pypy", "pypy3", "node", "deno", "bun",
    "bash", "sh", "zsh", "dash", "ksh", "fish", "cmd", "powershell", "pwsh",
    "perl", "ruby", "php", "lua", "osascript", "wsl",
})
#: Commands that run another command named in their arguments.
_WRAPPERS = frozenset({
    "env", "sudo", "doas", "su", "runas", "xargs", "eval", "exec", "command", "builtin",
    "nohup", "nice", "timeout", "time", "watch", "source", ".", "npx", "pnpx", "bunx",
    "uvx", "iex", "invoke-expression", "invoke-command", "start-process",
})
#: Tools whose first argument is a subcommand: a rule names `git status`, not `git`.
_SUBCOMMAND_TOOLS = frozenset({
    "git", "npm", "pnpm", "yarn", "cargo", "docker", "gh", "kubectl", "pip", "pip3",
    "uv", "poetry", "go", "dotnet", "make", "terraform", "helm", "conda", "brew",
    "eng-crew",
})
#: Subcommands with a second level — a named script (`npm run test`) or an action
#: (`gh pr view`, `docker compose up`): the rule names both levels. ``None`` means
#: every subcommand of the tool has one.
_TWO_LEVEL: dict[str, frozenset[str] | None] = {
    "npm": frozenset({"run", "run-script"}), "pnpm": frozenset({"run"}),
    "yarn": frozenset({"run"}), "gh": None,
    "docker": frozenset({"compose", "container", "image", "volume", "network",
                         "system", "buildx", "context"}),
    "git": frozenset({"stash", "remote", "worktree", "submodule", "bisect"}),
}
#: Subcommands that run arbitrary packages or code, like a wrapper does, or that
#: change configuration a later, allowed call reads (`git config core.pager …`).
_NEVER_SUBCOMMANDS = {
    "npm": {"exec", "x", "config"}, "pnpm": {"exec", "dlx", "config"},
    "yarn": {"exec", "dlx", "config"}, "uv": {"run", "tool"}, "poetry": {"run"},
    "conda": {"run"}, "go": {"run"}, "git": {"config", "filter-branch"},
    "eng-crew": {"issues"},             # it writes to GitHub
}
#: Second-level actions that run a command they are handed.
_NEVER_ACTIONS = {("git", "submodule"): {"foreach"}, ("git", "bisect"): {"run"}}
#: Arguments with which a program runs another command (`find . -exec …`).
_EXEC_ARGS = {"find": {"-exec", "-execdir", "-ok", "-okdir"}}
#: eng-crew's own commands that a person decides on, one call at a time.
_OWN_PROGRAMS = frozenset({"eng-crew", "eng_crew"})
_OWN_PERSON_COMMANDS = frozenset({"pr-check", "pr-merge", "pr-changes", "lesson"})
#: Shell grammar that is not a plain command; a part starting with one is not read.
_KEYWORDS = frozenset({
    "if", "then", "else", "elif", "fi", "for", "while", "until", "do", "done", "case",
    "esac", "function", "select", "!", "[[", "]]", "foreach",
})
_EXE_SUFFIXES = (".exe", ".cmd", ".bat", ".com")
#: Output redirections that write no file.
_HARMLESS_REDIRECT = re.compile(r">>?\s*(?:&\d|/dev/null|\$null|nul)(?=[\s;&|)]|$)", re.I)
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SUBCOMMAND = re.compile(r"^[A-Za-z0-9][\w.:-]*$")


class _Unparseable(Exception):
    """The splitter is not confident it read the command the way a shell would."""


def _scan(cmd: str, i: int, close: str, parts: list[str]) -> tuple[str, int]:
    """Read from ``cmd[i]`` up to ``close`` (``""`` for the end of the command).

    Every finished simple command goes into ``parts``; substitutions and
    subshells are read recursively, so their commands go there too. Returns
    the unfinished command text and the index after ``close``.
    """
    buf: list[str] = []
    quote = ""
    braces = 0
    n = len(cmd)

    def flush() -> None:
        text = "".join(buf).strip()
        if text:
            parts.append(text)
        buf.clear()

    while i < n:
        ch = cmd[i]
        nxt = cmd[i + 1] if i + 1 < n else ""
        if quote == "'":
            buf.append(ch)
            if ch == "'":
                quote = ""
            i += 1
            continue
        if ch == "\\":
            if not nxt:
                raise _Unparseable("a trailing backslash")
            buf.append(ch + nxt)
            i += 2
            continue
        if ch == "$" and nxt == "(":
            if cmd.startswith("$((", i):
                raise _Unparseable("arithmetic expansion")
            _, i = _scan(cmd, i + 2, ")", parts)
            buf.append("$()")
            continue
        if ch == "`":
            if close == "`":
                flush()
                return "", i + 1
            _, i = _scan(cmd, i + 1, "`", parts)
            buf.append("``")
            continue
        if quote == '"':
            buf.append(ch)
            if ch == '"':
                quote = ""
            i += 1
            continue
        # Unquoted from here on.
        if ch in "'\"":
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if close and ch == close:
            flush()
            return "", i + 1
        if ch == ")":
            raise _Unparseable("an unmatched )")
        if ch == "(":
            before = "".join(buf).strip()
            _, i = _scan(cmd, i + 1, ")", parts)
            if before:
                buf.append("()")
            continue
        if ch == "$" and nxt == "{":
            braces += 1
            buf.append("${")
            i += 2
            continue
        if ch == "}" and braces:
            braces -= 1
            buf.append(ch)
            i += 1
            continue
        if ch in "{}":
            raise _Unparseable("a brace group or script block")
        if ch == "#" and (not buf or buf[-1][-1:].isspace()):
            while i < n and cmd[i] not in "\r\n":
                i += 1
            continue
        if ch == "<":
            raise _Unparseable("an input redirection, here-document or process substitution")
        if ch == ">" or (ch == "&" and nxt == ">"):
            at = i + 1 if ch == "&" else i
            match = _HARMLESS_REDIRECT.match(cmd, at)
            if not match:
                raise _Unparseable("an output redirection to a file")
            buf.append(cmd[i:match.end()])
            i = match.end()
            continue
        if ch in ";\r\n|&":
            flush()
            i += 2 if (ch + nxt) in ("&&", "||", "|&", ";;", "\r\n") else 1
            continue
        buf.append(ch)
        i += 1
    if quote or close or braces:
        raise _Unparseable("an unterminated quote, substitution or subshell")
    flush()
    return "", i


def split_command(command: str) -> list[str] | None:
    """The simple commands a shell command line runs, or ``None`` when it cannot
    be split with confidence (an unterminated quote, a here-document, a redirection
    into a file, a brace group…). Substitutions and subshells are parts of their
    own; the command that contained one keeps a ``$()``/````` placeholder."""
    parts: list[str] = []
    try:
        _scan(str(command or ""), 0, "", parts)
    except _Unparseable:
        return None
    return parts or None


def _program_name(word: str) -> str:
    name = re.split(r"[\\/]", word)[-1].lower()
    for suffix in _EXE_SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _part_rule(part: str) -> str | None:
    """The rule one simple command needs — ``pytest``, ``git status`` — or ``None``
    when no session rule may ever cover it."""
    try:
        words = shlex.split(part)
    except ValueError:
        return None
    raw_first = part.split()[0].strip("'\"") if part.split() else ""
    if not words or not raw_first:
        return None
    program = words[0]
    if (_ASSIGNMENT.match(program) or program in _KEYWORDS
            or any(c in program for c in "$`*?[]()")):
        return None
    names = {_program_name(program), _program_name(raw_first)}
    for name in names:
        if (name in _INTERPRETERS or name in _WRAPPERS
                or re.fullmatch(r"(?:python|pythonw|pypy|py)[\d.]*", name)):
            return None
    name = _program_name(program)
    # Checking, merging and reviewing a pull request, and a lesson, ask every time.
    if name in _OWN_PROGRAMS and _OWN_PERSON_COMMANDS & set(words[1:]):
        return None
    if _EXEC_ARGS.get(name, set()) & {w.lower() for w in words[1:]}:
        return None
    if name not in _SUBCOMMAND_TOOLS:
        return program
    # A subcommand tool: the rule is the tool and its subcommand, and an option
    # before the subcommand (`git -c core.pager=… status`) is not read past.
    if len(words) < 2 or not _SUBCOMMAND.match(words[1]):
        return None
    sub = words[1]
    if sub.lower() in _NEVER_SUBCOMMANDS.get(name, ()):
        return None
    if name in _TWO_LEVEL:
        levels = _TWO_LEVEL[name]
        if levels is None or sub.lower() in levels:
            if len(words) < 3 or not _SUBCOMMAND.match(words[2]):
                return None
            action = words[2]
            if action.lower() in _NEVER_ACTIONS.get((name, sub.lower()), ()):
                return None
            return f"{program} {sub} {action}"
    return f"{program} {sub}"


def _shell_rules(tool: str, command: str) -> frozenset[str] | None:
    """One rule per part of ``command``, or ``None`` when any part has none."""
    parts = split_command(command)
    if not parts:
        return None
    rules: list[str] = []
    for part in parts:
        rule = _part_rule(part)
        if rule is None:
            return None
        if rule not in rules:
            rules.append(rule)
    return frozenset(f"{tool}({r})" for r in rules)


# --- a file tool's "Always allow" covers the project folder only -----------------------
#
# Edit, Write, Read and the other file tools act on one path. Their session rule
# names the tool *and* the session's project folder, and covers a later call only
# when its path — relative to the folder, or absolute — resolves inside that
# folder once `..` and symlinks are followed. A path outside the folder, or a
# call with no path, is offered no Always allow and is never covered.

#: File tools and the input key that holds the one path each acts on.
FILE_TOOLS: dict[str, str] = {
    "Read": "file_path",
    "Edit": "file_path",
    "MultiEdit": "file_path",
    "Write": "file_path",
    "NotebookEdit": "notebook_path",
    "NotebookRead": "notebook_path",
}

#: The card's note when a file tool's path is outside the folder or missing.
FILE_OUTSIDE_NOTE = ("“Always allow” is offered only for a file inside this session’s "
                     "project folder, so this call asks each time.")


def _real(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def path_in_folder(path: str, root: str) -> bool:
    """Whether ``path`` (relative to ``root``, or absolute) resolves inside ``root``
    once ``~``, ``..`` and symlinks are followed."""
    if not path or not root:
        return False
    path = os.path.expanduser(path)
    target = path if os.path.isabs(path) else os.path.join(root, path)
    try:
        real_root, real_target = _real(root), _real(target)
        return os.path.commonpath([real_root, real_target]) == real_root
    except (OSError, ValueError):       # another drive, or a path that cannot resolve
        return False


def _folder_rule(tool: str, root: str) -> str:
    return f"{tool}(folder:{_real(root)})"


def file_path_of(tool: str, tool_input: Json) -> str:
    """The path a file tool would act on, or ``""``."""
    if not isinstance(tool_input, dict):
        return ""
    return str(tool_input.get(FILE_TOOLS[tool]) or "").strip()


def always_rules(tool: str, tool_input: Json,
                 root: str | None = None) -> tuple[frozenset[str], str | None]:
    """What "Always allow for this session" would add: (rule keys, card label).

    A shell command gets one rule per part — the program, or the program and its
    subcommand for a tool like git — and the label names each one. A command
    with any part no rule may cover (an interpreter, a wrapper, a part the
    splitter cannot read) gets no rules and no label: the card offers only
    Allow once and Deny. A file tool's rule is the tool in the project folder
    ``root``, offered only when the call's path is inside it. Any other tool's
    rule is the tool itself.
    """
    short = own_tool(tool)
    if short is not None and short not in OWN_READ_ONLY_TOOLS:
        return frozenset(), None
    if tool in FILE_TOOLS:
        if not root or not path_in_folder(file_path_of(tool, tool_input), root):
            return frozenset(), None
        return (frozenset({_folder_rule(tool, root)}),
                f"Always allow {tool} in the project folder {root} this session")
    if tool.lower() not in _SHELL_TOOLS:
        return frozenset({tool}), f"Always allow {tool} this session"
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    rules = _shell_rules(tool, str(command or ""))
    if not rules:
        return frozenset(), None
    prefix = len(tool) + 1
    names = sorted(f"`{r[prefix:-1]}`" for r in rules)
    joined = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " or " + names[-1]
    return rules, f"Always allow commands that start with {joined} this session"


def session_allows(tool: str, tool_input: Json, allowed: set[str],
                   root: str | None = None) -> bool:
    """Whether the session's "always allow" rules cover this call — every part
    of a shell command, not only its first word; a file tool only for a path
    inside the project folder ``root``. An eng-crew tool that starts, stops or
    spends is never covered."""
    short = own_tool(tool)
    if short is not None and short not in OWN_READ_ONLY_TOOLS:
        return False
    if tool in FILE_TOOLS:
        return (bool(root) and _folder_rule(tool, str(root)) in allowed
                and path_in_folder(file_path_of(tool, tool_input), str(root)))
    if tool.lower() not in _SHELL_TOOLS:
        return tool in allowed
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    rules = _shell_rules(tool, str(command or ""))
    return rules is not None and rules <= allowed


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- the CLI process ------------------------------------------------------------------


def _default_spawn(cmd: list[str], cwd: str, env: dict[str, str]) -> Any:
    return subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        cwd=cwd,
        env=env,
    )


def build_command(project_path: str, *, resume: str = "",
                  budget_usd: float | None = None) -> list[str]:
    """The CLI invocation for one Console turn, under eng-crew's agent policy."""
    from .providers.claude_cli import _extra_mcp_servers

    cmd = [
        shutil.which("claude") or "claude", "-p",
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--verbose",
        # Ask before a tool the session's rules do not allow, over this same
        # stdin/stdout, instead of skipping permissions like a build does.
        "--permission-prompt-tool", "stdio",
        "--model", model(),
        "--effort", effort(),
        "--max-turns", str(max_turns()),
    ]
    # eng-crew's own server only on the Console's explicit opt-in; every other
    # agent's command line is built without ``own`` and never gets it.
    own = mcp_policy.own_server("console") if eng_crew_mcp_enabled() else None
    # A shared project's session gets no configured server (see eng_crew.hooks).
    apart: dict[str, Any] = {"spec": ""} if hooks.isolation(project_path) else {}
    cmd += mcp_policy.cli_args(extra=_extra_mcp_servers(project_path), own=own, **apart)
    cmd += hooks.cli_args(project_path, person_asks=True)
    if resume:
        cmd += ["--resume", resume]
    if budget_usd is not None:
        cmd += ["--max-budget-usd", f"{max(float(budget_usd), 0.01):.2f}"]
    return cmd


# --- the session's environment ------------------------------------------------------

#: Names a person may let through to Console sessions, comma-separated.
ENV_ALLOWLIST_ENV = "ENG_CREW_CONSOLE_ENV_ALLOWLIST"

#: What the CLI needs to start, find its own login and run a shell. A .env that
#: happens to mention one of these does not take it away; a credential name would.
_ESSENTIAL_ENV = frozenset({
    "PATH", "PATHEXT", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "USER",
    "USERNAME", "USERDOMAIN", "LOGNAME", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
    "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "COMMONPROGRAMFILES",
    "TEMP", "TMP", "TMPDIR", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC",
    "SHELL", "TERM", "LANG", "LANGUAGE", "TZ", "OS", "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
})
_ESSENTIAL_PREFIXES = ("LC_", "XDG_")


def env_allowlist() -> set[str]:
    """Variables a person explicitly lets through to Console sessions."""
    raw = str(_setting(ENV_ALLOWLIST_ENV, "console_env_allowlist", "") or "")
    return {name.strip().upper() for name in re.split(r"[,\s]+", raw) if name.strip()}


def _env_names(path: Path) -> set[str]:
    """Every variable ``path`` defines, credential or not."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()
    names = set()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name = line.partition("=")[0].strip()
        if name.startswith("export "):
            name = name[len("export "):].strip()
        if name:
            names.add(name.upper())
    return names


def _eng_crew_env_files() -> list[Path]:
    """eng-crew's own .env files: the checkout's, ~/.eng-crew's and the cwd's."""
    from . import config

    paths = [config._ENG_CREW_ROOT / ".env", config.user_dir() / ".env", Path.cwd() / ".env"]
    try:
        paths += list(config.env_files())
    except Exception:                                          # pragma: no cover
        pass
    return list(dict.fromkeys(paths))


def _essential(name: str) -> bool:
    return name in _ESSENTIAL_ENV or name.startswith(_ESSENTIAL_PREFIXES)


def session_env(environ: dict[str, str] | None = None, *,
                allowed: set[str] | None = None) -> dict[str, str]:
    """The environment a Console session's Claude process starts with.

    The dashboard's own environment, minus everything eng-crew's .env files
    define (the dashboard password, Discord tokens, webhooks, API keys...) and
    every variable whose name says it is a credential, wherever it came from.
    What the CLI needs to start and use its own login stays, and a name on
    ``ENG_CREW_CONSOLE_ENV_ALLOWLIST`` passes through whatever it is. A build's
    agents are not filtered like this: they are not driven from a browser.
    """
    source = dict(os.environ if environ is None else environ)
    from_env_files = {n for p in _eng_crew_env_files() for n in _env_names(p)}
    allowed = env_allowlist() if allowed is None else allowed
    env = {}
    for name, value in source.items():
        key = name.upper()
        if key in allowed:
            env[name] = value
        elif _SECRET_NAME.search(name):
            continue
        elif key in from_env_files and not _essential(key):
            continue
        else:
            env[name] = value
    return env


def _cli_env() -> dict[str, str]:
    """The Console's environment. The auth variables a builder strips
    (ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN) are credential-named, so they go
    too — unless a person allowlists one on purpose."""
    return session_env()


# --- one permission request -------------------------------------------------------------


class PermissionRequest:
    def __init__(self, request_id: str, tool: str, tool_input: Json, tool_use_id: str):
        self.id = request_id
        self.tool = tool
        self.input = tool_input              # the real input; never displayed
        self.tool_use_id = tool_use_id
        self.created = time.monotonic()
        self.decision: str | None = None
        self.answered = threading.Event()


# --- one session ---------------------------------------------------------------------------


class ConsoleSession:
    """One conversation in one project, across any number of turns."""

    def __init__(self, manager: ConsoleManager, session_id: str, project_path: str,
                 project_name: str = "", created_at: str = "") -> None:
        self.manager = manager
        self.id = session_id
        self.project_path = project_path
        self.project_name = project_name or Path(project_path).name
        self.created_at = created_at or _now()
        self.cli_session_id = ""
        self.total_cost_usd = 0.0
        self.turns = 0
        self.state = "idle"
        self._events: list[Json] = []
        self._cond = threading.Condition()
        self._write_lock = threading.Lock()
        self._pending: dict[str, PermissionRequest] = {}
        self._always: set[str] = set()
        self._proc: Any = None
        self._turn_cost = 0.0
        self._turn_ended = False
        self._interrupted = False
        self._secrets: list[str] = []

    # --- the transcript --------------------------------------------------------

    @property
    def _dir(self) -> Path:
        return self.manager.sessions_dir

    def _emit(self, kind: str, **fields: Any) -> Json:
        with self._cond:
            event = {"seq": len(self._events) + 1, "kind": kind, "at": _now()}
            event.update(redact(fields, self._secrets))
            self._events.append(event)
            self._append_to_disk(event)
            self._cond.notify_all()
        return event

    def _append_to_disk(self, event: Json) -> None:
        try:
            with open(self._dir / f"{self.id}.jsonl", "a", encoding="utf-8") as fh:
                fh.write(json.dumps(event, default=str) + "\n")
        except OSError as exc:                                  # pragma: no cover
            print(f"[console] could not save the transcript: {exc}", file=sys.stderr)

    def _save_meta(self) -> None:
        try:
            (self._dir / f"{self.id}.json").write_text(json.dumps(self.info(), indent=2),
                                                       encoding="utf-8")
        except OSError as exc:                                  # pragma: no cover
            print(f"[console] could not save the session: {exc}", file=sys.stderr)

    def events_after(self, seq: int) -> list[Json]:
        with self._cond:
            return [dict(e) for e in self._events[max(int(seq), 0):]]

    def wait_events(self, seq: int, timeout: float) -> list[Json]:
        """Events after ``seq``, waiting up to ``timeout`` for one to arrive."""
        with self._cond:
            if len(self._events) <= seq:
                self._cond.wait(timeout)
            return [dict(e) for e in self._events[max(int(seq), 0):]]

    def info(self) -> Json:
        cap = session_cap_usd()
        return {
            "id": self.id,
            "project_path": self.project_path,
            "project_name": self.project_name,
            "created_at": self.created_at,
            "cli_session_id": self.cli_session_id,
            "state": self.state,
            "turns": self.turns,
            "total_cost_usd": round(self.total_cost_usd, 6),
            "session_cap_usd": cap,
            "cap_reached": bool(cap) and self.total_cost_usd >= cap,
        }

    def pending(self) -> list[Json]:
        """The permission cards still waiting on a person, as the chat shows them."""
        with self._cond:
            open_ids = [r.id for r in self._pending.values() if r.decision is None]
            cards = {e["request_id"]: e for e in self._events
                     if e["kind"] == "permission" and e["request_id"] in open_ids}
        return [dict(cards[i]) for i in open_ids if i in cards]

    # --- a turn ----------------------------------------------------------------

    def send(self, text: str) -> None:
        """Start a turn with the user's message. Returns once it is under way."""
        if not enabled():
            raise ConsoleDisabled()
        text = str(text or "").strip()
        if not text:
            raise ValueError("an empty message")
        cap = session_cap_usd()
        with self._cond:
            if self.state == "running":
                raise ConsoleBusy("a turn is already running — wait for it or interrupt it")
            if cap and self.total_cost_usd >= cap:
                raise SpendCapReached(
                    f"this session has spent ${self.total_cost_usd:.2f} of its "
                    f"${cap:.2f} cap, so no new turn starts. Start a new session, or "
                    f"raise {CAP_ENV}."
                )
            self.state = "running"
            self._turn_cost = 0.0
            self._turn_ended = False
            self._interrupted = False
        self._secrets = secret_values(self.project_path)
        self._emit("user", text=text)
        self._emit("state", state="running")
        try:
            remaining = (cap - self.total_cost_usd) if cap else None
            cmd = build_command(self.project_path, resume=self.cli_session_id,
                                budget_usd=remaining)
            self._proc = self.manager.spawn(cmd, self.project_path, _cli_env())
        except Exception as exc:
            self._emit("notice", level="error", text=f"The Claude CLI did not start: {exc}")
            self._finish()
            return
        threading.Thread(target=self._read, args=(self._proc,), daemon=True,
                         name=f"console-{self.id}").start()
        self._write({"type": "control_request",
                     "request_id": f"init_{secrets.token_hex(4)}",
                     "request": {"subtype": "initialize", "hooks": None}})
        self._write({"type": "user", "session_id": self.cli_session_id or "default",
                     "parent_tool_use_id": None,
                     "message": {"role": "user", "content": text}})

    def _write(self, message: Json) -> bool:
        proc = self._proc
        if proc is None or proc.stdin is None:
            return False
        with self._write_lock:
            try:
                proc.stdin.write(json.dumps(message) + "\n")
                proc.stdin.flush()
                return True
            except (OSError, ValueError) as exc:
                print(f"[console] could not write to the CLI: {exc}", file=sys.stderr)
                return False

    def _close_stdin(self, proc: Any) -> None:
        with self._write_lock:
            try:
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.close()
            except (OSError, ValueError, AttributeError):
                pass

    def _read(self, proc: Any) -> None:
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    evt = json.loads(line)
                except json.JSONDecodeError:
                    continue
                try:
                    self._handle(evt, proc)
                except Exception as exc:                        # pragma: no cover
                    print(f"[console] bad event: {exc}", file=sys.stderr)
        except Exception as exc:                                # pragma: no cover
            print(f"[console] stream error: {exc}", file=sys.stderr)
        finally:
            try:
                proc.wait(timeout=EXIT_GRACE_SECONDS)
            except Exception:
                try:
                    proc.kill()
                except Exception:                               # pragma: no cover
                    pass
            if not self._turn_ended:
                self._end_turn(0.0, "error", "The session ended without finishing its turn.")
            self._finish()

    def _handle(self, evt: Json, proc: Any) -> None:
        etype = evt.get("type")
        if evt.get("session_id") and etype in ("system", "result"):
            self.cli_session_id = str(evt["session_id"])
        if etype == "control_request":
            request = evt.get("request") or {}
            if request.get("subtype") == "can_use_tool":
                self._ask(str(evt.get("request_id") or ""), request)
            return
        if etype == "control_cancel_request":
            self._resolve(str(evt.get("request_id") or ""), "deny", by="cancelled",
                          reason="The agent withdrew this request.", respond=False)
            return
        if etype == "system" and evt.get("subtype") == "init":
            self._emit("system", model=str(evt.get("model") or ""))
            return
        if etype == "assistant":
            for block in _blocks(evt):
                if block.get("type") == "text" and (block.get("text") or "").strip():
                    self._emit("text", text=block["text"])
                elif block.get("type") == "tool_use":
                    self._emit("tool_call", tool_use_id=str(block.get("id") or ""),
                               name=str(block.get("name") or "tool"),
                               input=block.get("input") or {})
            return
        if etype == "user":
            for block in _blocks(evt):
                if block.get("type") == "tool_result":
                    self._emit("tool_result", tool_use_id=str(block.get("tool_use_id") or ""),
                               content=_result_text(block.get("content"))[:MAX_RESULT_CHARS],
                               is_error=bool(block.get("is_error")))
            return
        if etype == "result":
            cost = evt.get("total_cost_usd")
            subtype = str(evt.get("subtype") or "")
            if self._interrupted:
                outcome, message = "interrupted", "Interrupted."
            elif subtype == "error_max_budget_usd":
                outcome, message = "cap", "Stopped: the session's spend cap was reached."
            elif subtype == "error_max_turns":
                outcome, message = "turn_limit", "Stopped: the turn limit was reached."
            elif evt.get("is_error"):
                outcome, message = "error", str(evt.get("result") or "The turn ended in an error.")
            else:
                outcome, message = "done", ""
            self._end_turn(float(cost or 0.0), outcome, message,
                           num_turns=int(evt.get("num_turns") or 0))
            # The turn is over: closing stdin lets the CLI exit.
            self._close_stdin(proc)

    def _end_turn(self, cost: float, outcome: str, message: str, num_turns: int = 0) -> None:
        with self._cond:
            if self._turn_ended:
                return
            self._turn_ended = True
            self.total_cost_usd += max(cost, 0.0)
            self.turns += 1
        # Nothing can answer a request once its turn is over.
        for request in list(self._pending.values()):
            self._resolve(request.id, "deny", by="ended",
                          reason="The turn ended before this was answered.", respond=False)
        self._emit("turn_end", cost_usd=round(cost, 6),
                   total_cost_usd=round(self.total_cost_usd, 6),
                   num_turns=num_turns, outcome=outcome, message=message,
                   session_cap_usd=session_cap_usd())
        self._save_meta()

    def _finish(self) -> None:
        with self._cond:
            self.state = "idle"
            self._proc = None
        self._emit("state", state="idle")
        self._save_meta()

    # --- permission ----------------------------------------------------------------

    def _ask(self, request_id: str, request: Json) -> None:
        tool = str(request.get("tool_name") or "tool")
        tool_input = request.get("input") or {}
        req = PermissionRequest(request_id, tool, tool_input,
                                str(request.get("tool_use_id") or ""))
        rules, label = always_rules(tool, tool_input, root=self.project_path)
        refusal = policy_refusal(tool, tool_input)
        with self._cond:
            self._pending[request_id] = req
            auto = refusal is None and session_allows(tool, tool_input, self._always,
                                                      root=self.project_path)
        if refusal:
            self._emit("notice", level="info", text=refusal)
            self._resolve(request_id, "deny", by="policy", reason=refusal)
            return
        if auto:
            if tool in FILE_TOOLS:
                reason = f"allowed for this session ({tool} in {self.project_path})"
            else:
                reason = f"allowed for this session ({', '.join(sorted(rules))})"
            self._resolve(request_id, "allow", by="session_rule", reason=reason)
            return
        timeout = permission_timeout()
        always_note = None
        if label is None and own_tool(tool) is not None:
            always_note = ("“Always allow” is not offered for an eng-crew action that "
                           "starts, stops or spends, so each call asks.")
        elif label is None and tool in FILE_TOOLS:
            always_note = FILE_OUTSIDE_NOTE
        self._emit("permission", request_id=request_id, tool=tool, input=tool_input,
                   preview=preview(tool, tool_input, self.project_path),
                   always_label=label, always_note=always_note, timeout_seconds=timeout)
        threading.Thread(target=self._expire, args=(req, timeout), daemon=True).start()

    def _expire(self, req: PermissionRequest, timeout: float) -> None:
        if not req.answered.wait(timeout):
            self._resolve(req.id, "deny", by="timeout",
                          reason=f"No answer within {timeout:g} seconds, so this was denied.")

    def decide(self, request_id: str, decision: str, reason: str = "") -> Json:
        """A person's answer: ``allow`` (once), ``always`` (this session) or ``deny``."""
        decision = str(decision or "").lower()
        if decision not in ("allow", "always", "deny"):
            raise ValueError("decision must be allow, always or deny")
        with self._cond:
            req = self._pending.get(request_id)
            if req is None or req.decision is not None:
                raise KeyError(request_id)
            if decision == "always":
                rules, _ = always_rules(req.tool, req.input, root=self.project_path)
                if not rules and own_tool(req.tool) is not None:
                    raise ValueError(
                        "Always allow is not offered for an eng-crew action that starts, "
                        "stops or spends. Allow it once instead.")
                if not rules and req.tool in FILE_TOOLS:
                    raise ValueError(
                        "Always allow is offered only for a file inside this session's "
                        "project folder. Allow it once instead.")
                if not rules:
                    raise ValueError(
                        "Always allow is not offered for this command: it can run other "
                        "code, or it could not be checked part by part. Allow it once instead.")
                self._always.update(rules)
        return self._resolve(request_id, decision, by="user", reason=reason)

    def _resolve(self, request_id: str, decision: str, *, by: str, reason: str = "",
                 respond: bool = True) -> Json:
        with self._cond:
            req = self._pending.get(request_id)
            if req is None or req.decision is not None:
                return {}
            req.decision = decision
            del self._pending[request_id]
        req.answered.set()
        allowed = decision in ("allow", "always")
        if respond:
            if allowed:
                answer = {"behavior": "allow", "updatedInput": req.input}
            else:
                if by == "user":
                    message = "The user denied this tool call." + (
                        f" Their reason: {reason}" if reason else "")
                else:
                    message = reason or "This tool call was denied."
                answer = {"behavior": "deny", "message": message}
            self._write({"type": "control_response", "response": {
                "subtype": "success", "request_id": request_id, "response": answer}})
        entry: Json = {
            "at": _now(),
            "session_id": self.id,
            "project": self.project_name,
            "tool": req.tool,
            "summary": summary(req.tool, req.input),
            "decision": "allow" if allowed else "deny",
            "scope": "session" if decision == "always" else "once",
            "by": by,
            "reason": reason,
        }
        folder: Json = {}
        if req.tool in FILE_TOOLS and (decision == "always" or by == "session_rule"):
            folder = {"folder": self.project_path}
            entry.update(folder)
        entry = redact(entry, self._secrets)
        self.manager.log_decision(entry)
        self._emit("permission_decision", request_id=request_id, tool=req.tool,
                   decision=entry["decision"], scope=entry["scope"], by=by, reason=reason,
                   **folder)
        return entry

    # --- interrupt -------------------------------------------------------------------

    def interrupt(self) -> bool:
        """Stop the running turn. Anything waiting on a person is denied first."""
        with self._cond:
            proc = self._proc
            if self.state != "running" or proc is None:
                return False
            self._interrupted = True
        for request in list(self._pending.values()):
            self._resolve(request.id, "deny", by="interrupt",
                          reason="The user interrupted the turn.")
        self._emit("notice", level="info", text="Interrupt requested.")
        self._write({"type": "control_request",
                     "request_id": f"interrupt_{secrets.token_hex(4)}",
                     "request": {"subtype": "interrupt"}})

        def _force() -> None:
            time.sleep(EXIT_GRACE_SECONDS)
            if self._proc is proc and proc.poll() is None:
                try:
                    proc.kill()
                except Exception:                               # pragma: no cover
                    pass

        threading.Thread(target=_force, daemon=True).start()
        return True


def _blocks(evt: Json) -> list[Json]:
    content = (evt.get("message") or {}).get("content")
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            elif isinstance(item, dict) and item.get("type") == "image":
                parts.append("[image]")
        return "\n".join(parts)
    return "" if content is None else str(content)


# --- every session -------------------------------------------------------------------------


class ConsoleManager:
    """The dashboard's Console sessions, kept in memory and on disk."""

    LOG_NAME = "permissions.jsonl"

    def __init__(self, store_dir: Path | str | None = None,
                 spawn: Callable[[list[str], str, dict[str, str]], Any] | None = None) -> None:
        self._store_dir = Path(store_dir) if store_dir else None
        self.spawn = spawn or _default_spawn
        self._sessions: dict[str, ConsoleSession] = {}
        self._lock = threading.Lock()
        self._log_lock = threading.Lock()

    @property
    def store_dir(self) -> Path:
        if self._store_dir is None:
            from . import config

            path = Path(config.DATA_DIR) / "console"
        else:
            path = self._store_dir
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def sessions_dir(self) -> Path:
        path = self.store_dir / "sessions"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def create(self, project_path: str, project_name: str = "") -> ConsoleSession:
        if not enabled():
            raise ConsoleDisabled()
        session = ConsoleSession(self, uuid.uuid4().hex[:12], str(project_path), project_name)
        with self._lock:
            self._sessions[session.id] = session
        session._save_meta()
        return session

    def get(self, session_id: str) -> ConsoleSession | None:
        if not re.fullmatch(r"[A-Za-z0-9]{1,64}", str(session_id or "")):
            return None
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                session = self._load(session_id)
                if session is not None:
                    self._sessions[session_id] = session
            return session

    def _load(self, session_id: str) -> ConsoleSession | None:
        """A session from an earlier dashboard process: transcript and spend.
        Its process is gone, so nothing in it is pending any more."""
        meta_path = self.sessions_dir / f"{session_id}.json"
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        session = ConsoleSession(self, session_id, meta.get("project_path", ""),
                                 meta.get("project_name", ""), meta.get("created_at", ""))
        session.cli_session_id = meta.get("cli_session_id", "")
        session.total_cost_usd = float(meta.get("total_cost_usd") or 0.0)
        session.turns = int(meta.get("turns") or 0)
        try:
            for line in (self.sessions_dir / f"{session_id}.jsonl").read_text(
                    encoding="utf-8").splitlines():
                if line.strip():
                    session._events.append(json.loads(line))
        except (OSError, ValueError):
            pass
        # A card the earlier process never answered cannot be answered now: the
        # CLI that asked is gone. Close it as a denial so the chat stops offering
        # buttons that would only be refused, and log it like any other answer.
        decided = {e.get("request_id") for e in session._events
                   if e.get("kind") == "permission_decision"}
        for event in list(session._events):
            if event.get("kind") != "permission" or event.get("request_id") in decided:
                continue
            reason = "The dashboard restarted before this was answered."
            tool = str(event.get("tool") or "tool")
            self.log_decision({
                "at": _now(), "session_id": session_id, "project": session.project_name,
                "tool": tool, "summary": summary(tool, event.get("input") or {}),
                "decision": "deny", "scope": "once", "by": "ended", "reason": reason,
            })
            session._emit("permission_decision", request_id=event.get("request_id"),
                          tool=tool, decision="deny", scope="once", by="ended",
                          reason=reason)
        return session

    def all(self) -> list[Json]:
        seen = {}
        for path in self.sessions_dir.glob("*.json"):
            try:
                meta = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            seen[meta.get("id")] = meta
        with self._lock:
            for session in self._sessions.values():
                seen[session.id] = session.info()
        return sorted((m for m in seen.values() if m.get("id")),
                      key=lambda m: m.get("created_at", ""), reverse=True)

    # --- the permission log ----------------------------------------------------------

    def log_decision(self, entry: Json) -> None:
        with self._log_lock:
            try:
                with open(self.store_dir / self.LOG_NAME, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, default=str) + "\n")
            except OSError as exc:                              # pragma: no cover
                print(f"[console] could not write the permission log: {exc}", file=sys.stderr)

    def permission_log(self, limit: int = 200) -> list[Json]:
        """The newest decisions first."""
        try:
            lines = (self.store_dir / self.LOG_NAME).read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        entries = []
        for line in reversed(lines):
            try:
                entries.append(json.loads(line))
            except ValueError:
                continue
            if len(entries) >= limit:
                break
        return entries


manager = ConsoleManager()


def get_manager() -> ConsoleManager:
    return manager
