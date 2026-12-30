"""``eng-crew doctor``: what stops eng-crew from working on this computer.

One :class:`Check` for each part of the setup, with the fix for each one that
does not pass. It is read-only: it writes no file, calls no model and shows no
secret value.

It must not import a module that opens the tracker (``tracker``, ``tickets``,
``github_sync``, ``review`` …): that import creates and migrates the database.
The registered projects are read from a temporary copy of it.

Of the CLIs it asks only for their help text and their sign-in state. A Claude
Code too old to have ``auth status`` would read those words as a prompt, so the
help text is asked for first.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from . import config, github_remote, skill_install, stacks

PASS, WARN, FAIL = "PASS", "WARN", "FAIL"
PORT_FREE, PORT_OURS, PORT_TAKEN = "free", "ours", "taken"

_MIN_PYTHON = (3, 11)
_DASHBOARD_TITLE = "eng-crew Dashboard"     # eng_crew/dashboard/app.py
_CLIS = ("claude_cli", "gemini_cli")
_PROVIDERS = (*_CLIS, *config.API_KEY_VARS, "ollama")
_SECRET_NAME = re.compile(
    r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|WEBHOOK|CREDENTIAL|PRIVATE|DSN|COOKIE|SIGNATURE",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Check:
    status: str
    subject: str
    detail: str
    fix: str = ""

    def line(self) -> str:
        text = f"{self.status}  {self.subject}: {self.detail}."
        return f"{text} Fix: {self.fix}" if self.fix else text


def _passed(subject: str, detail: str) -> Check:
    return Check(PASS, subject, detail)


def _warn(subject: str, detail: str, fix: str) -> Check:
    return Check(WARN, subject, detail, fix)


def _fail(subject: str, detail: str, fix: str) -> Check:
    return Check(FAIL, subject, detail, fix)


# ── The outside world. The tests replace these. ──────────────────────────────

_which = shutil.which
_run = github_remote.run
_gh = github_remote.gh


def _is_windows() -> bool:
    return sys.platform == "win32"


def _python_version() -> tuple[int, ...]:
    return tuple(sys.version_info[:3])


def _has_package(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def probe_port(host: str, port: int) -> str:
    """Whether the dashboard's port is free, holds eng-crew, or holds another program."""
    host = "127.0.0.1" if host in ("", "0.0.0.0", "::") else host
    try:
        socket.create_connection((host, port), timeout=1).close()
    except OSError:
        try:
            with socket.socket() as sock:       # nothing answers: can it be taken?
                sock.bind((host, port))
        except (OSError, OverflowError):
            return PORT_TAKEN
        return PORT_FREE
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://{host}:{port}/openapi.json", timeout=5) as reply:
            title = json.load(reply)["info"]["title"]
    except Exception:
        return PORT_TAKEN
    return PORT_OURS if title == _DASHBOARD_TITLE else PORT_TAKEN


_port_state = probe_port


# ── This computer ────────────────────────────────────────────────────────────

def _python() -> Check:
    version = _python_version()
    text = ".".join(str(part) for part in version)
    if version[:2] >= _MIN_PYTHON:
        return _passed("Python", text)
    return _fail("Python", f"{text} is too old",
                 "install Python 3.11 or newer from https://www.python.org/downloads/ "
                 "and make the virtual environment again")


def _git_checks(folder: Path) -> list[Check]:
    git = _which("git")
    if not git:
        return [_fail("git", "not found",
                      "install git from https://git-scm.com/downloads and open a new terminal")]
    version = (_run([git, "--version"]).stdout or "").strip().removeprefix("git version ")
    checks = [_passed("git", version or "installed")]
    missing = [
        key for key, variable in (("user.name", "GIT_AUTHOR_NAME"),
                                  ("user.email", "GIT_AUTHOR_EMAIL"))
        if not os.environ.get(variable)
        and not (_run([git, "config", "--get", key], cwd=folder).stdout or "").strip()
    ]
    if not missing:
        return [*checks, _passed("git identity", "user.name and user.email are set")]
    unset = f"{' and '.join(missing)} not set"
    fix = ('run `git config --global user.name "Your Name"` and '
           '`git config --global user.email "you@example.com"`')
    # Git can work an identity out from the system account; then commits still work.
    if _run([git, "var", "GIT_AUTHOR_IDENT"], cwd=folder).returncode == 0:
        return [*checks, _warn("git identity", f"{unset}, so git guesses from the system "
                                               "account", fix)]
    return [*checks, _fail("git identity", f"{unset}, so eng-crew cannot commit", fix)]


