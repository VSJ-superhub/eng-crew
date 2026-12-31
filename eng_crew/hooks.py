"""The hooks eng-crew gives every agent CLI session, and the settings file that
carries them.

Two problems this solves.

An agent session launched with no instruction to the contrary loads the *user's*
settings as well as the project's — their hooks included. A SessionStart hook
that injects a cross-project brief, a PreToolUse hook that asks a model
something, a Stop hook that posts somewhere: all of it then runs on every call
eng-crew makes, costing tokens, time and sometimes correctness, for a session
that is not the user sitting at a terminal. So every session is launched with
``--setting-sources project``: project settings only. The project's CLAUDE.md
and its ``.claude/skills`` are *memory and skills*, not settings, and are still
loaded — which is why ``--bare`` is deliberately not what is used here.

That leaves the session with no hooks at all, and a builder with file and shell
tools can do things no run should: push a branch, move ``main``, edit the
checkout the user is sitting in, or rewrite a ``.env``. So eng-crew hands every
session *its own* hooks through its own settings file (``--settings``), written
into eng-crew's data directory — the target project receives no files for this:

* a **PreToolUse guard** (:func:`guard_decision`) that refuses those calls with
  a reason the agent reads, while leaving the ordinary work of a run — commits,
  and the merges the conflict resolver lives on — alone;
* the same guard refuses a call that names eng-crew's **live data directory**
  — the tracking.db people are using — and every session runs with
  ``ENG_CREW_DATA_DIR`` pointed at a scratch directory of its own
  (:func:`session_env`), so eng-crew run from inside a build, its own test
  suite included when the target is eng-crew itself, opens a throwaway tracker;
* a **SessionStart ``compact`` hook** (:func:`compact_context`) that puts the
  ticket's title, acceptance criteria and base branch back after a compaction,
  which is exactly when an agent forgets what it was asked for. A session with
  no ticket gets no such hook.

This module is both the parent-side plumbing and the hook itself: the commands
in the settings file run ``python <this file> guard|compact``. So the hook half
uses the standard library only and imports nothing from ``eng_crew`` — it must
start fast, and it must work whether eng-crew is installed or on a path the
session knows nothing about. The guard fails *closed* (a guard that cannot
decide refuses); the compact hook fails *open* with a warning on stderr, since
a missing reminder is worse than a dead session.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

# --- the CLI flags (confirmed against `claude --help`) -------------------

#: Which settings files the session loads. ``project`` alone means the user's
#: own settings and hooks are not read.
SETTING_SOURCES_FLAG = "--setting-sources"
PROJECT_ONLY = "project"

#: The extra settings document eng-crew adds on top — its own hooks.
SETTINGS_FLAG = "--settings"

#: The subcommands of this file, as the settings file spells them.
GUARD_COMMAND = "guard"
COMPACT_COMMAND = "compact"

#: This file, which the hook commands run. Resolved once, so a settings file
#: written here names an absolute path whatever the session's cwd is.
HOOK_SCRIPT = Path(__file__).resolve()

#: PreToolUse: exit code 2 is how a hook blocks a tool call outright. Used when
#: the guard cannot produce a decision document — it fails closed.
BLOCK_EXIT_CODE = 2

#: The matcher the compaction hook is registered under.
COMPACT_MATCHER = "compact"


# --- what the guard refuses ---------------------------------------------

#: Branches a run may never move. A run's work belongs on its own branch.
PROTECTED_BRANCHES = ("main", "master")

#: Tools that write a file. ``file_path``/``notebook_path`` is the target.
_WRITING_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})

#: Tools that run a command. Their ``command`` is read instead.
_SHELL_TOOLS = frozenset({"Bash", "PowerShell", "Shell", "BashOutput"})

#: git subcommands that move a branch ref, or move a working tree onto one.
#: ``merge``, ``rebase`` and ``merge-base`` are deliberately absent: naming a
#: protected branch as the *source* of a merge changes nothing about it, and
#: the conflict resolver's whole job is merging inside its own worktree.
_REF_MOVING = frozenset({
    "checkout", "switch", "branch", "reset", "update-ref", "symbolic-ref",
    "push", "restore",
})

#: git flags that point a command at a different checkout than the session's.
_ELSEWHERE_FLAGS = ("-C", "--git-dir", "--work-tree", "--work-tree=", "--git-dir=")

#: Verbs that change where the rest of a command line runs.
_CD_VERBS = frozenset({"cd", "chdir", "set-location", "sl", "pushd"})

#: Shell verbs that write their argument. A `.env` named by one of these is a
#: write to it; `cat .env` is not.
_WRITE_VERBS = frozenset({
    "tee", "cp", "copy", "mv", "move", "set-content", "add-content",
    "out-file", "touch", "truncate", "dd", "install", "new-item",
})

#: Separators between the commands on one line. A single `&`/`|` is included:
#: `a & b` and a pipeline both hide a second command.
_SEGMENT_SPLIT = re.compile(r"&&|\|\||;|\n|&|\|")

#: A redirection into a file: `> x`, `>> x`, `1> x`.
_REDIRECT = re.compile(r"\d?>>?\s*(?P<target>\"[^\"]*\"|'[^']*'|[^\s;&|]+)")


def _norm(path: str) -> str:
    """One path spelled the single way comparisons can use."""
    return os.path.normcase(os.path.realpath(os.path.abspath(str(path))))


def is_env_file(path: str) -> bool:
    """Is this a `.env` file? ``.env.example`` is not one — it is a template
    that is meant to be in the repo, and holds no secret."""
    name = os.path.basename(str(path).strip().strip("\"'").replace("\\", "/"))
    if not name.startswith(".env"):
        return False
    return not name.endswith((".example", ".sample", ".template", ".dist"))


def within(root: str, path: str) -> bool:
    """Is ``path`` inside ``root``? A relative path is read against ``root``,
    which is the session's own working directory."""
    if not root:
        return True
    target = path if os.path.isabs(path) else os.path.join(root, path)
    root_n, target_n = _norm(root), _norm(target)
    return target_n == root_n or target_n.startswith(root_n + os.sep)


