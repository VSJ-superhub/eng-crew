"""A person's assigned GitHub issues become backlog tickets.

Several people can each run their own eng-crew, with their own tracker and
Claude login, on one shared repository. GitHub is then the one place where they
see each other's work: who has an issue, what blocks it, and what is merged.

The import is a per-project switch, off by default and only for a project that
is marked shared. With it off, nothing here makes a request or runs a fetch.
With it on:

  - The repository is read from the project's own ``origin`` remote.
  - ``gh`` does the authentication. eng-crew keeps no token; for a person with
    several logins it keeps the account *name* and asks ``gh`` for that
    account's token each time, which lives only in a child process environment.
  - Open issues assigned to the signed-in person, written by an owner, member
    or collaborator (issue text becomes an agent prompt), are filed as
    ``backlog`` tickets. Nothing here approves one.
  - A ticket waits while an issue that blocks it is not closed as completed,
    and autopilot holds one whose issue was closed or reassigned.
  - Builds start from the newest default branch of ``origin``. A fetch moves
    remote-tracking refs only, never the person's checkout.
  - An issue whose build started carries the label :data:`PROGRESS_LABEL`, until
    the ticket goes back to the queue or is rejected.

The way tasks get *to* GitHub is :mod:`eng_crew.github_publish`.

Every network or ``gh`` failure is logged and dropped: it fails no build, and a
failure in one project does not stop another.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from . import git_skill, tickets, tracker

log = logging.getLogger(__name__)

#: Who the ticket history credits. One of :data:`eng_crew.tickets.ROBOTS`.
ACTOR = "github"
NOTE_PREFIX = "github:"

#: How often the periodic check imports, when nothing is configured.
DEFAULT_INTERVAL_SECONDS = 300.0
GH_TIMEOUT_SECONDS = 30.0
FETCH_TIMEOUT_SECONDS = 60.0

#: What an issue carries while its ticket's build is under way or waits for review.
PROGRESS_LABEL = "in progress"
#: A ticket in one of these is back in the queue or rejected: the label comes off.
_UNLABELLED = frozenset({tickets.BACKLOG, tickets.READY, tickets.REJECTED})

#: Authors whose issue text may become an agent prompt.
TRUSTED = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})

#: A ticket in one of these has no build under way, so its issue can hold it.
NOT_STARTED = frozenset({tickets.BACKLOG, tickets.READY, tickets.REJECTED})

_LEASE_PREFIX = "github.sync:"
_SYNCED_AT_PREFIX = "github.synced_at:"
_LEASE_STALE_SECONDS = 900.0

_TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
_SECRET = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{6,}|github_pat_[A-Za-z0-9_]{10,})")
_URL_AUTH = re.compile(r"(?<=://)[^/\s'\"]+@")
_ACCOUNT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")


class SyncRefused(ValueError):
    """A setting that cannot be stored."""


class GitHubError(Exception):
    """A ``gh`` call or an origin that could not be used. Already redacted."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def redact(text: str, secrets: tuple[str, ...] = ()) -> str:
    """``text`` with no token and no credential from a URL in it."""
    out = str(text or "")
    for secret in secrets:
        if secret:
            out = out.replace(secret, "[redacted]")
    return _SECRET.sub("[redacted]", _URL_AUTH.sub("", out))


# ── Processes ─────────────────────────────────────────────────────────────────

def _run(cmd: list[str], *, cwd: str | Path | None = None,
         env: dict[str, str] | None = None,
         timeout: float = GH_TIMEOUT_SECONDS) -> subprocess.CompletedProcess[str]:
    """One command that talks to the network. Never raises, never prompts.

    Output goes to files, not pipes: on a timeout a surviving grandchild (ssh,
    a credential helper) would otherwise hold the pipe open and the wait.
    """
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            code = subprocess.run(
                cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                stdout=out, stderr=err, timeout=timeout,
            ).returncode
            failure = ""
        except subprocess.TimeoutExpired:
            code, failure = 124, f"timed out after {timeout:.0f}s"
        except OSError as exc:
            code, failure = 127, str(exc)
        out.seek(0)
        err.seek(0)
        return subprocess.CompletedProcess(
            cmd, code, out.read().decode("utf-8", "replace"),
            failure or err.read().decode("utf-8", "replace"),
        )