def _claude() -> Check:
    subject = "Claude Code CLI"
    install = ("in PowerShell run `irm https://claude.ai/install.ps1 | iex`" if _is_windows()
               else "run `curl -fsSL https://claude.ai/install.sh | bash`")
    # eng-crew starts `claude` with no shell, which on Windows finds only an .exe.
    exe = _which("claude.exe") if _is_windows() else _which("claude")
    if not exe:
        wrapper = _is_windows() and _which("claude")
        detail = ("only a script wrapper is on PATH, which eng-crew cannot start" if wrapper
                  else "not found")
        return _fail(subject, detail, f"{install}, open a new terminal, then run "
                                      "`claude auth login`")

    # The environment a build's session has (providers/claude_cli._cli_env).
    env = {k: v for k, v in os.environ.items()
           if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
    env["DISABLE_AUTOUPDATER"] = "1"
    where = Path(tempfile.gettempdir())
    described = _run([exe, "auth", "status", "--help"], cwd=where, env=env)
    if "claude auth status" not in (described.stdout or ""):
        return _warn(subject, "installed, but this version cannot report its sign-in",
                     "run `claude update`, then `eng-crew doctor` again")
    state = _run([exe, "auth", "status"], cwd=where, env=env)
    try:
        signed_out = json.loads(state.stdout).get("loggedIn") is False
    except (ValueError, TypeError, AttributeError):
        signed_out = False
    if state.returncode != 0 or signed_out:
        return _fail(subject, "installed, but not signed in", "run `claude auth login`")
    return _passed(subject, "installed and signed in")


def _gemini() -> Check:
    subject = "Gemini CLI"
    if not _which("gemini"):
        return _fail(subject, "not found", "run `npm install -g @google/gemini-cli`, then "
                                           "run `gemini` and sign in")
    home = Path(os.environ.get("GEMINI_CLI_HOME") or Path.home()) / ".gemini"
    keys = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI",
            "GOOGLE_GENAI_USE_GCA")
    if (any(os.environ.get(k) for k in keys)
            or any((home / f).is_file()
                   for f in ("oauth_creds.json", "gemini-credentials.json"))
            or "GEMINI_API_KEY" in _env_file_values(home / ".env")):
        return _passed(subject, "installed and signed in")
    try:
        chosen = "selectedType" in (home / "settings.json").read_text(encoding="utf-8")
    except OSError:
        chosen = False
    if chosen:      # the login may be in the system keychain, which is not read here
        return _warn(subject, "installed, but the sign-in cannot be confirmed",
                     "run `gemini` once and check that it does not ask you to sign in")
    return _fail(subject, "installed, but not signed in", "run `gemini` and sign in")