def _tokens(segment: str) -> list[str]:
    """One command split into words, quotes removed, quoted spaces kept.

    ``shlex`` is not used: on Windows a real command carries backslashes, and
    POSIX mode eats them.
    """
    out: list[str] = []
    for raw in re.findall(r"\"[^\"]*\"|'[^']*'|[^\s]+", segment):
        out.append(raw[1:-1] if raw[:1] in "\"'" and raw[-1:] == raw[:1] else raw)
    return out


def _is_protected(ref: str) -> bool:
    """Does this argument name main or master?"""
    name = str(ref).strip().lstrip("+").split(":")[-1]
    for prefix in ("refs/heads/", "refs/remotes/", "heads/"):
        if name.startswith(prefix):
            name = name[len(prefix):]
    return name.lower() in PROTECTED_BRANCHES


#: `git branch` flags that create, delete, rename, copy, force or re-point a
#: branch. With one of these, a protected name is the branch being changed.
_BRANCH_CHANGING_LONG = frozenset({
    "--delete", "--move", "--copy", "--force", "--set-upstream-to",
    "--unset-upstream", "--edit-description", "--track", "--no-track",
})
_BRANCH_CHANGING_SHORT = frozenset("dDmMcCfut")

#: `git branch` flags that only filter a listing. With one of these (and no
#: changing flag), `main` is what branches are compared against, not a target:
#: `git branch --no-merged main` moves nothing.
_BRANCH_LISTING = frozenset({
    "--merged", "--no-merged", "--contains", "--no-contains", "--points-at",
    "--list",
})


def _branch_listing(subcommand: str, rest: list[str]) -> bool:
    """Is this `git branch` command a read-only listing, whatever it names?"""
    if subcommand != "branch":
        return False
    listing = False
    for arg in rest:
        if arg == "--":
            break
        if arg.startswith("--"):
            flag = arg.split("=", 1)[0]
            if flag in _BRANCH_CHANGING_LONG:
                return False
            listing = listing or flag in _BRANCH_LISTING
        elif arg.startswith("-") and len(arg) > 1:
            if any(ch in _BRANCH_CHANGING_SHORT for ch in arg[1:]):
                return False
            listing = listing or "l" in arg[1:]
    return listing