def _gh(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """One ``gh`` call. The seam the tests replace."""
    exe = shutil.which("gh")
    if not exe:
        return subprocess.CompletedProcess(
            args, 127, "", "the GitHub CLI (gh) is not installed or not on PATH")
    return _run([exe, *args], env=env)


def _base_env() -> dict[str, str]:
    return {**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1",
            "NO_COLOR": "1", "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}


def _environment(host: str, account: str) -> tuple[dict[str, str], tuple[str, ...]]:
    """The environment a call runs in, and the secrets to redact from it."""
    env = _base_env()
    if not account:
        return env, ()
    for name in _TOKEN_VARS:                    # they would win over --user
        env.pop(name, None)
    done = _gh(["auth", "token", "--hostname", host, "--user", account], env)
    token = (done.stdout or "").strip()
    if done.returncode != 0 or not token:
        raise GitHubError(f"gh has no login for the account {account} on {host} — "
                          f"run `gh auth login`")
    name = ("GH_TOKEN" if host == "github.com" or host.endswith(".ghe.com")
            else "GH_ENTERPRISE_TOKEN")
    env[name] = token
    return env, (token,)


# ── The repository ────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Repo:
    host: str
    name: str          # owner/repo


def _ssh_host(alias: str) -> str:
    """The real host behind an ssh alias, as several-login setups use. No network."""
    exe = shutil.which("ssh")
    if not exe:
        return alias
    done = _run([exe, "-G", alias], timeout=5)
    for line in (done.stdout or "").splitlines():
        key, _, value = line.partition(" ")
        if key == "hostname" and value.strip():
            return value.strip().lower()
    return alias


def parse_origin(url: str) -> Repo | None:
    """The host and owner/repo a remote address names, or None.

    A local path or an address with any other shape is not guessed at.
    """
    text = str(url or "").strip()
    ssh = False
    if "://" in text:
        try:
            parts = urlsplit(text)
            host, path = parts.hostname or "", parts.path
        except ValueError:
            return None
        if parts.scheme not in ("http", "https", "ssh", "git", "git+ssh", "ssh+git"):
            return None
        ssh = "ssh" in parts.scheme
    else:
        # scp style. Two characters at least, so `C:\repo` is not a host.
        match = re.match(r"^(?:[^@/\\:]+@)?([^@/\\:]{2,}):(?!//)(.+)$", text)
        if not match:
            return None
        host, path, ssh = match.group(1), match.group(2), True
    segments = [s for s in path.strip("/").split("/") if s]
    if len(segments) != 2 or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", host):
        return None
    owner, name = segments[0], segments[1].removesuffix(".git")
    if not all(re.fullmatch(r"[A-Za-z0-9_.-]+", s) and s.strip(".") for s in (owner, name)):
        return None
    host = host.lower()
    if ssh:
        host = _ssh_host(host)
    if host in ("ssh.github.com", "www.github.com"):
        host = "github.com"
    return Repo(host, f"{owner}/{name}")


def _git(project_path: str, *args: str) -> str:
    """A local, read-only git question about the project."""
    return git_skill._git(list(args), cwd=Path(project_path).expanduser())


def _origin_url(project_path: str) -> str:
    try:
        return _git(project_path, "remote", "get-url", "origin")
    except (git_skill.GitError, OSError):
        raise GitHubError("the project has no `origin` remote") from None


def repository(project_path: str) -> Repo:
    repo = parse_origin(_origin_url(project_path))
    if not repo:
        raise GitHubError("the `origin` remote is not a GitHub repository address")
    return repo


# ── The switch ────────────────────────────────────────────────────────────────

def _row(project_path: str) -> dict[str, Any] | None:
    if not project_path:
        return None
    return tracker.get_project_by_path(tracker.normalize_project_path(project_path))


def enabled(project_path: str) -> bool:
    """True only for a shared project whose import a person switched on."""
    row = _row(project_path) or {}
    return bool(row.get("github_sync")) and bool(row.get("shared"))


def check_settings(project_path: str, *, on: bool | None = None,
                   account: str | None = None, shared: bool | None = None) -> None:
    """Raise :class:`SyncRefused` for a setting that cannot be stored.

    ``shared`` is what the same request is about to make of the project.
    """
    row = _row(project_path)
    if not row:
        raise SyncRefused(f"{project_path} is not a registered project")
    name = (account or "").strip()
    # The message never repeats the value: it may be a token pasted by mistake.
    if name and (not _ACCOUNT.fullmatch(name) or _SECRET.search(name)
                 or re.fullmatch(r"[0-9a-fA-F]{40}", name)):
        raise SyncRefused("that is not a GitHub account name — give the login "
                          "name, never a token")
    if on and not (row.get("shared") if shared is None else shared):
        raise SyncRefused("the GitHub import is only for a shared project — mark "
                          "it shared first (`eng-crew shared <path> on`)")


def configure(project_path: str, *, on: bool | None = None,
              account: str | None = None) -> None:
    """Switch a project's import on or off, and choose its ``gh`` account."""
    check_settings(project_path, on=on, account=account)
    fields: dict[str, Any] = {}
    if on is not None:
        fields["github_sync"] = int(on)
    if account is not None:
        fields["github_account"] = account.strip()
    if fields:
        tracker.update_project(int((_row(project_path) or {})["id"]), **fields)


# ── Fetch, and the branch a build starts from ────────────────────────────────

def fetch(project_path: str) -> bool:
    """``git fetch origin``. Moves remote-tracking refs only. Never raises."""
    secrets: tuple[str, ...] = ()
    try:
        url = _origin_url(project_path)
        env, config = _base_env(), []
        account = str((_row(project_path) or {}).get("github_account") or "")
        repo = parse_origin(url) if account and url.startswith("https://") else None
        if repo:
            env, secrets = _environment(repo.host, account)
            config = ["-c", "credential.helper=",
                      "-c", "credential.helper=!gh auth git-credential"]
        root = Path(project_path).expanduser()
        done = _run(["git", *config, "fetch", "--quiet", "--no-tags",
                     "--no-recurse-submodules", "origin"],
                    cwd=root, env=env, timeout=FETCH_TIMEOUT_SECONDS)
        if done.returncode != 0:
            log.warning("git fetch failed for %s: %s", project_path,
                        redact(done.stderr.strip(), secrets))
            return False
        # Follows a default branch that was renamed on GitHub.
        _run(["git", *config, "remote", "set-head", "origin", "--auto"],
             cwd=root, env=env)
        return True
    except Exception as exc:
        log.warning("git fetch failed for %s: %s", project_path, redact(str(exc), secrets))
        return False


def default_ref(project_path: str) -> str | None:
    """``origin/<default branch>`` as the last fetch left it, or None."""
    names: list[str] = []
    try:
        ref = _git(project_path, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
        names.append(ref.removeprefix("refs/remotes/origin/"))
    except (git_skill.GitError, OSError):
        pass
    for name in [*names, "main", "master"]:
        if git_skill.branch_exists(project_path, f"refs/remotes/origin/{name}"):
            return f"origin/{name}"
    return None


def base_ref(project_path: str, *, refresh: bool = True) -> str:
    """Where new work on this project starts: ``HEAD``, or for a synced project
    the newest default branch on ``origin``. A failed fetch leaves the last one
    fetched; with none at all, ``HEAD``."""
    if not enabled(project_path):
        return "HEAD"
    if refresh:
        fetch(project_path)
    return default_ref(project_path) or "HEAD"


def upstream_of(worktree: str | Path) -> str | None:
    """The remote default branch of the synced project a worktree belongs to."""
    try:
        common = _git(str(worktree), "rev-parse", "--path-format=absolute",
                      "--git-common-dir")
        main = str(Path(common).parent)
        return default_ref(main) if enabled(main) else None
    except Exception as exc:
        log.info("no upstream for %s: %s", worktree, exc)
        return None


# ── Issue text ────────────────────────────────────────────────────────────────

_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]?\]\s*)?(\S.*)$")
_CHECKBOX = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\[[ xX]?\]\s+(\S.*)$")
_DONE_WHEN = re.compile(r"^\s*(#{1,6})?\s*(?:\*\*|__)?\s*done\s+when\b(.*)$", re.IGNORECASE)
_HEADING = re.compile(r"^\s*(#{1,6})\s")
_BOLD_LINE = re.compile(r"^\s*(\*\*|__)[^*_]+\1:?\s*$")