def _providers(settings: Any, env_path: Path) -> list[Check]:
    """The CLIs that builds run on, and the keys that the other roles need."""
    builder = settings.get_agent_config("single_agent")["provider"]
    needed = {builder, settings.get_agent_config("simple_executor")["provider"]}
    chosen = settings.provider
    if chosen in _CLIS:
        needed.add(chosen)
    stack = settings.stack if settings.stack in stacks.STACKS else "quality"

    checks: list[Check] = []
    if chosen and chosen not in _PROVIDERS:
        checks.append(_warn("provider", "ENG_CREW_PROVIDER names no provider eng-crew knows",
                            f"set it to claude_cli in {env_path}"))
    elif chosen in _CLIS and chosen != builder:
        other = "fast" if chosen == "gemini_cli" else "quality"
        checks.append(_warn("provider",
                            f"ENG_CREW_PROVIDER is {chosen}, but the {stack} stack builds "
                            f"with {builder}", f"add ENG_CREW_STACK={other} to {env_path}"))
    else:
        checks.append(_passed("provider", f"builds use {builder} with the {stack} stack"))

    claude = _claude()
    if "claude_cli" not in needed and claude.status != PASS:
        claude = replace(claude, status=WARN, detail=claude.detail +
                         " (drafted criteria, Ideate and reviews use it)")
    checks.append(claude)
    if "gemini_cli" in needed:
        checks.append(_gemini())

    roles = [("planning", "architect")]
    if settings.ticket_review_enabled:
        roles.insert(0, ("ticket review", "ticket_reviewer"))
    for label, role in roles:
        provider = settings.get_agent_config(role)["provider"]
        key = config.API_KEY_VARS.get(provider)
        if not key:
            known = provider if provider in _PROVIDERS else "an unknown provider"
            checks.append(_passed(label, f"uses {known}"))
        elif os.environ.get(key) or getattr(settings, key.lower(), ""):
            checks.append(_passed(label, f"uses {provider}, and {key} is set"))
        else:
            checks.append(_warn(
                label, f"uses {provider}, which needs {key}, and it is not set",
                f"add ENG_CREW_{role.upper()}_PROVIDER=claude_cli to {env_path} to use "
                f"your Claude login, or set {key}"))
    return checks


def _mcp() -> Check:
    if _has_package("mcp"):
        return _passed("MCP extra", "installed")
    return _warn("MCP extra", "not installed, so Claude Code cannot use eng-crew's tools",
                 'in your clone of eng-crew run `pip install -e ".[mcp]"`')


def _data_dir(settings: Any) -> Check:
    path = Path(settings.data_dir)
    existing = next((p for p in (path, *path.parents) if p.exists()), None)
    fix = "set ENG_CREW_DATA_DIR to a folder that you can write"
    if existing is None or not existing.is_dir():
        return _fail("data directory", f"{existing or path} is not a folder", fix)
    if not os.access(existing, os.W_OK):
        return _fail("data directory", f"you cannot write {existing}", fix)
    note = "" if existing == path else " (eng-crew makes it at first use)"
    return _passed("data directory", f"{path}{note}")


def _port(settings: Any, env_path: Path) -> Check:
    port = settings.dashboard_port
    state = _port_state(settings.dashboard_host, port)
    if state == PORT_FREE:
        return _passed("dashboard port", f"{port} is free")
    if state == PORT_OURS:
        return _passed("dashboard port", f"the eng-crew dashboard already runs on {port}")
    return _fail("dashboard port", f"another program uses {port}, or the system reserves it",
                 f"set ENG_CREW_DASHBOARD_PORT to a free port, for example "
                 f"ENG_CREW_DASHBOARD_PORT={port + 1}, in {env_path}")


def _env_check(files: list[Path]) -> Check:
    found = [str(p) for p in files if p.is_file()]
    absent = [str(p) for p in files if not p.is_file()]
    detail = f"reads {', '.join(found)}" if found else "no settings file, so defaults apply"
    if absent:
        detail += f" (not found: {', '.join(absent)})"
    if found:
        return _passed(".env files", detail)
    return _warn(".env files", detail,
                 f"copy .env.example from your clone of eng-crew to {files[0]}")


def _skills() -> list[Check]:
    checks = []
    install = "run `eng-crew install-skills`"
    for name, folder, state in skill_install.status():
        subject = f"skill {name}"
        if state == skill_install.CURRENT:
            checks.append(_passed(subject, "installed and current"))
        elif state == skill_install.MISSING:
            checks.append(_warn(subject, "not installed", install))
        elif state == skill_install.OUTDATED:
            checks.append(_warn(subject, "out of date", install))
        else:
            checks.append(_warn(subject, "you changed it, so an update keeps your file",
                                f"to get eng-crew's version, delete {folder} and {install}"))
    return checks


# ── The projects ─────────────────────────────────────────────────────────────

def _key(path: str | Path) -> str:
    """``tracker.project_path_key``, which cannot be imported here."""
    return os.path.normpath(str(path).strip().replace("\\", "/")).replace("\\", "/").lower()