def _git_reason(args: list[str], work_dir: str, main_project_path: str) -> str | None:
    """Why this git command is refused, or None."""
    subcommand = ""
    rest: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        if subcommand:
            rest.append(arg)
        elif arg in ("-c", "--config-env", "--namespace"):
            index += 2              # its value is not the subcommand
            continue
        for flag in _ELSEWHERE_FLAGS:
            if arg == flag and index + 1 < len(args):
                where = args[index + 1]
                index += 1
                if not within(work_dir, where):
                    return (
                        f"blocked by eng-crew: this git command is pointed at "
                        f"{where}, another checkout. A run works only in its own "
                        f"worktree ({work_dir})."
                    )
            elif flag.endswith("=") and arg.startswith(flag):
                if not within(work_dir, arg.split("=", 1)[1]):
                    return (
                        f"blocked by eng-crew: this git command is pointed at "
                        f"another checkout ({arg}). A run works only in its own "
                        f"worktree ({work_dir})."
                    )
        if not arg.startswith("-") and not subcommand:
            subcommand = arg.lower()
        index += 1

    if subcommand == "push":
        return (
            "blocked by eng-crew: a run must not push. Its work is reviewed as a "
            "branch in this worktree; a person decides what is pushed."
        )

    if main_project_path and not within(work_dir, main_project_path):
        for arg in args:
            if arg.startswith("-"):
                continue
            if os.path.isabs(arg) and within(main_project_path, arg):
                return (
                    f"blocked by eng-crew: {arg} is in the project's main "
                    f"checkout, which a run must not touch. Work in "
                    f"{work_dir} instead."
                )

    if subcommand in _REF_MOVING and not _branch_listing(subcommand, rest):
        for arg in rest:
            if _is_protected(arg):
                return (
                    f"blocked by eng-crew: `git {subcommand}` naming {arg} would "
                    f"move or check out a protected branch. A run commits to its "
                    f"own branch only; merging {arg} *into* this worktree is "
                    f"allowed."
                )
    return None


def _command_reason(command: str, work_dir: str, main_project_path: str) -> str | None:
    """Why this shell command is refused, or None."""
    text = str(command or "")
    for segment in _SEGMENT_SPLIT.split(text):
        tokens = _tokens(segment)
        if not tokens:
            continue
        verb = os.path.basename(tokens[0].replace("\\", "/")).lower()
        verb = verb[:-4] if verb.endswith(".exe") else verb

        if verb in _CD_VERBS and len(tokens) > 1:
            if not within(work_dir, tokens[1]):
                return (
                    f"blocked by eng-crew: this command changes directory to "
                    f"{tokens[1]}, outside the session's working directory "
                    f"({work_dir}). A run works only in its own worktree."
                )
            continue

        env_targets = [t for t in tokens[1:] if is_env_file(t)]
        redirects = [m.group("target") for m in _REDIRECT.finditer(segment)]
        written = [t for t in redirects if is_env_file(t)]
        if verb in _WRITE_VERBS:
            written += env_targets
        if written:
            return (
                f"blocked by eng-crew: this command writes to {written[0]}, a "
                f".env file. Credentials are not a run's to change — put the "
                f"setting in .env.example and say so in your summary instead."
            )

        if verb == "git":
            reason = _git_reason(tokens[1:], work_dir, main_project_path)
            if reason:
                return reason
    return None


#: A `gh` command that merges or approves a pull request, anywhere in the text:
#: behind `env`, a variable, a subshell or a quoted `bash -c`.
_GH_MERGE = re.compile(
    r"\bgh(?:\.exe)?[\"']?\s[^;&|\n]*?(?:"
    r"\bpr\b[^;&|\n]*\bmerge\b"
    r"|\bpr\b[^;&|\n]*\breview\b[^;&|\n]*\s(?:--approve\b|-[a-z]*a[a-z]*\b)"
    r"|\bapi\b.*?(?:/merges?\b|mergepullrequest|enablepullrequestautomerge))",
    re.IGNORECASE | re.DOTALL)

#: eng-crew's own commands that only a person starts (eng_crew.shared_review).
_PERSON_COMMAND = re.compile(
    r"eng[-_]crew\b[^;&|\n]*\bpr-(?:merge|check|changes)\b", re.IGNORECASE)

#: And only a person writes a lesson (eng_crew.lessons).
_LESSON_COMMAND = re.compile(
    r"eng[-_]crew\b[^;&|\n]*\s+lesson\s+[\"']?\d", re.IGNORECASE)