_AREA = re.compile(r"^\*\*Area:\*\*\s*(.+)$")


def area_from(body: str) -> str:
    """The area an issue names on an ``**Area:**`` line, else ""."""
    for line in _outside_code(_clean_body(body)):
        if match := _AREA.match(line.strip()):
            return tickets.canonical_area(match.group(1), [])
    return ""


def _clean_body(body: Any) -> str:
    """The issue text as GitHub shows it: a hidden comment is not for an agent."""
    return _COMMENT.sub("", str(body or "").replace("\r\n", "\n")).strip()


def _outside_code(body: str) -> list[str]:
    lines, fenced = [], False
    for line in body.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        elif not fenced:
            lines.append(line)
    return lines


def _done_when(lines: list[str]) -> list[str]:
    for index, line in enumerate(lines):
        match = _DONE_WHEN.match(line)
        if not match:
            continue
        level = len(match.group(1) or "")
        rest = match.group(2).strip()
        labelled = rest.startswith((":", "**", "__"))
        if not level and rest and not labelled:
            continue                    # a sentence that starts "Done when …"
        inline = rest.lstrip(":*_ ").strip() if labelled else ""
        items: list[str] = []
        prose = [inline] if inline else []
        blank = False
        for following in lines[index + 1:]:
            heading = _HEADING.match(following)
            if heading and (not level or len(heading.group(1)) <= level):
                break
            if heading:
                continue
            if not level and _BOLD_LINE.match(following):
                break
            if not following.strip():
                blank = True
                continue
            item = _ITEM.match(following)
            if item:
                items.append(item.group(1).strip())
            elif items and not blank and following[:1] in (" ", "\t"):
                items[-1] += " " + following.strip()
            elif not level and blank and (items or prose):
                break
            else:
                prose.append(following.strip())
            blank = False
        if items or prose:
            return items or prose
    return []


