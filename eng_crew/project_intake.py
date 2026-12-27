"""A new project from a brief — what the MCP tool `new_project` does.

The calling Claude does the interview. This takes the answers and:

  1. prepares the folder — a CLAUDE.md written from the brief and, unless the
     folder is already under git, a repository with an initial commit;
  2. registers the project;
  3. starts the planner in a process of its own, so the caller gets an answer at
     once and the plan outlives the MCP server that asked for it.

The planner is :mod:`eng_crew.planning`, unchanged: its tickets land in
``backlog``. Nothing here approves a ticket or starts a build.

Two rules hold for a folder that already has something in it: no existing file is
changed, and an existing repository gets no commit.

Every git call closes stdin and captures its output: under the stdio MCP server
those two pipes carry the protocol.

``python -m eng_crew.project_intake <plan_id>`` is the planner process.
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

from . import config as _config
from . import dispatch, planning, tracker

#: What the brief cannot do without, and the question that gets it.
REQUIRED_QUESTIONS = {
    "name": "What is the name of the project?",
    "project_path": "Which folder holds the project? Give an absolute path.",
    "goal": "What is the goal of the project? What must the finished product do?",
}
#: Worth asking, never a reason to stop.
OPTIONAL_QUESTIONS = {
    "users": "Who uses it?",
    "tech_stack": "Which tech stack must it use?",
    "constraints": "Which constraints apply (budget, hosting, deadline, rules)?",
}

_SECTIONS = (("goal", "Goal"), ("users", "Users"), ("tech_stack", "Tech stack"),
             ("constraints", "Constraints"))

#: Kept out of an initial commit of a folder that already holds files. Written to
#: .git/info/exclude, which is local to the repository and changes no file of
#: the project's.
_NEVER_COMMITTED = (
    ".env", ".env.*", "!.env.example", "!.env.sample", "!.env.template",
    "*.pem", "*.key", "id_rsa*", "id_ed25519*", "credentials.json",
    "node_modules/", ".venv/", "venv/", "__pycache__/",
)

#: A fresh machine has no git identity, and the initial commit still has to work.
_FALLBACK_IDENTITY = {"user.name": "eng-crew", "user.email": "eng-crew@localhost"}

_GIT_TIMEOUT_SECONDS = 120

# Two calls at once must not both find "no plan yet" and buy the plan twice.
_lock = threading.Lock()


class IntakeError(Exception):
    """The request cannot be carried out; the message says why."""


@dataclass(frozen=True)
class Brief:
    name: str = ""
    project_path: str = ""
    goal: str = ""
    users: str = ""
    tech_stack: str = ""
    constraints: str = ""

    @classmethod
    def of(cls, **values: Any) -> Brief:
        return cls(**{f.name: str(values.get(f.name) or "").strip() for f in fields(cls)})

    def missing(self) -> list[str]:
        return [key for key in REQUIRED_QUESTIONS if not getattr(self, key)]

    def claude_md(self) -> str:
        parts = [f"# {self.name}"]
        parts += [f"## {title}\n\n{getattr(self, key)}"
                  for key, title in _SECTIONS if getattr(self, key)]
        return "\n\n".join(parts) + "\n"

    def planning_goal(self) -> str:
        lines = [f"Project: {self.name}"]
        lines += [f"{title}: {getattr(self, key)}"
                  for key, title in _SECTIONS if getattr(self, key)]
        return "\n".join(lines)


@dataclass
class Folder:
    """What preparing the folder did."""
    created: bool = False
    #: "new" (we made the repository), "existing", or "parent" (the folder has
    #: files and belongs to a repository further up).
    git: str = "existing"
    had_files: bool = False
    claude_md_written: bool = False
    #: git has no user.name / user.email, which a later build will need.
    no_identity: bool = False


@dataclass
class Intake:
    """What a call did. ``folder`` is None when nothing was touched."""
    project_id: int
    path: str
    #: "started", "not_started" (it could not be launched), "running" (already),
    #: or "planned" (already).
    planning: str
    folder: Folder | None = None
    registered: bool = False
    log_path: str = ""
    error: str = ""


# ── The folder ────────────────────────────────────────────────────────────────


def resolve_path(text: str) -> Path:
    """The project folder a path names, or :class:`IntakeError`. Creates nothing."""
    expanded = Path(os.path.expanduser(text))
    if not expanded.is_absolute():
        raise IntakeError(
            f"'{text}' is a relative path. Give the absolute path of the project folder."
        )
    path = expanded.resolve()
    home = Path.home().resolve()
    if path.parent == path or path == home or path in home.parents:
        raise IntakeError(
            f"'{path}' is a drive root or holds your home folder. Give the project a "
            f"folder of its own."
        )
    if path.exists() and not path.is_dir():
        raise IntakeError(f"'{path}' is a file, not a folder.")
    return path


def _run_git(path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    # A caller started from a git hook would otherwise point these at its own repo.
    env = {k: v for k, v in os.environ.items()
           if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", *args], cwd=path, env=env, stdin=subprocess.DEVNULL,
        capture_output=True, encoding="utf-8", errors="replace",
        timeout=_GIT_TIMEOUT_SECONDS,
    )


def _git(path: Path, *args: str) -> str:
    result = _run_git(path, *args)
    if result.returncode != 0:
        raise IntakeError(f"git failed: {(result.stderr or result.stdout).strip()}")
    return result.stdout.strip()


def _missing_identity(path: Path) -> list[str]:
    return [key for key in _FALLBACK_IDENTITY
            if _run_git(path, "config", key).returncode != 0]


def _remove_git_dir(git_dir: Path) -> None:
    def make_writable(func: Callable[[str], Any], target: str, _exc: Any) -> None:
        os.chmod(target, stat.S_IWRITE)  # Windows: git's objects are read-only
        func(target)

    shutil.rmtree(git_dir, onerror=make_writable)


def _start_repository(path: Path) -> None:
    """`git init` and the initial commit. A half-made repository is removed, or
    the next call would take it for the user's own and never commit."""
    _git(path, "init")
    try:
        exclude = path / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with open(exclude, "a", encoding="utf-8") as out:
            out.write("\n" + "\n".join(_NEVER_COMMITTED) + "\n")
        _git(path, "add", "-A")
        identity: list[str] = []
        for key in _missing_identity(path):
            identity += ["-c", f"{key}={_FALLBACK_IDENTITY[key]}"]
        # No signing prompt and no global hook: nobody is there to answer either.
        _git(path, *identity, "-c", "commit.gpgsign=false", "commit",
             "--no-verify", "--allow-empty", "-m", "Initial commit")
    except BaseException:
        _remove_git_dir(path / ".git")
        raise