#: Taking away the variable that marks an agent session (:func:`in_agent_session`).
#: Without it eng-crew would also open the live tracker.
_MARKER_REMOVED = re.compile(
    r"(?:-u|--unset)[\s=]*[\"']?ENG_CREW_DATA_DIR\b"
    r"|\b(?:unset|unsetenv|delenv|pop|del|remove-item|ri|rm|clear-item)\b"
    r"[^;&|\n]*\bENG_CREW_DATA_DIR\b"
    r"|\bENG_CREW_DATA_DIR\s*=\s*(?:\"\"|''|\$null\b)?(?=[\s;&|)\"']|$)"
    r"|\benv\s+(?:-\S+\s+)*(?:-i|--ignore-environment|-)\s[^;&|\n]*eng[-_]crew",
    re.IGNORECASE)


def _person_only_reason(command: str, *, shared: bool) -> str | None:
    """Why a command that only a person may start is refused, or None.

    Merging, approving and checking a pull request are a person's acts. The
    text is searched whole, so a mention in a quoted string is refused too: a
    refusal costs the agent a rewording, a merge cannot be taken back.
    """
    if _PERSON_COMMAND.search(command) or (shared and _GH_MERGE.search(command)):
        return (
            "blocked by eng-crew: only a person can check, approve or merge a pull "
            "request of a shared project. Ask the person to run `eng-crew "
            "pr-check` and `eng-crew pr-merge`."
        )
    if _LESSON_COMMAND.search(command):
        return ("blocked by eng-crew: only a person writes a lesson. Say in your "
                "summary what the team must learn.")
    if _MARKER_REMOVED.search(command):
        return (
            f"blocked by eng-crew: a session must keep {DATA_DIR_VAR}. It points "
            f"eng-crew at a scratch data directory, not at the live one."
        )
    return None


#: A character that continues a path name: `.eng-crew` is not `.eng-crew-x`.
_NAME_CHAR = re.compile(r"[\w.\-]")

#: The path-like words of a command line, for reading a relative path.
_PATH_WORD = re.compile(r"[^\s'\"`=;&|(),<>]+")


def _canon(text: str) -> str:
    """A command or path spelled one way for a substring search: forward
    slashes, no doubled ones, and lower case where the file system ignores it."""
    out = re.sub(r"/{2,}", "/", str(text).replace("\\", "/"))
    return out.lower() if os.path.normcase("A") == "a" else out


def _spellings(path: str) -> set[str]:
    """The ways a command can write ``path``: as is, resolved, the Git Bash
    form (``/c/...``) and relative to the home directory (``~/...``)."""
    home = _canon(os.path.expanduser("~")).rstrip("/")
    found: set[str] = set()
    for variant in {os.path.abspath(path), os.path.realpath(path)}:
        spelled = _canon(variant).rstrip("/")
        found.add(spelled)
        if len(spelled) > 1 and spelled[1] == ":":
            found.add("/" + spelled[0] + spelled[2:])
        if home and spelled.startswith(home + "/"):
            rest = spelled[len(home):]
            found.update(_canon(prefix + rest) for prefix in
                         ("~", "$HOME", "${HOME}", "$env:USERPROFILE", "%USERPROFILE%"))
    return {s for s in found if s}


def _live_reason(named: str, session: dict[str, Any]) -> str:
    live = (session.get("live_data") or [named])[0]
    scratch = session.get("scratch_data_dir") or "its own scratch directory"
    return (
        f"blocked by eng-crew: this call names {named}, in eng-crew's live data "
        f"directory ({live}) — the tracker (tracking.db) that people are using. "
        f"A build must not read or change it. This session's own data directory "
        f"is {scratch} (ENG_CREW_DATA_DIR); eng-crew run from here, and its "
        f"tests, already use that."
    )


def _live_hit(session: dict[str, Any], work_dir: str) -> tuple[list[str], list[str]]:
    """The live paths a call must not name, and the paths inside them it may."""
    live = [str(p) for p in session.get("live_data") or [] if p]
    allowed = [str(session["scratch_data_dir"])] if session.get("scratch_data_dir") else []
    # A session working *inside* the data directory may still name its own files.
    if work_dir and any(within(p, work_dir) for p in live):
        allowed.append(work_dir)
    return live, allowed