def criteria_from(body: str) -> str:
    """The acceptance criteria an issue states: its ``Done when`` section, else
    its checklist, else ""."""
    lines = _outside_code(_clean_body(body))
    found = _done_when(lines) or [
        match.group(1).strip() for line in lines if (match := _CHECKBOX.match(line))]
    return "\n".join(f"- {item}" for item in found)


# ── Reading GitHub ────────────────────────────────────────────────────────────

class _Session:
    """One project's repository, login and environment, for one sync."""

    def __init__(self, project_path: str):
        self.path = project_path
        self.row = _row(project_path) or {}
        self.repo = repository(project_path)
        self.env, self.secrets = _environment(
            self.repo.host, str(self.row.get("github_account") or ""))
        self.login = str((self.api("user") or {}).get("login") or "")
        if not self.login:
            raise GitHubError("gh did not say who is signed in")

    def api(self, path: str) -> Any:
        return self._reply(_gh(["api", "--hostname", self.repo.host, path], self.env))

    def send(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        """One write. The payload goes through a file, never the command line."""
        args = ["api", "--hostname", self.repo.host, "--method", method, path]
        if payload is None:
            return self._reply(_gh(args, self.env))
        with tempfile.TemporaryDirectory() as folder:
            body = Path(folder) / "payload.json"
            body.write_text(json.dumps(payload), encoding="utf-8")
            return self._reply(_gh([*args, "--input", str(body)], self.env))

    def _reply(self, done: subprocess.CompletedProcess[str]) -> Any:
        if done.returncode != 0:
            message = redact((done.stderr or done.stdout or "").strip(), self.secrets)[:300]
            status = re.search(r"HTTP (\d{3})", message)
            raise GitHubError(message or "gh failed",
                              int(status.group(1)) if status else None)
        if not (done.stdout or "").strip():
            return None                             # 204: done, nothing to say
        try:
            return json.loads(done.stdout)
        except ValueError:
            raise GitHubError("gh gave a reply that is not JSON") from None

    def pages(self, path: str) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        joiner = "&" if "?" in path else "?"
        for page in range(1, 51):
            rows = self.api(f"{path}{joiner}per_page=100&page={page}")
            found += rows
            if len(rows) < 100:
                break
        return found

    def issue(self, number: int) -> dict[str, Any] | None:
        """One issue, or None when GitHub no longer has it."""
        try:
            return dict(self.api(f"repos/{self.repo.name}/issues/{number}"))
        except GitHubError as exc:
            if exc.status in (404, 410):
                return None
            raise

    def owns(self, link: dict[str, Any]) -> bool:
        """Whether a link points into this project's present repository."""
        return (link["host"], link["repo"].lower()) == (self.repo.host, self.repo.name.lower())


def _assigned(issue: dict[str, Any], login: str) -> bool:
    return any(str(a.get("login") or "").casefold() == login.casefold()
               for a in issue.get("assignees") or [])


def _trusted(issue: dict[str, Any]) -> bool:
    return str(issue.get("author_association") or "").upper() in TRUSTED


def _repo_of(issue: dict[str, Any]) -> str:
    return str(issue.get("repository_url") or "").partition("/repos/")[2]


def _hold_reason(session: _Session, link: dict[str, Any],
                 issue: dict[str, Any] | None) -> str:
    if issue is None:
        return "the issue is gone from GitHub"
    moved = _repo_of(issue).lower()
    if issue.get("number") != link["number"] or (moved and moved != link["repo"].lower()):
        return "the issue moved to another repository"
    if issue.get("state") != "open":
        return "the issue is closed"
    if not _assigned(issue, session.login):
        return f"the issue is no longer assigned to {session.login}"
    if not _trusted(issue):
        return "the issue's author is not a repository collaborator"
    return ""


def _blockers(session: _Session, issue: dict[str, Any],
              known: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """The issues that block this one. ``known`` stands when GitHub cannot say;
    None means nothing is known yet, and then a blocked issue's failure is raised."""
    summary = issue.get("issue_dependencies_summary")
    if isinstance(summary, dict) and not (
            summary.get("total_blocked_by") or summary.get("blocked_by")):
        return []
    try:
        rows = session.pages(f"repos/{session.repo.name}/issues/"
                             f"{int(issue['number'])}/dependencies/blocked_by")
    except GitHubError as exc:
        # An issue GitHub says is blocked is not filed as if it were free; the
        # next sync tries it again.
        if known is None and summary:
            raise
        log.warning("could not read what blocks %s#%s: %s",
                    session.repo.name, issue.get("number"), exc)
        return known or []
    return [{
        "repo": _repo_of(row) or session.repo.name,
        "number": int(row["number"]),
        "title": str(row.get("title") or ""),
        "state": row.get("state"),
        "state_reason": row.get("state_reason"),
    } for row in rows]


# ── Writing tickets ──────────────────────────────────────────────────────────

def _fields(session: _Session, issue: dict[str, Any]) -> tuple[dict[str, str], str]:
    """The ticket text an issue asks for, and a fingerprint of the issue's own."""
    number = int(issue["number"])
    title = " ".join(str(issue.get("title") or "").split())[:200] or f"Issue #{number}"
    body = _clean_body(issue.get("body"))
    url = f"https://{session.repo.host}/{session.repo.name}/issues/{number}"
    digest = hashlib.sha256(f"{title}\0{body}".encode()).hexdigest()
    return {
        "title": title,
        "description": f"{body or title}\n\nGitHub issue {session.repo.name}#{number}: {url}",
        "acceptance_criteria": criteria_from(body),
    }, digest


def _import(session: _Session, issue: dict[str, Any]) -> int:
    from . import manager

    fields, digest = _fields(session, issue)
    blockers = _blockers(session, issue, None)
    name, summary = manager.name_and_summary(fields["title"], fields["description"])
    number = int(issue["number"])
    ticket_id = tracker.add_backlog_item(
        fields["title"], fields["description"], session.path,
        str(session.row.get("claude_md_path") or ""),
        project_id=int(session.row["id"]),
        acceptance_criteria=fields["acceptance_criteria"],
        created_by=ACTOR, name=name, summary=summary,
        area=area_from(issue.get("body") or ""),
        github={
            "project_key": tracker.project_path_key(session.path),
            "host": session.repo.host, "repo": session.repo.name, "number": number,
            "seen_hash": digest,
            "imported": {**fields, "name": name, "summary": summary},
            "blockers": blockers,
        },
    )
    if not fields["acceptance_criteria"]:
        tickets.note(ticket_id, ACTOR, (
            f"{NOTE_PREFIX} issue #{number} has no 'Done when' section or checklist, "
            f"so this ticket has no acceptance criteria — add them before you "
            f"approve it"))
    return ticket_id


_FIELD_WORDS = {"title": "title", "description": "agent prompt",
                "acceptance_criteria": "acceptance criteria"}


def _apply_edit(link: dict[str, Any], ticket: dict[str, Any],
                fields: dict[str, str], digest: str) -> dict[str, Any]:
    """An edited issue. Only an unapproved ticket takes the new text, and only
    where nobody changed the ticket by hand. Returns what to store on the link."""
    from . import manager

    imported = link["imported"]
    differs = [k for k in fields if fields[k] != imported.get(k)]
    if not differs:
        return {"seen_hash": digest}
    ticket_id, number = int(ticket["id"]), link["number"]
    approved = (f"{NOTE_PREFIX} issue #{number} was edited after this ticket was "
                f"approved — the ticket text did not change")
    if ticket.get("status") != tickets.BACKLOG:
        tickets.note(ticket_id, ACTOR, approved)
        return {"seen_hash": digest}

    changes = {k: fields[k] for k in differs
               if (ticket.get(k) or "") == imported.get(k)}
    kept = [_FIELD_WORDS[k] for k in differs if k not in changes]
    snapshot = {**imported, **fields}
    written = [_FIELD_WORDS[k] for k in changes]
    if ({"title", "description"} & set(changes)
            and all(ticket.get(k) == imported.get(k) for k in ("name", "summary"))):
        name, summary = manager.name_and_summary(fields["title"], fields["description"])
        changes.update(name=name, summary=summary)
        snapshot.update(name=name, summary=summary)
    if changes and not tracker.update_backlog_item(
            ticket_id, only_status=tickets.BACKLOG, **changes):
        tickets.note(ticket_id, ACTOR, approved)     # approved while we wrote
        return {"seen_hash": digest}
    text = f"{NOTE_PREFIX} issue #{number} was edited"
    if written:
        text += f" — updated the ticket's {', '.join(written)}"
    if kept:
        text += f"; kept your own {', '.join(kept)}"
    tickets.note(ticket_id, ACTOR, text)
    return {"seen_hash": digest, "imported": snapshot}


def _follow(session: _Session, link: dict[str, Any], ticket: dict[str, Any],
            issue: dict[str, Any] | None, *, text: bool = True) -> bool:
    """Bring one imported ticket up to date. True when a hold was put on it."""
    ticket_id = int(ticket["id"])
    status = ticket.get("status") or tickets.BACKLOG
    changes: dict[str, Any] = {}
    hold = _hold_reason(session, link, issue) if status in NOT_STARTED else ""
    if hold != link["hold"]:
        changes["hold"] = hold
        if hold:
            tickets.note(ticket_id, ACTOR,
                         f"{NOTE_PREFIX} autopilot holds this ticket — {hold}")
        elif status in NOT_STARTED:
            tickets.note(ticket_id, ACTOR, f"{NOTE_PREFIX} the hold is released — the "
                                           f"issue is open and assigned to you")
    if issue is not None:
        if text and _trusted(issue):
            fields, digest = _fields(session, issue)
            if digest != link["seen_hash"]:
                changes.update(_apply_edit(link, ticket, fields, digest))
        blockers = _blockers(session, issue, link["blockers"])
        if blockers != link["blockers"]:
            changes["blockers"] = blockers
    if changes:
        tracker.update_github_link(link["id"], **changes)
    return bool(changes.get("hold"))


# ── The sync ──────────────────────────────────────────────────────────────────

@dataclass
class SyncResult:
    """What one sync of one project did."""
    project_path: str
    ok: bool
    detail: str
    imported: list[int] = field(default_factory=list)
    held: list[int] = field(default_factory=list)


def _sync(path: str) -> SyncResult:
    fetch(path)
    session = _Session(path)
    listed = session.pages(f"repos/{session.repo.name}/issues"
                           f"?state=open&assignee={session.login}")
    links = {link["number"]: link
             for link in tracker.list_github_links(tracker.project_path_key(path))
             if session.owns(link)}
    result = SyncResult(path, True, "")
    failed = 0
    seen: set[int] = set()

    def follow(link: dict[str, Any], ticket: dict[str, Any],
               issue: dict[str, Any] | None) -> None:
        if _follow(session, link, ticket, issue):
            result.held.append(int(ticket["id"]))

    for issue in sorted(listed, key=lambda i: int(i["number"])):
        # The listing is asked for these; the check is ours all the same.
        if ("pull_request" in issue or issue.get("state") != "open"
                or not _assigned(issue, session.login)):
            continue
        number = int(issue["number"])
        try:
            link = links.get(number)
            ticket = tracker.get_backlog_item(link["ticket_id"]) if link else None
            if link and ticket:
                seen.add(number)
                follow(link, ticket, issue)
            elif _trusted(issue):
                seen.add(number)
                result.imported.append(_import(session, issue))
        except Exception as exc:
            failed += 1
            log.warning("could not sync %s#%s: %s", session.repo.name, number,
                        redact(str(exc), session.secrets))

    # Imported issues that left the list: closed, reassigned or gone.
    for number, link in links.items():
        if number in seen:
            continue
        ticket = tracker.get_backlog_item(link["ticket_id"])
        if not ticket or (ticket.get("status") or tickets.BACKLOG) not in NOT_STARTED:
            continue
        try:
            follow(link, ticket, session.issue(number))
        except Exception as exc:
            failed += 1
            log.warning("could not sync %s#%s: %s", session.repo.name, number,
                        redact(str(exc), session.secrets))

    # A label a GitHub failure or a clean-up after a crash left behind.
    for link in tracker.list_github_links(tracker.project_path_key(path)):
        if not session.owns(link):
            continue
        ticket = tracker.get_backlog_item(link["ticket_id"])
        if ticket:
            try:
                _set_label(session, link, ticket)
            except Exception as exc:
                failed += 1
                log.warning("could not label %s#%s: %s", session.repo.name,
                            link["number"], redact(str(exc), session.secrets))

    result.detail = (f"{session.repo.name}: {len(result.imported)} new ticket(s), "
                     f"{len(result.held)} newly held")
    if failed:
        result.detail += f", {failed} issue(s) failed (see the log)"
    return result


def sync_project(project_path: str) -> SyncResult:
    """Fetch and import for one project now. Never raises."""
    path = tracker.normalize_project_path(project_path)
    if not enabled(path):
        return SyncResult(path, False, "the GitHub import is off for this project")
    # One sync of a project at a time, across processes: two would file twice.
    key = _LEASE_PREFIX + tracker.project_path_key(path)
    token = uuid.uuid4().hex
    try:
        if not tracker.claim_app_state(key, token, stale_after=_LEASE_STALE_SECONDS):
            return SyncResult(path, False, "a sync of this project is already running")
        try:
            return _sync(path)
        finally:
            tracker.delete_app_state(key, expected=token)
    except Exception as exc:
        message = redact(str(exc))
        log.warning("GitHub sync of %s failed: %s", path, message)
        return SyncResult(path, False, message)


def sweep(settings: Any = None, *, force: bool = False) -> list[SyncResult]:
    """The periodic check: sync every project whose import is on and is due.

    When it last ran is kept in the database, so the dashboard and the Discord
    bot do not each do the work.
    """
    if settings is None:
        from .config import settings as _default
        settings = _default
    interval = float(getattr(settings, "github_sync_interval_seconds",
                             DEFAULT_INTERVAL_SECONDS))
    results: list[SyncResult] = []
    for project in tracker.list_projects():
        path = str(project.get("project_path") or "")
        if not (project.get("github_sync") and project.get("shared") and path):
            continue
        try:
            key = _SYNCED_AT_PREFIX + tracker.project_path_key(path)
            now = time.time()
            # A little early is on time: the poller's own clock drifts.
            if not force and now - float(tracker.get_app_state(key) or 0) < interval - 5:
                continue
            tracker.set_app_state(key, str(now))
            results.append(sync_project(path))
        except Exception as exc:
            log.warning("GitHub sync of %s failed: %s", path, redact(str(exc)))
    return results


# ── The "in progress" label ──────────────────────────────────────────────────

def _wanted_label(link: dict[str, Any], ticket: dict[str, Any]) -> bool | None:
    """Whether the label must change to on or off, else None. Read from the
    ticket's present status, so a late or repeated call does no harm."""
    status = ticket.get("status") or tickets.BACKLOG
    if status in tickets.IN_FLIGHT and not link["label_on"]:
        return True
    if status in _UNLABELLED and link["label_on"]:
        return False
    return None


def _set_label(session: _Session, link: dict[str, Any], ticket: dict[str, Any]) -> None:
    wanted = _wanted_label(link, ticket)
    if wanted is None:
        return
    labels = f"repos/{session.repo.name}/issues/{link['number']}/labels"
    if wanted:
        try:
            session.send("POST", f"repos/{session.repo.name}/labels",
                         {"name": PROGRESS_LABEL, "color": "fbca04"})
        except GitHubError as exc:
            log.debug("the label is there already, or cannot be made: %s", exc)
        session.send("POST", labels, {"labels": [PROGRESS_LABEL]})
    else:
        try:
            session.send("DELETE", f"{labels}/{quote(PROGRESS_LABEL)}")
        except GitHubError as exc:
            if exc.status not in (404, 410):        # already off, or no issue
                raise
    tracker.update_github_link(link["id"], label_on=int(wanted))


def _update_label(ticket_id: int) -> None:
    try:
        ticket = tracker.get_backlog_item(ticket_id) or {}
        link = _live_link(ticket)
        if not link or _wanted_label(link, ticket) is None:
            return
        session = _Session(ticket["project_path"])
        if session.owns(link):
            _set_label(session, link, ticket)
    except Exception as exc:
        log.warning("could not label the GitHub issue of ticket %s: %s",
                    ticket_id, redact(str(exc)))


# One thread, so two changes of a ticket reach GitHub in order. It is joined at
# exit, so a build process that ends just after a change still sends it.
_labels = ThreadPoolExecutor(max_workers=1, thread_name_prefix="github-label")


def status_changed(ticket_id: int) -> None:
    """A ticket moved. Puts the label right off this thread. Never raises.

    Queued for every linked ticket: a change still on its way must be followed
    by one that sees this newer status.
    """
    try:
        if _live_link(tracker.get_backlog_item(ticket_id) or {}):
            _labels.submit(_update_label, ticket_id)
    except Exception as exc:
        log.warning("could not label the GitHub issue of ticket %s: %s",
                    ticket_id, redact(str(exc)))


def wait_for_labels(timeout: float = 120.0) -> None:
    """Block until the label changes asked for so far are done."""
    _labels.submit(lambda: None).result(timeout)


# ── What the tracker asks ─────────────────────────────────────────────────────

def refresh_ticket(ticket_id: int) -> None:
    """Ask about one ticket's issue just before a build. Never raises.

    Updates the hold and the blockers only; a sync is what follows text edits.
    A GitHub that cannot be reached leaves what was last known.
    """
    try:
        link = tracker.get_github_link(ticket_id)
        if not link:
            return
        ticket = tracker.get_backlog_item(ticket_id) or {}
        path = ticket.get("project_path") or ""
        if ticket.get("status") in tickets.MET or not enabled(path):
            return
        session = _Session(path)
        if session.owns(link):
            _follow(session, link, ticket, session.issue(link["number"]), text=False)
    except Exception as exc:
        log.warning("could not check the GitHub issue of ticket %s: %s",
                    ticket_id, redact(str(exc)))


def _live_link(ticket: dict[str, Any]) -> dict[str, Any] | None:
    """A ticket's issue link while its project's import is on."""
    if not ticket.get("id"):
        return None
    link = tracker.get_github_link(int(ticket["id"]))
    if not link or not enabled(ticket.get("project_path") or ""):
        return None
    return link


def held(ticket_id: int) -> str:
    """Why autopilot must not start this ticket, or ""."""
    link = _live_link(tracker.get_backlog_item(ticket_id) or {})
    return str(link["hold"]) if link else ""


def _url(link: dict[str, Any], repo: str, number: int) -> str:
    return f"https://{link['host']}/{repo}/issues/{number}"


def unmet_blockers(ticket: dict[str, Any]) -> list[dict[str, Any]]:
    """The issues this ticket still waits on, shaped like a prerequisite.

    Met only when closed as completed. Read from the last sync: no network.
    """
    if ticket.get("status") in tickets.MET:
        return []
    link = _live_link(ticket)
    if not link:
        return []
    return [{
        "id": b["number"],
        "title": b["title"],
        "status": "open" if b["state"] != "closed" else "closed, not completed",
        "issue": f"{b['repo']}#{b['number']}",
        "url": _url(link, b["repo"], b["number"]),
    } for b in link["blockers"]
        if not (b["state"] == "closed" and b["state_reason"] == "completed")]


def issue_info(ticket: dict[str, Any]) -> dict[str, str] | None:
    """The issue a ticket came from, for any surface that shows the ticket."""
    if not ticket.get("id"):
        return None
    link = tracker.get_github_link(int(ticket["id"]))
    if not link:
        return None
    # A hold is about a build that has not started.
    live = (enabled(ticket.get("project_path") or "")
            and (ticket.get("status") or tickets.BACKLOG) in NOT_STARTED)
    return {
        "issue": f"{link['repo']}#{link['number']}",
        "url": _url(link, link["repo"], link["number"]),
        "hold": str(link["hold"]) if live else "",
    }