def prepare_folder(path: Path, brief: Brief) -> Folder:
    if shutil.which("git") is None:
        raise IntakeError("git is not installed or not on PATH.")
    folder = Folder(created=not path.exists())
    path.mkdir(parents=True, exist_ok=True)
    folder.had_files = any(path.iterdir())

    if (path / ".git").exists():
        folder.git = "existing"
    elif folder.had_files and _run_git(path, "rev-parse", "--git-dir").returncode == 0:
        folder.git = "parent"
    else:
        folder.git = "new"

    try:
        # "x": an existing CLAUDE.md is the user's, and stays as it is.
        with open(path / "CLAUDE.md", "x", encoding="utf-8") as out:
            out.write(brief.claude_md())
        folder.claude_md_written = True
    except FileExistsError:
        pass

    if folder.git == "new":
        _start_repository(path)
    folder.no_identity = bool(_missing_identity(path))
    return folder


# ── Registration and planning ─────────────────────────────────────────────────


def _register(path: Path, brief: Brief) -> int:
    branch = _run_git(path, "symbolic-ref", "--short", "HEAD")
    return tracker.add_project(
        name=brief.name,
        project_path=str(path),
        claude_md_path=str(path / "CLAUDE.md"),
        default_branch=(branch.stdout.strip() if branch.returncode == 0 else "") or "main",
        tech_stack=[t.strip() for t in re.split(r"[,\n]", brief.tech_stack) if t.strip()],
        description=brief.goal,
    )


def start_planner(plan_id: int, *, env: dict[str, str] | None = None,
                  python_exe: str | None = None) -> str:
    """Run the planner for a plan in a process of its own. Returns its log file."""
    log_file = _config.DATA_DIR / "logs" / f"plan_{plan_id}_{int(time.time())}.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    cmd = [python_exe or dispatch._python_exe(), "-u", "-m", "eng_crew.project_intake",
           str(plan_id)]
    windows = sys.platform == "win32"
    with open(log_file, "w") as log:
        subprocess.Popen(
            cmd,
            cwd=str(dispatch._ROOT),
            env={**(env or os.environ), "PYTHONIOENCODING": "utf-8"},
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if windows else 0,
            start_new_session=not windows,
        )
    return str(log_file)


def create(brief: Brief, *, env: dict[str, str] | None = None,
           python_exe: str | None = None) -> Intake:
    """Prepare, register and start planning. The brief must be complete.

    A project that is being planned, or already has been, is left entirely
    alone: a second call buys nothing.
    """
    path = resolve_path(brief.project_path)
    with _lock:
        project = tracker.get_project_by_path(str(path))
        if project:
            state, _ = planning.plan_state(project["id"])
            if state == "running" or planning.has_planned_tickets(project["id"]):
                return Intake(project["id"], str(path),
                              "running" if state == "running" else "planned")

        folder = prepare_folder(path, brief)
        registered = project is None
        project_id = _register(path, brief) if project is None else int(project["id"])

        intake = Intake(project_id, str(path), "started", folder, registered)
        plan_id = tracker.create_project_plan(project_id, brief.planning_goal())
        try:
            intake.log_path = start_planner(plan_id, env=env, python_exe=python_exe)
        except Exception as exc:
            intake.planning = "not_started"
            intake.error = f"the planner did not start: {exc}"
            planning.record_failure(plan_id, intake.error)
    return intake


# ── The planner process ───────────────────────────────────────────────────────


def run_plan(plan_id: int) -> int:
    """Plan one recorded plan. Returns the process exit code."""
    plan = tracker.get_project_plan(plan_id)
    project = tracker.get_project(plan["project_id"]) if plan else None
    if not plan or not project:
        print(f"[intake] no plan {plan_id} to run", file=sys.stderr)
        return 1
    try:
        from .run import run_project

        run_project(
            goal=plan["goal"],
            project_id=project["id"],
            project_path=project["project_path"],
            claude_md_path=project.get("claude_md_path") or "",
            plan_id=plan_id,
        )
    except BaseException as exc:
        # planning.plan_project records its own failures; this covers what
        # stops the process before it gets there (settings, an import, Ctrl+C).
        current = tracker.get_project_plan(plan_id) or {}
        if not current.get("review_result"):
            planning.record_failure(plan_id, str(exc) or type(exc).__name__)
        print(f"[intake] planning failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    _config.load_env_into_environ()
    sys.exit(run_plan(int(sys.argv[1])))