def _path_names_live(path: str, session: dict[str, Any], work_dir: str) -> str | None:
    """The live path ``path`` points into, or None."""
    live, allowed = _live_hit(session, work_dir)
    if not live or not path:
        return None
    try:
        expanded = os.path.expandvars(os.path.expanduser(path))
        target = expanded if os.path.isabs(expanded) else os.path.join(work_dir or ".", expanded)
        if any(within(a, target) for a in allowed):
            return None
        return next((p for p in live if within(p, target)), None)
    except (OSError, ValueError):
        return None


def _command_names_live(command: str, session: dict[str, Any], work_dir: str) -> str | None:
    """The live path a shell command names, written out or relatively, or None."""
    live, allowed = _live_hit(session, work_dir)
    if not live:
        return None
    text = _canon(command)
    allowed_spellings = {s for a in allowed for s in _spellings(a)}
    for path in live:
        for spelled in _spellings(path):
            for match in re.finditer(re.escape(spelled), text):
                following = text[match.end():match.end() + 1]
                if following and _NAME_CHAR.match(following):
                    continue
                if any(text.startswith(a, match.start()) for a in allowed_spellings):
                    continue
                return path
    # A relative path: read against the working directory and every directory
    # the command changes into on the way.
    bases = [work_dir or "."]
    for segment in _SEGMENT_SPLIT.split(command):
        words = _tokens(segment)
        if len(words) > 1 and words[0].lower() in _CD_VERBS:
            bases.append(os.path.join(bases[-1], words[1]))
    for word in _PATH_WORD.findall(command):
        if word.startswith("-") or not re.search(r"[/\\~$%]", word):
            continue
        for base in bases:
            hit = _path_names_live(word, session, base)
            if hit:
                return hit
    return None


def guard_decision(
    payload: dict[str, Any], session: dict[str, Any] | None = None
) -> str | None:
    """The reason to refuse this tool call, or None to let it through.

    ``payload`` is the PreToolUse hook input; ``session`` is what eng-crew
    recorded about the session it launched (its working directory, the
    project's main checkout). The session's own ``work_dir`` is preferred over
    the payload's ``cwd``, which the agent can change.
    """
    session = session or {}
    tool = str(payload.get("tool_name") or "")
    tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        return None
    work_dir = str(session.get("work_dir") or payload.get("cwd") or "")
    main_project_path = str(session.get("main_project_path") or "")

    # The live tracker first: when eng-crew builds itself in its own checkout,
    # the live data directory is inside the working directory.
    for key in ("file_path", "notebook_path", "path"):
        named = str(tool_input.get(key) or "")
        if named and _path_names_live(named, session, work_dir):
            return _live_reason(named, session)
    if tool in _SHELL_TOOLS:
        live = _command_names_live(str(tool_input.get("command") or ""), session, work_dir)
        if live:
            return _live_reason(live, session)

    if tool in _WRITING_TOOLS:
        path = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
        if not path:
            return None
        if is_env_file(path):
            return (
                f"blocked by eng-crew: {path} is a .env file. Credentials are not "
                f"a run's to change — put the setting in .env.example and say so "
                f"in your summary instead."
            )
        if not within(work_dir, path):
            return (
                f"blocked by eng-crew: {path} is outside the session's working "
                f"directory ({work_dir}). A run changes only its own worktree, so "
                f"its work can be reviewed as one branch."
            )
        return None

    if tool in _SHELL_TOOLS:
        command = str(tool_input.get("command") or "")
        reason = None
        if not session.get("person_asks"):
            reason = _person_only_reason(command, shared=bool(session.get("shared")))
        elif session.get("shared") and _GH_MERGE.search(command):
            # The Console asks a person each time, but only eng-crew's own merge
            # applies the rules.
            reason = ("blocked by eng-crew: merge or approve a pull request of a shared "
                      "project with `eng-crew pr-check` and `eng-crew pr-merge`.")
        if reason:
            return reason
        return _command_reason(command, work_dir, main_project_path)

    return None


# --- what the compaction hook puts back ---------------------------------

def ticket_brief(task: str, base_branch: str | None = None) -> dict[str, str] | None:
    """The ticket behind a task string, as the compaction hook needs it.

    None when the task carries no acceptance criteria — that is a bare task,
    not a ticket, and a session running one is left exactly as it was.
    """
    text = str(task or "")
    heading = "acceptance criteria:"
    index = text.lower().rfind(heading)
    if index == -1:
        return None
    criteria = text[index + len(heading):].strip()
    if not criteria:
        return None
    title = next((line.strip() for line in text.splitlines() if line.strip()), "")
    return {
        "title": title,
        "criteria": criteria,
        "base_branch": str(base_branch or "").strip(),
    }