def _registered_projects() -> list[dict[str, Any]]:
    """The tracker's projects, read from a copy so that nothing of it changes."""
    database = Path(config.DB_PATH)
    if not database.is_file():
        return []
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder) / "copy.db"
        for suffix in ("", "-wal"):
            source = Path(f"{database}{suffix}")
            if source.is_file():
                shutil.copyfile(source, f"{copy}{suffix}")
        connection = sqlite3.connect(copy)
        try:
            connection.row_factory = sqlite3.Row
            return [dict(row) for row in connection.execute("SELECT * FROM projects")]
        finally:
            connection.close()


def _said(done: subprocess.CompletedProcess[str], secrets: tuple[str, ...]) -> str:
    """What a failed command said, on one line with no token in it."""
    text = github_remote.redact((done.stderr or done.stdout or "").strip(), secrets)
    return " ".join(text.split())[:200].rstrip(".") or "no reason given"


def _project(path: Path, row: dict[str, Any] | None) -> list[Check]:
    name = path.name or str(path)
    subject = f"project: {name}"
    if not path.is_dir():
        fix = ("give the path of a project folder" if row is None
               else "put the folder back, or remove the project on the dashboard")
        return [_fail(subject, f"no folder {path}", fix)]
    git = _which("git")
    if git and _run([git, "-C", str(path), "rev-parse", "--git-dir"]).returncode != 0:
        return [_fail(subject, "not a git repository",
                      f'run `git init` in "{path}" and make a first commit')]
    if row is None:
        return [_passed(subject, "not registered yet; eng-crew registers it at first use")]
    if not row.get("shared"):
        return [_passed(subject, "not shared")]

    account = str(row.get("github_account") or "")
    checks: list[Check] = []
    login = ""
    wanted = account or "<your-gh-login>"
    if row.get("github_sync"):
        checks.append(_passed(subject, "shared, with the GitHub import on"))
        github, login = _github(path, git, account)
        checks += github
    else:
        checks.append(_warn(subject, "shared, but the GitHub import is off",
                            f'run `eng-crew github-sync "{path}" on --account {wanted}`'))
    if not account:
        checks.append(_warn(
            f"gh account: {name}",
            "none is set, so eng-crew uses whichever gh account is active",
            f'run `eng-crew github-sync "{path}" --account {login or "<your-gh-login>"}`'))
    return checks


