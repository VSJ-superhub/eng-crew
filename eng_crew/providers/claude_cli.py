"""Claude CLI provider.

Runs the agentic CLI as a subprocess over `--output-format stream-json`, so the
run reports what it is doing while it does it instead of returning one opaque
blob at the end. Callers pass ``on_event`` to observe progress and the returned
LLMResult carries the CLI ``session_id``, which a later call can ``--resume`` to
continue in the same context rather than starting cold.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterator

from .. import hooks, mcp_policy, models
from .base import LLMResult, Provider, calculate_cost

# Prefix applied to output from a run that exhausted its turn budget. The
# verification gate keys off this exact string (see eng_crew.verify).
TRUNCATION_PREFIX = (
    "[TRUNCATED: max turns reached — the implementation may be incomplete]\n"
)

_MAX_RETRIES = 3
#: The result subtype the CLI ends a session with when ``--max-budget-usd`` is hit.
_BUDGET_STOP = "error_max_budget_usd"
_RETRY_DELAYS = [2, 5, 10]


class CLIErrorResult(RuntimeError):
    """The CLI finished with an error result rather than the model's answer.

    A usage limit ("You've hit your session limit · resets …") arrives this way:
    a normal `result` event whose text is the error and whose `is_error` is set.
    Returned as text it reads as the model's reply — a builder "summary", a
    reviewer "verdict" — so it is raised instead, and each caller treats it as
    the step not having happened.
    """

# The CLI prefers a static API key over the claude.ai subscription OAuth it is
# actually meant to use here, so an ANTHROPIC_API_KEY inherited from .env (see
# eng_crew.mcp_server, which loads .env into every subprocess env) silently
# reroutes the run onto a pay-as-you-go account and fails with "Credit balance
# is too low". Strip those vars for CLI subprocesses only — the anthropic_api
# provider still needs them.
_AUTH_VARS_TO_STRIP = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")

# The event type this provider synthesises for a finished tool call. It is not
# a CLI event: the CLI reports a tool_use and, later, its tool_result, and the
# thing worth recording — one call, with a duration and an outcome — only
# exists once the two are paired. Callers that record the trace key off this
# (see eng_crew.tracing); summarize_event deliberately ignores it, so tracing
# adds no progress lines of its own.
TOOL_CALL_EVENT = "tool_call"

#: Outcome of a tool call whose result never arrived — the stream ended first
#: (turn limit, crash, cancelled run). Recorded rather than dropped: a run cut
#: off mid-Bash is exactly what someone reading the trace is looking for.
INCOMPLETE = "incomplete"


def _extra_mcp_servers(cwd: str) -> dict:
    """MCP servers eng-crew adds for an agent session, by project directory.

    One place decides this, so every agent that runs through the CLI gets the
    same set. Optional integrations answer with {} when they are off.
    """
    from .. import entroly_integration

    try:
        return entroly_integration.mcp_servers(cwd)
    except Exception as exc:
        print(f"[claude_cli] entroly MCP config skipped: {exc}", file=sys.stderr)
        return {}


def _cli_env(cwd: str = ".") -> dict[str, str]:
    """Parent env minus the auth vars that shadow the CLI's own credentials,
    with eng-crew's data directory pointed at a scratch one for this session.

    The parent's ENG_CREW_DATA_DIR names the live tracker; a builder that ran
    eng-crew — or eng-crew's own tests, when eng-crew is the target — would
    otherwise read and write it. See eng_crew.hooks.session_env.
    """
    env = {k: v for k, v in os.environ.items() if k not in _AUTH_VARS_TO_STRIP}
    env.update(hooks.session_env(cwd or "."))
    return env


def _feed(stdin, text: str) -> None:
    """Write the prompt to the CLI and close stdin so it starts."""
    try:
        stdin.write(text)
    except (BrokenPipeError, OSError, ValueError):
        pass  # the process died early; its exit code and stderr say why
    finally:
        try:
            stdin.close()
        except (BrokenPipeError, OSError, ValueError):
            pass


#: How much of a target a traced row keeps. Long enough that a real command —
#: a pytest invocation naming a few files, a pnpm script with its flags — is
#: read rather than guessed at.
MAX_TARGET_CHARS = 200

#: How much of a target the one-line progress text keeps. That line lands in
#: the runs table and in Discord, where a long line is worse than a short one.
PROGRESS_TARGET_CHARS = 60

#: The tools whose target is a shell command rather than a path or a pattern.
_SHELL_TOOLS = {"bash", "powershell", "shell"}

# `cd <worktree> && …`, `cd <worktree>; …`, `Set-Location <worktree>; …`: the
# builder puts one of these in front of nearly every command it runs, because
# the shell it is given is not the run's worktree. It is the same path on every
# row, it says nothing about the call, and at 60 characters it was the whole
# target.
_CD_PREFIX = re.compile(
    r"""^\s*
        (?:cd|chdir|Set-Location|sl|pushd)\s+   # the change-directory verb
        (?:"[^"]*"|'[^']*'|[^\s;&|]+)           # its argument, quoted or bare
        \s*(?:&&|\|\||;|&)\s*                   # the separator before the work
    """,
    re.VERBOSE | re.IGNORECASE,
)

# A heredoc. Everything after the first line is a script, not the command.
_HEREDOC = re.compile(r"""<<-?\s*(?:["']|\\|\w)""")

# A variable whose name says its value is a credential. The value goes; the
# name stays, because *which* credential the command needed is the readable
# part. Matched without regard to case, so `--api-key=…` is covered too.
_SECRET_ASSIGNMENT = re.compile(
    r"""(?P<name>[A-Za-z_][A-Za-z0-9_]*
                 (?:KEY|TOKEN|SECRET|PASSWORD)
                 [A-Za-z0-9_]*)
        \s*=\s*
        (?P<value>"[^"]*"|'[^']*'|[^\s;&|]+)
    """,
    re.VERBOSE | re.IGNORECASE,
)


def _path_variants(path: str) -> list[str]:
    """One directory spelled every way a command could carry it."""
    seen: list[str] = []
    for form in (path, path.replace("\\", "/"), path.replace("/", "\\")):
        form = form.rstrip("/\\")
        if form and form not in seen:
            seen.append(form)
    return seen


def _shorten_paths(text: str, cwd: str) -> str:
    """The run's own worktree path, wherever it appears, read as `.`."""
    for form in _path_variants(cwd):
        text = re.sub(re.escape(form), ".", text, flags=re.IGNORECASE)
    return text


def clean_command(command: str, cwd: str = "") -> str:
    """A shell command as it is worth recording: the work, not the plumbing.

    Drops the leading change-directory prefix, shortens the run's own worktree
    path to `.`, keeps only the first line of a heredoc, and redacts the value
    of any variable whose name says it is a credential.
    """
    text = str(command)

    # The prefix can be stacked (`cd x && cd y && …`); take them all.
    for _ in range(3):
        shorter = _CD_PREFIX.sub("", text, count=1)
        if shorter == text:
            break
        text = shorter

    if _HEREDOC.search(text):
        text = text.split("\n", 1)[0]

    if cwd:
        text = _shorten_paths(text, cwd)

    return _SECRET_ASSIGNMENT.sub(lambda m: f"{m.group('name')}=***", text)


def tool_target(block: dict[str, Any], cwd: str = "",
                limit: int = MAX_TARGET_CHARS) -> str:
    """What one tool_use block acted on: the file, the command, the pattern.

    The single place this is derived, so a progress line, a traced row and the
    run page all name the same thing. '' when the tool took nothing worth
    naming. ``cwd`` is the run's worktree, which reads as `.` in the result.
    """
    inp = block.get("input") or {}
    if not isinstance(inp, dict):
        return ""
    command = inp.get("command")
    name = str(block.get("name") or "").lower()
    if command and (name in _SHELL_TOOLS or not inp.get("file_path")):
        target = clean_command(command, cwd)
    else:
        target = str(
            inp.get("file_path")
            or inp.get("pattern")
            or command
            or inp.get("description")
            or ""
        )
        if cwd:
            target = _shorten_paths(target, cwd)

    return " ".join(target.split())[:limit].strip()


def narration_text(evt: dict) -> str:
    """The agent's own words in one assistant event, '' if it only used tools.

    Longer than a progress line is allowed: this is kept as its own row rather
    than squeezed into the runs table, and a sentence cut at 80 characters
    stops being a sentence.
    """
    if evt.get("type") != "assistant":
        return ""
    said = [
        (b.get("text") or "").strip()
        for b in _blocks(evt)
        if b.get("type") == "text"
    ]
    return "\n".join(t for t in said if t)[:2000]


def summarize_event(evt: dict[str, Any], cwd: str = "") -> str:
    """One human-readable progress line for a stream event, '' if uninteresting.

    Kept deliberately terse: this text lands in the runs table and the dashboard,
    where a long line is worse than no line. The traced row keeps more of the
    same target (MAX_TARGET_CHARS); this line keeps PROGRESS_TARGET_CHARS.
    """
    etype = evt.get("type")

    if etype == "system" and evt.get("subtype") == "init":
        return f"started ({evt.get('model', 'model?')})"

    if etype == "assistant":
        blocks = (evt.get("message") or {}).get("content") or []
        for block in blocks:
            if block.get("type") == "tool_use":
                name = block.get("name", "tool")
                target = tool_target(block, cwd, limit=PROGRESS_TARGET_CHARS)
                return f"{name}: {target}".strip().rstrip(":")
        for block in blocks:
            if block.get("type") == "text":
                text = (block.get("text") or "").strip().replace("\n", " ")
                if text:
                    return text[:80]
        return ""

    if etype == "result":
        subtype = evt.get("subtype", "")
        turns = evt.get("num_turns", "?")
        if subtype == "error_max_turns":
            return f"stopped: turn limit reached after {turns} turns"
        if subtype == _BUDGET_STOP:
            return f"stopped: spending cap reached after {turns} turns"
        return f"finished ({turns} turns)"

    return ""


def _emit(on_event: Callable | None, evt: dict) -> None:
    """Hand one event to the caller's callback. A bad callback is its problem."""
    if on_event is None:
        return
    try:
        on_event(evt)
    except Exception as exc:  # a bad callback must not kill the run
        print(f"[claude_cli] on_event error: {exc}", file=sys.stderr)


def _blocks(evt: dict) -> list[dict]:
    """The content blocks of an assistant/user event, or []."""
    content = (evt.get("message") or {}).get("content")
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


class ToolCallTimeline:
    """Pairs each tool_use with its tool_result and times the gap.

    The CLI reports the two halves of a tool call as separate events, and calls
    can interleave, so the pairing is by ``tool_use_id`` rather than by order —
    matching the wrong result would swap one tool's duration onto another's.
    A call still open when the stream ends is reported as `incomplete`.
    """

    def __init__(self, cwd: str = "") -> None:
        # The run's worktree, so a command naming it reads as `.`.
        self._cwd = cwd
        # tool_use_id -> (tool name, what it acted on, monotonic start,
        # wall-clock start)
        self._open: dict[str, tuple[str, str, float, str]] = {}

    def observe(self, evt: dict) -> list[dict]:
        """Note one stream event. Returns the tool calls it completed."""
        etype = evt.get("type")
        if etype == "assistant":
            for block in _blocks(evt):
                if block.get("type") == "tool_use" and block.get("id"):
                    self._open[str(block["id"])] = (
                        str(block.get("name") or "tool"),
                        tool_target(block, self._cwd),
                        time.monotonic(),
                        _utcnow(),
                    )
            return []
        if etype != "user":
            return []

        done = []
        for block in _blocks(evt):
            if block.get("type") != "tool_result":
                continue
            opened = self._open.pop(str(block.get("tool_use_id") or ""), None)
            if opened is None:
                continue  # a result for a call we never saw start
            name, target, started, started_at = opened
            done.append(_tool_call_event(
                name, target, started_at, started,
                "error" if block.get("is_error") else "success",
            ))
        return done

    def flush(self) -> list[dict]:
        """The calls that never got a result. Empties the timeline."""
        pending, self._open = self._open, {}
        return [
            _tool_call_event(name, target, started_at, started, INCOMPLETE)
            for name, target, started, started_at in pending.values()
        ]


def _utcnow() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _tool_call_event(name: str, target: str, started_at: str, started: float,
                     outcome: str) -> dict:
    return {
        "type": TOOL_CALL_EVENT,
        "tool_name": name,
        # The file edited, the command run, the pattern searched — what makes
        # the traced line readable rather than just "Bash 3.2s".
        "target": target,
        "started_at": started_at,
        "duration_ms": max(0, int((time.monotonic() - started) * 1000)),
        "outcome": outcome,
    }


def _effort(level: str | None) -> str:
    """The effort level for a session. A level the CLI rejects is a bug here.

    Refused rather than passed through: `claude --effort turbo` fails the whole
    session, and a typo in a caller must surface as that caller's error, not as
    a build that died for no visible reason.
    """
    if not level:
        return models.DEFAULT_EFFORT
    if level not in models.EFFORTS:
        raise ValueError(
            f"unknown effort level {level!r} — the Claude CLI accepts "
            f"{', '.join(models.EFFORTS)}"
        )
    return level


class ClaudeCLIProvider(Provider):
    def has_credentials(self) -> bool:
        return True

    def get_client(self) -> Any:
        return None

    def count_tokens(self, text: str) -> int:
        return len(text) // 4

    # ------------------------------------------------------------------

    def _build_cmd(self, model: str, prompt: str, kwargs: dict) -> list[str]:
        # The prompt goes on stdin, not argv: Windows caps a command line at
        # 32767 chars, and a review prompt carrying a 30k diff blew past it
        # (WinError 206) — every retry failed and the call returned nothing.
        cmd = [
            "claude", "-p",
            # stream-json requires --verbose when used with --print.
            "--output-format", "stream-json",
            "--verbose",
            "--max-turns", str(kwargs.get("max_turns", 8)),
            "--model", model,
            # How hard this session thinks, said explicitly rather than left to
            # whatever the resolved model happens to default to (it differs
            # between models). Callers that know the ticket's tier pass it; one
            # that does not still gets a named level. See eng_crew.models.
            "--effort", _effort(kwargs.get("effort")),
            "--dangerously-skip-permissions",
        ]
        # A tool list restricts the session with --tools, not --allowedTools:
        # under --dangerously-skip-permissions --allowedTools only pre-approves,
        # so a session given `--allowedTools Read` still ran Bash. --tools sets
        # which built-in tools exist in the session at all. It names built-in
        # tools only — MCP tools come from the --mcp-config below and are not
        # filtered by it, so a restricted session keeps its configured servers.
        allowed_tools = kwargs.get("allowed_tools")
        if allowed_tools:
            cmd.extend(["--tools", allowed_tools])
        # A session that must not touch the tree — the ticket reviewer is one —
        # names what it may not use, since an empty allow-list is not a denial.
        disallowed_tools = kwargs.get("disallowed_tools")
        if disallowed_tools:
            cmd.extend(["--disallowedTools", disallowed_tools])
        # Every session runs with an explicit MCP configuration and
        # --strict-mcp-config, so the CLI ignores the user's global and project
        # servers (dispatch, mail, trading) and loads only what eng-crew
        # configures for agents — never eng-crew's own server — plus entroly's
        # optimizer when it is enabled and installed. A sandboxed session
        # (no_mcp, the ticket reviewer) gets none at all.
        allow = not kwargs.get("no_mcp")
        # A session kept apart for a shared project gets none of the configured
        # servers either: one could be a memory every project writes to. Entroly
        # indexes one folder, so it stays where the session has a folder.
        unattached = not kwargs.get("cwd") or not allow
        level = hooks.isolation(kwargs.get("cwd") or ".",
                                kwargs.get("main_project_path"),
                                unattached=unattached)
        extra = {}
        if allow and level != hooks.ISOLATE_ALL:
            extra = _extra_mcp_servers(kwargs.get("cwd") or ".")
        apart: dict[str, Any] = {"spec": ""} if level else {}
        cmd.extend(mcp_policy.cli_args(allow_servers=allow, extra=extra, **apart))
        # Project settings only — the user's own settings and hooks are not this
        # session's to run — plus eng-crew's own hooks: the safety guard, and the
        # reminder that puts a ticket back after a compaction. See eng_crew.hooks.
        cmd.extend(hooks.cli_args(
            kwargs.get("cwd") or ".",
            main_project_path=kwargs.get("main_project_path"),
            ticket=kwargs.get("ticket_brief"),
            unattached=unattached,
        ))
        resume_session = kwargs.get("resume_session")
        if resume_session:
            cmd.extend(["--resume", str(resume_session)])
        # A spending cap for the whole session — a ticket's remaining budget. The
        # CLI stops the session when it is reached, so one call cannot overrun.
        max_budget = kwargs.get("max_budget_usd")
        if max_budget is not None:
            cmd.extend(["--max-budget-usd", f"{max(float(max_budget), 0.01):.2f}"])
        return cmd

    def _stream(self, cmd: list[str], cwd: str, prompt: str = "") -> Iterator[dict]:
        """Yield parsed events as the CLI emits them."""
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            cwd=cwd,
            env=_cli_env(cwd),
        )
        # Written from a thread so a large prompt cannot deadlock against a
        # full stdout pipe.
        writer = threading.Thread(target=_feed, args=(proc.stdin, prompt), daemon=True)
        writer.start()
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    # Non-JSON on stdout is not fatal — surface it and continue.
                    print(f"[claude_cli] non-JSON line: {line[:160]}", file=sys.stderr)
        finally:
            if proc.stdout:
                proc.stdout.close()
            stderr = ""
            if proc.stderr:
                stderr = proc.stderr.read()
                proc.stderr.close()
            proc.wait()
            self._last_returncode = proc.returncode
            self._last_stderr = stderr

    def _attempt(self, cmd: list[str], cwd: str, on_event: Callable | None,
                 prompt: str = "") -> dict:
        """One CLI invocation. Returns a dict of what the stream reported."""
        collected = {
            "text": "",
            "session_id": "",
            "input_tokens": 0,
            "output_tokens": 0,
            "cost_usd": 0.0,
            "truncated": False,
            "got_result": False,
            "is_error": False,
            "num_turns": 0,
        }
        timeline = ToolCallTimeline(cwd)

        try:
            for evt in self._stream(cmd, cwd, prompt):
                if not collected["session_id"] and evt.get("session_id"):
                    collected["session_id"] = evt["session_id"]

                _emit(on_event, evt)
                for call in timeline.observe(evt):
                    _emit(on_event, call)

                if evt.get("type") != "result":
                    continue

                collected["got_result"] = True
                collected["text"] = evt.get("result") or ""
                usage = evt.get("usage") or {}
                collected["input_tokens"] = int(usage.get("input_tokens", 0) or 0)
                collected["output_tokens"] = int(usage.get("output_tokens", 0) or 0)
                cost = evt.get("total_cost_usd")
                collected["cost_usd"] = float(cost) if cost is not None else 0.0
                collected["num_turns"] = int(evt.get("num_turns") or 0)
                if evt.get("subtype") in ("error_max_turns", _BUDGET_STOP):
                    # Stopped by a limit eng-crew set, not broken: partial work,
                    # marked as such — and not retried, which would spend again.
                    collected["truncated"] = True
                elif evt.get("is_error"):
                    collected["is_error"] = True
        finally:
            # A stream that ended mid-tool — turn limit, crash, cancellation —
            # still has calls worth recording, and the retry loop above needs
            # the exception, so this runs on the way out either way.
            for call in timeline.flush():
                _emit(on_event, call)

        return collected

    def call(self, model: str, prompt: str, **kwargs) -> LLMResult:
        cwd = kwargs.get("cwd", ".")
        on_event = kwargs.get("on_event")
        cmd = self._build_cmd(model, prompt, kwargs)

        text = ""
        session_id = ""
        input_tokens = output_tokens = 0
        cost_usd = 0.0
        num_turns = 0

        for attempt in range(_MAX_RETRIES):
            try:
                got = self._attempt(cmd, cwd, on_event, prompt)
            except Exception as exc:
                print(
                    f"[claude_cli] stream error (attempt {attempt + 1}/{_MAX_RETRIES}): {exc}",
                    file=sys.stderr,
                )
                if attempt < _MAX_RETRIES - 1:
                    time.sleep(_RETRY_DELAYS[attempt])
                continue

            session_id = got["session_id"] or session_id
            input_tokens = got["input_tokens"]
            output_tokens = got["output_tokens"]
            cost_usd = got["cost_usd"] or calculate_cost(model, input_tokens, output_tokens)
            num_turns = got.get("num_turns", 0)
            text = got["text"]

            if got["is_error"]:
                # Not retried: a usage limit will still be there in ten seconds.
                raise CLIErrorResult(text.strip() or "the Claude CLI reported an error")

            if got["truncated"]:
                # Partial work is still useful, but must never read as complete.
                print(
                    f"[claude_cli] turn or spending limit reached — using partial output ({len(text)} chars)",
                    file=sys.stderr,
                )
                text = TRUNCATION_PREFIX + text
                break

            if got["got_result"] and text.strip():
                break

            rc = getattr(self, "_last_returncode", None)
            err = (getattr(self, "_last_stderr", "") or "")[:400].strip()
            print(
                f"[claude_cli] no usable result (rc={rc}): {err} "
                f"(attempt {attempt + 1}/{_MAX_RETRIES})",
                file=sys.stderr,
            )
            if attempt < _MAX_RETRIES - 1:
                time.sleep(_RETRY_DELAYS[attempt])

        return LLMResult(
            text=text,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost_usd,
            provider="claude_cli",
            model=model,
            session_id=session_id,
            num_turns=num_turns,
        )


def call(model, prompt, **kwargs):
    return ClaudeCLIProvider().call(model, prompt, **kwargs)