def compact_context(session: dict[str, Any] | None) -> str:
    """The text added back to the context after a compaction, or ''.

    A compaction is where an agent loses the one thing it must not lose: what
    it was asked to build and when that is done. This restates it.
    """
    ticket = (session or {}).get("ticket") or {}
    if not isinstance(ticket, dict) or not ticket.get("criteria"):
        return ""
    lines = [
        "The context was just compacted. This is the work in progress — it has "
        "not changed, and it is still what you are being judged on.",
        "",
        f"Ticket: {ticket.get('title') or '(untitled)'}",
        "",
        "Acceptance criteria:",
        str(ticket["criteria"]).strip(),
    ]
    base = str(ticket.get("base_branch") or "").strip()
    if base:
        lines += ["", f"This run is based on {base}; its diff is measured against it."]
    return "\n".join(lines)


# --- the parent side: the settings file every session is given ----------

#: Where the settings and session files are written. Named per-content, so the
#: same session shape reuses one pair of files instead of growing a directory.
SESSIONS_DIRNAME = "agent-sessions"


def _sessions_dir() -> Path:
    from . import config  # read live: a test (or ENG_CREW_DATA_DIR) re-points it

    path = Path(config.DATA_DIR) / SESSIONS_DIRNAME
    path.mkdir(parents=True, exist_ok=True)
    return path


#: Where each session's scratch data directory is made: the system temp
#: directory, so it is never inside the live data directory it stands in for.
SCRATCH_DIRNAME = "eng-crew-scratch"

#: The variables that say where eng-crew keeps its data and reads its `.env`.
DATA_DIR_VAR = "ENG_CREW_DATA_DIR"
HOME_VAR = "ENG_CREW_HOME"


def scratch_data_dir(work_dir: str) -> Path:
    """The data directory a session in ``work_dir`` runs with: one per working
    directory, which is one per run, since every run has its own worktree."""
    resolved = os.path.normcase(str(Path(work_dir or ".").expanduser().resolve()))
    key = hashlib.sha1(resolved.encode("utf-8")).hexdigest()[:12]
    return Path(tempfile.gettempdir()) / SCRATCH_DIRNAME / f"run-{key}"


def session_env(work_dir: str) -> dict[str, str]:
    """What a session's environment must say so that eng-crew run from inside
    it — a builder's command, the project's tests when the project is eng-crew
    — opens a scratch tracker rather than the live one. Set even when the
    directory cannot be made: eng-crew makes it itself on first use."""
    scratch = scratch_data_dir(work_dir)
    home = scratch / "home"
    try:
        home.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"[hooks] could not make the scratch data directory {scratch}: {exc}",
              file=sys.stderr)
    return {DATA_DIR_VAR: str(scratch), HOME_VAR: str(home)}


def in_agent_session() -> bool:
    """Whether this process runs inside an agent session or the verification
    gate: each has a scratch data directory (:func:`session_env`). What only a
    person may start (:mod:`eng_crew.shared_review`) is refused there."""
    data_dir = os.environ.get(DATA_DIR_VAR) or ""
    return bool(data_dir) and Path(data_dir).parent.name == SCRATCH_DIRNAME


def live_data_paths() -> list[str]:
    """eng-crew's live data directory and tracker, the first one first."""
    from . import config  # read live: a test (or ENG_CREW_DATA_DIR) re-points it

    data_dir = Path(config.DATA_DIR).expanduser().resolve()
    paths = [str(data_dir), str(data_dir / "tracking.db")]
    db = str(Path(config.DB_PATH).expanduser().resolve())
    return paths if db in paths else [*paths, db]