def _github(path: Path, git: str | None, account: str) -> tuple[list[Check], str]:
    """A synced project's sign-in, its access to the repository and its default
    branch, and the login that answered."""
    name = path.name
    sign_in, access = f"gh sign-in: {name}", f"GitHub access: {name}"
    branch = f"default branch: {name}"
    if not git:
        return [], ""
    if not _which("gh"):
        return [_fail(sign_in, "the GitHub CLI (gh) is not installed",
                      "install it from https://cli.github.com/, then run `gh auth login`")], ""
    origin = _run([git, "-C", str(path), "remote", "get-url", "origin"])
    repo = github_remote.parse_origin(origin.stdout.strip()) if origin.returncode == 0 else None
    if not repo:
        return [_fail(access, "the project has no `origin` remote on GitHub",
                      f'run `git -C "{path}" remote add origin '
                      "https://github.com/OWNER/REPO.git`")], ""

    log_in = f"run `gh auth login --hostname {repo.host}`"
    try:
        env, secrets = github_remote.environment(repo.host, account, _gh)
    except github_remote.GitHubError:
        return [_fail(sign_in, f"gh has no login for the account {account} on {repo.host}",
                      f"{log_in} and sign in as {account}")], ""
    api = ["api", "--hostname", repo.host]
    who = _gh([*api, "user"], env)
    try:
        login = str(json.loads(who.stdout)["login"]) if who.returncode == 0 else ""
    except (ValueError, KeyError, TypeError):
        login = ""
    if not login:
        return [_fail(sign_in, f"not signed in ({_said(who, secrets)})", log_in)], ""
    checks = [_passed(sign_in, f"signed in to {repo.host} as {login}")]

    reply = _gh([*api, f"repos/{repo.name}"], env)
    try:
        facts = json.loads(reply.stdout) if reply.returncode == 0 else None
    except ValueError:
        facts = None
    if not isinstance(facts, dict):
        checks.append(_fail(
            access, f"{login} cannot read {repo.name} ({_said(reply, secrets)})",
            f"ask the owner to add {login} as a collaborator, or set the right account "
            f'with `eng-crew github-sync "{path}" --account <login>`'))
    elif not (facts.get("permissions") or {}).get("push"):
        checks.append(_warn(
            access, f"{login} can read {repo.name} but not write to it, so labels, "
                    "issues and pull requests fail",
            f"ask the owner to give {login} write access"))
    else:
        checks.append(_passed(access, f"{login} can read and write {repo.name}"))

    # Builds fetch with git, whose login is not always the one gh uses.
    https = origin.stdout.strip().startswith("https://")
    helper = (["-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]
              if account and https else [])
    remote = _run([git, *helper, "-C", str(path), "ls-remote", "--symref", "origin", "HEAD"],
                  env=env)
    head = re.search(r"^ref: refs/heads/(\S+)\s+HEAD$", remote.stdout or "", re.MULTILINE)
    if remote.returncode != 0:
        fix = ("run `gh auth setup-git`" if https
               else f"check your SSH key with `ssh -T git@{repo.host}`")
        checks.append(_fail(branch, f"git cannot read origin ({_said(remote, secrets)})", fix))
    elif not head:
        checks.append(_fail(branch, "the repository on GitHub has none",
                            "push a first commit to it"))
    else:
        checks.append(_passed(branch, f"git reads origin, and it is {head.group(1)}"))
    return checks, login


def _projects(project: Path | None) -> list[Check]:
    """The project named, else every shared one. A private project that was not
    named is not looked at."""
    try:
        rows = _registered_projects()
    except (OSError, sqlite3.Error) as exc:
        return [_warn("projects", f"the tracker database cannot be read ({exc})",
                      "run `eng-crew dashboard` once, then `eng-crew doctor` again")]
    by_path = {_key(r.get("project_path") or ""): r for r in rows}
    if project is not None:
        path = project.expanduser().resolve()
        return _project(path, by_path.get(_key(path)))
    checks: list[Check] = []
    for row in rows:
        if row.get("shared") and row.get("project_path"):
            checks += _project(Path(row["project_path"]), row)
    return checks


# ── The report ───────────────────────────────────────────────────────────────

def _env_file_values(path: Path) -> dict[str, str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    pairs = (line.partition("=") for line in text.splitlines()
             if "=" in line and not line.lstrip().startswith("#"))
    return {key.strip().removeprefix("export "): value.strip().strip("\"'")
            for key, _, value in pairs}


def _secrets(settings: Any, files: Iterable[Path]) -> list[str]:
    """Every credential value this process knows, so no line can show one."""
    named = list(os.environ.items())
    for path in files:
        named += _env_file_values(path).items()
    named += settings.model_dump().items()
    return sorted({v for k, v in named
                   if isinstance(v, str) and len(v) >= 8 and _SECRET_NAME.search(k)
                   and not os.path.exists(v)}, key=len, reverse=True)


def check(settings: Any, project: Path | None = None,
          env_file: Path | None = None) -> list[Check]:
    """Every check, in the order a person corrects them."""
    files = [Path(env_file)] if env_file is not None else config.env_files()
    env_path = files[-1]
    folder = project if project is not None and project.is_dir() else Path.home()
    checks = [
        _python(),
        *_git_checks(folder),
        *_providers(settings, env_path),
        _mcp(),
        _data_dir(settings),
        _port(settings, env_path),
        _env_check(files),
        *_skills(),
        *_projects(project),
    ]
    secrets = tuple(_secrets(settings, files))

    def clean(text: str) -> str:
        return " ".join(github_remote.redact(text, secrets).split())

    return [Check(c.status, clean(c.subject), clean(c.detail), clean(c.fix)) for c in checks]