def _fingerprint(document: dict[str, Any]) -> str:
    blob = json.dumps(document, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha1(blob).hexdigest()[:12]


def write_session(session: dict[str, Any]) -> Path:
    """Record what the hooks need to know about this session; return the file.

    It is eng-crew's own data directory, never the target project: a run must
    not leave files in somebody's repository.
    """
    path = _sessions_dir() / f"session-{_fingerprint(session)}.json"
    path.write_text(json.dumps(session, indent=2, default=str), encoding="utf-8")
    return path


def _hook_command(subcommand: str, session_path: Path) -> str:
    """One hook command line. Runs this file with the interpreter eng-crew is
    running under — no shell, no bash-only syntax, so it works on Windows."""
    return (
        f'"{sys.executable}" "{HOOK_SCRIPT}" {subcommand} '
        f'--session "{session_path}"'
    )


def settings_document(
    session_path: Path, *, with_compact: bool
) -> dict[str, Any]:
    """eng-crew's settings document: its hooks and nothing else. A session kept
    apart for a shared project gets :func:`isolation_settings` beside them."""
    registered: dict[str, list[dict[str, Any]]] = {
        "PreToolUse": [{
            "matcher": "*",
            "hooks": [{"type": "command", "command": _hook_command(GUARD_COMMAND, session_path)}],
        }],
    }
    if with_compact:
        registered["SessionStart"] = [{
            "matcher": COMPACT_MATCHER,
            "hooks": [{"type": "command", "command": _hook_command(COMPACT_COMMAND, session_path)}],
        }]
    return {"hooks": registered}


# --- shared projects -------------------------------------------------------
#
# A session of a shared project (tracker.is_shared_project) must not be handed
# what belongs to this computer rather than to that project. The CLI loads
# CLAUDE.md from every folder above the one it runs in — the user's own
# ~/.claude/CLAUDE.md among them, even with project settings only — and its auto
# memory.

#: Isolation levels: files outside the project's own checkout, or all of them.
ISOLATE_OUTSIDE = "outside"
ISOLATE_ALL = "all"

#: What a CLAUDE.md can be called, relative to the folder it speaks for.
_INSTRUCTION_FILES = ("CLAUDE.md", "CLAUDE.local.md", ".claude/CLAUDE.md",
                      ".claude/rules/**")


def _checkout_root(path: Path) -> Path:
    for folder in (path, *path.parents):
        if (folder / ".git").exists():
            return folder
    return path


def _main_checkout(root: Path) -> Path | None:
    """The checkout a linked worktree belongs to, or None if it is not one."""
    try:
        text = (root / ".git").read_text(encoding="utf-8").strip()
    except OSError:
        return None  # a .git directory, or none: not a linked worktree
    if not text.startswith("gitdir:"):
        return None
    gitdir = Path(text.removeprefix("gitdir:").strip())
    if not gitdir.is_absolute():
        gitdir = (root / gitdir).resolve()
    # <main>/.git/worktrees/<name>
    return gitdir.parents[2] if gitdir.parent.name == "worktrees" else None


def isolation(
    work_dir: str,
    main_project_path: str | None = None,
    *,
    unattached: bool = False,
) -> str:
    """How far this session is kept apart: "" (not at all), or a level.

    ``unattached`` is a session with no project folder of its own — no working
    directory given, or a sandboxed judgement. It runs wherever eng-crew was
    started and nothing says whose work it reads, so while any project is shared
    it is handed no instruction files at all.
    """
    from . import tracker

    if not tracker.has_shared_projects():
        return ""
    if unattached:
        return ISOLATE_ALL
    folder = Path(work_dir or ".").expanduser().resolve()
    paths = [main_project_path, folder, _main_checkout(_checkout_root(folder))]
    if any(p and tracker.is_shared_project(p) for p in paths):
        return ISOLATE_OUTSIDE
    return ""


def _glob_literal(path: Path) -> str:
    return re.sub(r"([\[\]{}*?])", r"\\\1", path.as_posix().rstrip("/"))


def isolation_settings(work_dir: str, level: str) -> dict[str, Any]:
    """The settings that keep a session apart at ``level``."""
    if level == ISOLATE_ALL:
        excludes = [f"**/{name}" for name in _INSTRUCTION_FILES]
    else:
        folder = Path(work_dir or ".").expanduser()
        folders: list[Path] = []
        # As given and with links followed: the CLI may see either spelling.
        for path in (folder.absolute(), folder.resolve()):
            root = _checkout_root(path)
            folders += root.parents
            if Path.home() != root:
                folders.append(Path.home())
        excludes = [f"{_glob_literal(f)}/{name}"
                    for f in dict.fromkeys(folders) for name in _INSTRUCTION_FILES]
    return {"claudeMdExcludes": excludes, "autoMemoryEnabled": False}


def settings_file(
    work_dir: str,
    *,
    main_project_path: str | None = None,
    ticket: dict[str, str] | None = None,
    level: str = "",
    shared: bool = False,
    person_asks: bool = False,
) -> Path:
    """Write the settings file a session is launched with; return its path."""
    session: dict[str, Any] = {
        "work_dir": str(Path(work_dir).expanduser().resolve())
    }
    if main_project_path:
        session["main_project_path"] = str(Path(main_project_path).expanduser().resolve())
    if ticket:
        session["ticket"] = ticket
    if shared:
        session["shared"] = True
    if person_asks:
        session["person_asks"] = True
    # What the guard keeps the session away from, and what it uses instead.
    session["live_data"] = live_data_paths()
    session["scratch_data_dir"] = str(scratch_data_dir(session["work_dir"]))
    session_path = write_session(session)
    document = settings_document(session_path, with_compact=bool(ticket))
    if level:
        document.update(isolation_settings(work_dir, level))
    path = _sessions_dir() / f"settings-{_fingerprint(document)}.json"
    path.write_text(json.dumps(document, indent=2), encoding="utf-8")
    return path


def cli_args(
    work_dir: str = ".",
    *,
    main_project_path: str | None = None,
    ticket: dict[str, str] | None = None,
    unattached: bool = False,
    person_asks: bool = False,
) -> list[str]:
    """The flags every agent CLI session carries.

    ``person_asks`` is for the Console alone: a person answers a permission card
    there before each command, so eng-crew's pull request commands may run.

    ``--setting-sources project`` alone is the part that must not be lost, so a
    settings file that cannot be written costs the hooks and nothing else —
    except in a session kept apart for a shared project, which does not start
    without it.
    """
    args = [SETTING_SOURCES_FLAG, PROJECT_ONLY]
    level = isolation(work_dir, main_project_path, unattached=unattached)
    try:
        args += [SETTINGS_FLAG, str(settings_file(
            work_dir, main_project_path=main_project_path, ticket=ticket,
            level=level, shared=level == ISOLATE_OUTSIDE, person_asks=person_asks))]
    except OSError as exc:
        if level:
            raise
        print(f"[hooks] could not write the session settings file: {exc} — "
              f"the session runs without eng-crew's hooks", file=sys.stderr)
    return args


# --- the hook side: run as a script by the CLI ---------------------------

def _session_from(argv: list[str]) -> dict[str, Any] | None:
    if "--session" not in argv:
        return None
    path = argv[argv.index("--session") + 1]
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, IndexError) as exc:
        print(f"[hooks] cannot read the session file {path!r}: {exc}", file=sys.stderr)
        return None


def _read_payload(stdin_payload: str | None) -> dict[str, Any]:
    text = stdin_payload if stdin_payload is not None else sys.stdin.read()
    data: object = json.loads(text or "{}")
    return data if isinstance(data, dict) else {}


def main(argv: list[str] | None = None, stdin_payload: str | None = None) -> int:
    """Run one hook. ``argv[0]`` is the subcommand.

    The guard fails closed: anything it cannot decide — unreadable input, a bug
    in the guard itself — blocks the call rather than waving it through. The
    compaction hook fails open: a reminder that did not arrive must not stop a
    session.
    """
    argv = list(argv if argv is not None else sys.argv[1:])
    subcommand = argv[0] if argv else ""
    session = _session_from(argv)

    if subcommand == GUARD_COMMAND:
        try:
            reason = guard_decision(_read_payload(stdin_payload), session)
        except Exception as exc:
            print(f"[hooks] the safety guard could not decide: {exc} — "
                  f"refusing the call", file=sys.stderr)
            return BLOCK_EXIT_CODE
        if reason:
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }}))
        return 0

    if subcommand == COMPACT_COMMAND:
        try:
            text = compact_context(session)
        except Exception as exc:
            print(f"[hooks] the compaction hook failed: {exc} — the session "
                  f"continues without the ticket reminder", file=sys.stderr)
            return 0
        if text:
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": text,
            }}))
        return 0

    print(f"[hooks] unknown hook {subcommand!r}", file=sys.stderr)
    return 0


if __name__ == "__main__":  # pragma: no cover - the CLI runs this as a script
    sys.exit(main())
