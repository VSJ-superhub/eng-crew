"""A finished ticket gets one GitHub pull request.

A per-project switch, off by default, on top of the GitHub sync
(:mod:`eng_crew.github_sync`): a shared project whose import is on. Off,
nothing here pushes or makes a request.

On, a ticket that reaches ``done`` through the verification gate and the
independent review has its run's branch pushed, and one pull request opened
against the default branch. A person can ask for the same from the CLI or the
ticket card. eng-crew does this itself, in plain code: no agent session can
push (:mod:`eng_crew.hooks`).

What it does and does not do:

  - It pushes one new branch under :data:`REMOTE_PREFIX`, named with the run's
    random marker so two installations cannot collide. It never pushes the
    default branch, never forces and never merges a pull request.
  - A difficult ticket's lesson goes into the same pull request
    (:mod:`eng_crew.lessons`). The only later push is :func:`keep_mergeable`'s:
    the default branch merged into the branch, to keep both lessons of two pull
    requests.
  - It publishes only this ticket's work. Commits of a local branch that are
    not on GitHub, and a change that holds a path of this computer, stop it.
    Commit messages that carry more than the ticket's name and the run line
    (the agent prompt, a path) are rewritten in what is pushed.
  - A different person merges, on GitHub or through
    :mod:`eng_crew.shared_review`. The merged-work check (:mod:`eng_crew.shipping`)
    then ships the ticket.
  - A failure leaves the ticket ``done`` with a note saying why.
"""
from __future__ import annotations

import logging
import os
import re
import secrets
import subprocess
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Any

from . import git_skill, github_sync, lessons, run_marker, tickets, tracker
from .github_remote import redact

log = logging.getLogger(__name__)

#: Who the ticket history credits. One of :data:`eng_crew.tickets.ROBOTS`.
ACTOR = "github"
NOTE_PREFIX = "pull request:"
_FAILED = f"{NOTE_PREFIX} not opened —"

#: Every branch eng-crew pushes starts with this.
REMOTE_PREFIX = "eng-crew/"

PUSH_TIMEOUT_SECONDS = 120.0
_LEASE_PREFIX = "github.pr:"
_LEASE_STALE_SECONDS = 900.0
_BODY_LIMIT = 30_000


class Refused(ValueError):
    """No pull request, and why, in words for a person."""


@dataclass
class Result:
    """The ticket's pull request. ``created`` is False when it was there."""
    url: str
    number: int
    created: bool
    conflicts: bool = False


# ── The switch ────────────────────────────────────────────────────────────────

def _row(project_path: str) -> dict[str, Any]:
    if not project_path:
        return {}
    return tracker.get_project_by_path(tracker.normalize_project_path(project_path)) or {}


def enabled(project_path: str) -> bool:
    """True only where a person switched it on and the GitHub sync is on."""
    return bool(_row(project_path).get("auto_pr")) and github_sync.enabled(project_path)


def check_settings(project_path: str, *, on: bool | None, shared: bool | None = None,
                   synced: bool | None = None) -> None:
    """Raise :class:`Refused` for a setting that cannot be stored.

    ``shared`` and ``synced`` are what the same request is about to make of the
    project.
    """
    row = _row(project_path)
    if not row:
        raise Refused(f"{project_path} is not a registered project")
    if on and not ((row.get("shared") if shared is None else shared)
                   and (row.get("github_sync") if synced is None else synced)):
        raise Refused("pull requests need the GitHub import — mark the project "
                      "shared and switch the import on first (`eng-crew shared "
                      "<path> on`, `eng-crew github-sync <path> on`)")


def configure(project_path: str, *, on: bool) -> None:
    check_settings(project_path, on=on)
    tracker.update_project(int(_row(project_path)["id"]), auto_pr=int(on))


# ── What the tracker shows ────────────────────────────────────────────────────

def _latest_record(ticket_id: int) -> dict[str, Any] | None:
    """The newest run of this ticket that has a pull request."""
    for run in reversed(tracker.get_ticket_runs(ticket_id)):
        if run.get("pr_url"):
            return run
    return None


def info(ticket: dict[str, Any]) -> dict[str, Any] | None:
    """The ticket's pull request, for any surface that shows the ticket."""
    if not ticket.get("id"):
        return None
    run = _latest_record(int(ticket["id"]))
    return {"url": run["pr_url"], "number": run["pr_number"]} if run else None


def can_open(ticket: dict[str, Any]) -> bool:
    """Whether a person can ask for this ticket's pull request now."""
    if ticket.get("status") != tickets.DONE or not enabled(ticket.get("project_path") or ""):
        return False
    run = tracker.get_ticket_run(int(ticket["id"])) or {}
    return bool(run.get("status") == "completed" and run.get("git_branch")
                and not run.get("pr_url"))


def failure(ticket_id: int) -> str:
    """Why the last attempt opened nothing, or "" when the last one did."""
    for event in reversed(tickets.events(ticket_id)):
        note = str(event.get("note") or "")
        if event.get("actor") == ACTOR and note.startswith(NOTE_PREFIX):
            return note[len(_FAILED):].strip() if note.startswith(_FAILED) else ""
    return ""


# ── Commit messages ───────────────────────────────────────────────────────────

def defang(text: Any) -> str:
    """``text`` that GitHub shows as written: it links and closes no issue,
    notifies nobody and hides nothing in HTML."""
    out = str(text or "").replace("<", "&lt;")
    return re.sub(r"(#(?=\d)|@(?=\w)|\bGH(?=-\d)|/(?:issues|pull)/(?=\d))",
                  "\\1\u200b", out)


def _public(text: Any, path: str) -> str:
    """``text`` as it may be published: inert, and with no local path."""
    out = str(text or "")
    local = _local_paths(path)
    if local:
        out = local.sub("[local path]", out)
    return defang(out)


def _name(ticket: dict[str, Any]) -> str:
    return _public(" ".join(tickets.display_name(ticket).split()),
                   str(ticket.get("project_path") or "")) or "Ticket"


def commit_subject(run_id: int, task: str) -> str:
    """The subject of a run's commit.

    Where the commit may be published, it is the ticket's name: the task text
    begins with it but runs on into the agent prompt.
    """
    run = tracker.get_run_detail(run_id) or {}
    ticket_id = run.get("ticket_id")
    if ticket_id and enabled(run.get("project_path") or ""):
        ticket = tracker.get_backlog_item(int(ticket_id))
        if ticket:
            return _name(ticket)
    return " ".join(task.split())[:68]


_RUN_LINE = re.compile(r"^Run \d+ - [A-Za-z ]+(?: \[eng-crew:[0-9a-f]+\])?\.$", re.MULTILINE)


def _git_in(project_path: str, *args: str, stdin: str | None = None,
            env: dict[str, str] | None = None) -> str:
    done = subprocess.run(
        ["git", *args], cwd=Path(project_path).expanduser(), input=stdin, env=env,
        capture_output=True, encoding="utf-8", errors="replace",
    )
    if done.returncode != 0:
        raise git_skill.GitError(done.stderr.strip() or f"git {args[0]} failed")
    return done.stdout


def _clean_history(path: str, base: str, tip: str, ticket: dict[str, Any],
                   run: dict[str, Any], names: dict[str, str]) -> str:
    """The commit to push for ``tip``: the same trees, clean messages.

    A commit whose message is already clean, on unchanged parents, is kept as
    it is. ``names`` maps a run marker to its ticket's name.
    """
    marker = str(run.get("commit_marker") or "")
    listing = _git_in(path, "rev-list", "--reverse", "--topo-order", "--parents",
                      f"{base}..{tip}")
    replaced: dict[str, str] = {}
    for line in listing.splitlines():
        sha, *parents = line.split()
        tree, an, ae, ad, cn, ce, cd, message = _git_in(
            path, "log", "-1", "--format=%T%x00%an%x00%ae%x00%aI%x00%cn%x00%ce%x00%cI%x00%B",
            sha).split("\0", 7)
        found = _RUN_LINE.search(message)
        run_line = found.group(0) if found else ""
        owner = next((name for m, name in names.items() if m and m in run_line), "")
        if owner:
            clean = f"eng-crew: {owner}\n\n{run_line}"
        elif len(parents) > 1:
            clean = "eng-crew: merge earlier work"
        else:
            clean = f"eng-crew: {_name(ticket)}"
        # The merged-work check finds the run by this line, so the tip has it.
        if sha == tip and not run_marker.matches(clean, int(run["id"]), marker):
            clean += "\n\n" + run_marker.commit_line(int(run["id"]), "verified", marker)
        new_parents = [replaced.get(p, p) for p in parents]
        if new_parents == parents and message.strip() == clean:
            continue
        env = {**os.environ, "GIT_AUTHOR_NAME": an, "GIT_AUTHOR_EMAIL": ae,
               "GIT_AUTHOR_DATE": ad, "GIT_COMMITTER_NAME": cn,
               "GIT_COMMITTER_EMAIL": ce, "GIT_COMMITTER_DATE": cd}
        replaced[sha] = _git_in(
            path, "commit-tree", tree, *[a for p in new_parents for a in ("-p", p)],
            stdin=clean + "\n", env=env).strip()
    return replaced.get(tip, tip)


# ── What must not leave this computer ─────────────────────────────────────────

def _commits(path: str, base: str, ref: str) -> set[str]:
    return set(_git_in(path, "rev-list", f"{base}..{ref}").split())


def _refuse_private_commits(path: str, base: str, default: str, sha: str,
                            run: dict[str, Any], settings: Any) -> None:
    """Stop a push that would publish commits of a person's own local branch."""
    ours = _commits(path, base, sha)
    own = (f"{settings.branch_prefix}/", REMOTE_PREFIX)
    trunks = {default, "main", "master", str(_row(path).get("default_branch") or "")}
    branches = _git_in(path, "for-each-ref", "--format=%(refname:short)",
                       "refs/heads").split()
    sources = [b for b in branches if not b.startswith(own)]
    if str(run.get("base_branch") or "HEAD") == "HEAD":
        sources.append("HEAD")
    for source in sources:
        # A branch made from the run's own work is not where the work came from.
        if source not in trunks and git_skill.is_contained_in(path, sha, source):
            continue
        if ours & _commits(path, base, source):
            raise Refused(
                f"the build holds commits of your local branch {source} that are "
                f"not on GitHub — push that branch first, or build the ticket again")


def _path_spellings(path: str) -> list[str]:
    text = path.replace("\\", "/").rstrip("/")
    spellings = [text]
    drive = re.match(r"^([A-Za-z]):/(.*)$", text)
    if drive:                                        # Git Bash and WSL
        spellings += [f"/{drive.group(1)}/{drive.group(2)}",
                      f"/mnt/{drive.group(1)}/{drive.group(2)}"]
    return spellings


def _local_paths(path: str) -> re.Pattern[str] | None:
    """What a path of this computer looks like: the home folder, eng-crew's
    data and every project. Separators may be written either way."""
    from . import config

    local = [str(Path.home()), str(config.DATA_DIR), path,
             str(git_skill.default_worktree_dir(path)) if path else "",
             *[str(p.get("project_path") or "")
               for p in tracker.list_projects(active_only=False)]]
    # A short path such as /app or /root is ordinary text in a repository.
    needles = {s for p in local if len(PurePath(p).parts) >= 3 for s in _path_spellings(p)}
    if not needles:
        return None
    either = [r"[\\/]+".join(re.escape(part) for part in n.split("/"))
              for n in sorted(needles, key=len, reverse=True)]
    return re.compile(f"(?:{'|'.join(either)})" + r"(?![\w-])",
                      re.IGNORECASE if os.name == "nt" else 0)


def _refuse_local_paths(path: str, base: str, tip: str) -> None:
    """Stop a change that adds a path of this computer to the repository."""
    pattern = _local_paths(path)
    if not pattern:
        return
    file = ""
    for line in _git_in(path, "diff", f"{base}...{tip}").splitlines():
        if line.startswith("+++ "):
            file = line[4:].removeprefix("b/")
        elif line.startswith("+") and pattern.search(line):
            raise Refused(f"the change adds a local path of this computer in "
                          f"{file} — remove it and build the ticket again")


# ── The pull request text ─────────────────────────────────────────────────────

def _prerequisite_tickets(ticket: dict[str, Any]) -> list[dict[str, Any]]:
    """Every ticket this one waits on, directly or through another, in this project."""
    key = tracker.project_path_key(ticket.get("project_path") or "")
    found: list[dict[str, Any]] = []
    seen = {int(ticket["id"])}
    todo = list(tickets.dependencies(ticket))
    while todo:
        prerequisite_id = todo.pop(0)
        if prerequisite_id in seen:
            continue
        seen.add(prerequisite_id)
        row = tracker.get_backlog_item(prerequisite_id)
        if not row or tracker.project_path_key(row.get("project_path") or "") != key:
            continue
        found.append(row)
        todo += tickets.dependencies(row)
    return found


def _carried(path: str, base: str, sha: str,
             prerequisites: list[dict[str, Any]]) -> list[str]:
    """One line for each prerequisite whose unmerged commits this branch holds."""
    lines = []
    for row in prerequisites:
        for run in reversed(tracker.get_ticket_runs(int(row["id"]))):
            branch = str(run.get("git_branch") or "")
            if not branch or not git_skill.branch_exists(path, branch):
                continue
            if (git_skill.is_contained_in(path, branch, sha)
                    and not git_skill.is_contained_in(path, branch, base)):
                record = info(row)
                where = f" ({record['url']})" if record else ""
                state = ("It was merged already: do not review it again."
                         if row.get("status") == tickets.SHIPPED else
                         "It is not merged yet: review and merge it first.")
                lines.append(f"- **{_name(row)}**{where}. {state}")
            break
    return lines


def _review_of(ticket_id: int) -> str:
    """The reviewer's answer on the latest build: approve, partial, changes or ""."""
    from . import review

    answer = ""
    for event in review._since_review_began(ticket_id)[1]:
        if event.get("actor") != review.REVIEWER_ACTOR:
            continue
        note = str(event.get("note") or "")
        if note.startswith(review.PARTIAL_PREFIX):
            answer = "partial"
        elif note.startswith(review.NOTE_PREFIX):
            changes = review.CHANGES_REQUESTED in note.split("—", 1)[0]
            answer = "changes" if changes else "approve"
    return answer


_REVIEW_LINES = {
    "approve": "approved",
    "partial": "approved the files it saw, which were not all of them",
    "changes": "asked for changes, and a person approved the ticket",
    "": "did not run, and a person approved the ticket",
}


def _body(ticket: dict[str, Any], run: dict[str, Any], closes: int | None,
          carried: list[str], lesson: str = "") -> str:
    parts = []
    path = str(ticket.get("project_path") or "")
    if closes:
        parts.append(f"Closes #{closes}")
    summary = tickets.display_summary(ticket)
    if summary:
        parts.append(_public(summary, path))
    if lesson:                      # near the top: the reviewer approves it
        parts.append(lesson)
    criteria = [re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]?\]\s*)?", "", line).strip()
                for line in tickets.criteria_of(ticket).splitlines()]
    listed = "\n".join(f"- {_public(c, path)}" for c in criteria if c)
    if listed:
        parts.append(f"## Done when\n\n{listed}")
    parts.append("## Checks\n\n- Tests and build: passed\n"
                 f"- Independent review: {_REVIEW_LINES[_review_of(int(ticket['id']))]}")
    if carried:
        parts.append("## Also on this branch\n\n" + "\n".join(carried))
    footer = [
        "A different person than the author reviews and merges this pull request. "
        "eng-crew does not merge it by itself.",
        # A squash merge keeps this line, and the merged-work check reads it.
        run_marker.commit_line(int(run["id"]), "verified",
                               str(run.get("commit_marker") or "")),
    ]
    text = "\n\n".join(parts)[:_BODY_LIMIT]
    return "\n\n".join([text, *footer])


def _remote_branch(ticket: dict[str, Any], run: dict[str, Any], issue: int | None) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", tickets.display_name(ticket).lower()).strip("-")[:40]
    unique = str(run.get("commit_marker") or "")[:12] or secrets.token_hex(6)
    parts = [f"issue-{issue}" if issue else "", slug.strip("-"), unique]
    return REMOTE_PREFIX + "-".join(p for p in parts if p)


# ── Talking to GitHub ─────────────────────────────────────────────────────────

def _find(session: Any, branch: str) -> dict[str, Any] | None:
    owner = session.repo.name.split("/")[0]
    rows = session.api(f"repos/{session.repo.name}/pulls?head={owner}:{branch}&state=all")
    return rows[0] if rows else None


def _create(session: Any, data: dict[str, str]) -> dict[str, Any]:
    return dict(session.send("POST", f"repos/{session.repo.name}/pulls", data))


def _push(path: str, session: Any, sha: str, branch: str) -> None:
    """One new branch, one refspec. No force, and nothing else goes with it."""
    url = github_sync._git(path, "remote", "get-url", "--push", "origin")
    if github_sync.parse_origin(url) != session.repo:
        raise Refused("`origin` pushes to a different repository than it fetches from")
    env, config, hidden = dict(session.env), [], session.secrets
    if url.startswith("https://") and session.row.get("github_account"):
        config = ["-c", "credential.helper=",
                  "-c", "credential.helper=!gh auth git-credential"]
    done = github_sync._run(
        ["git", *config, "push", "--quiet", "--no-follow-tags",
         "--recurse-submodules=no", "origin", f"{sha}:refs/heads/{branch}"],
        cwd=Path(path).expanduser(), env=env, timeout=PUSH_TIMEOUT_SECONDS)
    if done.returncode != 0:
        raise Refused("the push failed: "
                      + github_sync.redact(done.stderr.strip(), hidden)[-300:])


# ── Opening one ───────────────────────────────────────────────────────────────

def _record(ticket_id: int, run_id: int, pull: dict[str, Any], *, created: bool,
            conflicts: bool, default: str, settings: Any) -> Result:
    """Keep the link, and tell the owner once."""
    from . import notify

    url, number = str(pull["html_url"]), int(pull["number"])
    tracker.update_run_pull_request(run_id, pr_url=url, pr_number=number)
    clash = (f"it conflicts with {default} — merge {default} into the branch "
             f"before it can be merged") if conflicts else ""
    known = [str(e.get("note") or "") for e in tickets.events(ticket_id)]
    if not any(url in note for note in known):
        tickets.note(ticket_id, ACTOR,
                     f"{NOTE_PREFIX} opened {url}" + (f" — {clash}" if clash else ""))
        notify.ticket_event(ticket_id, notify.PULL_REQUEST,
                            url + (f" — {clash}" if clash else ""),
                            run_id=run_id, settings=settings)
    elif clash and not any(clash in note for note in known):
        tickets.note(ticket_id, ACTOR, f"{NOTE_PREFIX} {url} — {clash}")
    return Result(url, number, created, conflicts)


def _open(ticket_id: int, settings: Any) -> Result:
    ticket = tracker.get_backlog_item(ticket_id) or {}
    path = str(ticket.get("project_path") or "")
    if not enabled(path):
        raise Refused("pull requests are off for this project "
                      "(`eng-crew auto-pr <path> on`)")
    run = tracker.get_ticket_run(ticket_id) or {}
    record = _latest_record(ticket_id)
    if record and record["id"] == run.get("id"):
        return Result(record["pr_url"], record["pr_number"], False)
    session = github_sync._Session(path)
    if record:
        # An earlier build's. One ticket has one open pull request at a time.
        old = session.api(f"repos/{session.repo.name}/pulls/{record['pr_number']}")
        if old.get("state") == "open" or old.get("merged_at"):
            tickets.note(ticket_id, ACTOR,
                         f"{NOTE_PREFIX} {record['pr_url']} holds an earlier build — "
                         f"close it to open one for the new build")
            return Result(record["pr_url"], record["pr_number"], False)
    if ticket.get("status") != tickets.DONE:
        raise Refused(f"the ticket is {tickets.status_label(ticket.get('status') or '')}, "
                      f"not done")
    branch = str(run.get("git_branch") or "")
    if run.get("status") != "completed":
        raise Refused("its last build did not pass the checks")
    sha = git_skill.rev_parse(path, f"refs/heads/{branch}") if branch else None
    if not sha:
        raise Refused("the build's branch is not in the repository any more")

    if not github_sync.fetch(path):
        raise Refused("could not fetch origin")
    base = github_sync.default_ref(path)
    if not base:
        raise Refused("origin has no default branch")
    default = base.removeprefix("origin/")

    link = tracker.get_github_link(ticket_id)
    issue = int(link["number"]) if link and session.owns(link) else None
    remote = str(run.get("pr_branch") or "") or _remote_branch(ticket, run, issue)
    if not remote.startswith(REMOTE_PREFIX) or remote == default:
        raise Refused(f"{remote} is not a branch eng-crew may push")
    existing = _find(session, remote)
    if existing:
        conflicts = git_skill.merges_cleanly(path, base, sha) is False
        return _record(ticket_id, run["id"], existing, created=False,
                       conflicts=conflicts, default=default, settings=settings)

    if not _commits(path, base, sha):
        raise Refused(f"the build's work is already on {default}")
    _refuse_private_commits(path, base, default, sha, run, settings)
    _refuse_local_paths(path, base, sha)

    prerequisites = _prerequisite_tickets(ticket)
    names = {str(r.get("commit_marker") or ""): _name(row)
             for row in [ticket, *prerequisites]
             for r in tracker.get_ticket_runs(int(row["id"]))}
    tip = _clean_history(path, base, sha, ticket, run, names)
    lesson = lessons.for_pull_request(ticket, run, tip, base, settings)
    # Another pull request's lesson may be on the default branch by now.
    tip = lessons.mergeable(path, lesson.tip, base)
    body = _body(ticket, run, issue, _carried(path, base, sha, prerequisites), lesson.body)

    # An earlier attempt may have pushed a different commit. Nothing is forced,
    # so that one stays and this one gets a name of its own.
    pushed = git_skill.rev_parse(path, f"refs/remotes/origin/{remote}")
    if pushed and not git_skill.is_contained_in(path, pushed, tip):
        remote = f"{remote}-{tip[:8]}"
    # Kept before the push, so a repeat after a failure uses the same branch.
    tracker.update_run_pull_request(run["id"], pr_branch=remote)
    _push(path, session, tip, remote)
    try:
        pull, created = _create(session, {
            "title": _name(ticket), "head": remote, "base": default, "body": body,
        }), True
    except github_sync.GitHubError:
        found = _find(session, remote)      # it may exist already
        if not found:
            raise
        pull, created = found, False
    conflicts = git_skill.merges_cleanly(path, base, tip) is False
    return _record(ticket_id, run["id"], pull, created=created, conflicts=conflicts,
                   default=default, settings=settings)


@contextmanager
def lease(ticket_id: int) -> Iterator[None]:
    """One writer of a ticket's pull request at a time, across processes."""
    key, token = f"{_LEASE_PREFIX}{ticket_id}", uuid.uuid4().hex
    if not tracker.claim_app_state(key, token, stale_after=_LEASE_STALE_SECONDS):
        raise Refused("a pull request for this ticket is being opened now")
    try:
        yield
    finally:
        tracker.delete_app_state(key, expected=token)


def _attempt(ticket_id: int, settings: Any) -> Result:
    """:func:`_open`, one at a time for a ticket, with a failure noted on it."""
    if settings is None:
        from .config import settings as _default
        settings = _default
    with lease(ticket_id):
        ticket = tracker.get_backlog_item(ticket_id) or {}
        try:
            return _open(ticket_id, settings)
        except Exception as exc:
            reason = github_sync.redact(" ".join(str(exc).split()))[:400]
            log.warning("no pull request for ticket %s: %s", ticket_id, reason)
            # A refusal of a ticket that is not finished is not part of its history.
            if ticket.get("status") == tickets.DONE and enabled(
                    ticket.get("project_path") or ""):
                tickets.note(ticket_id, ACTOR, f"{_FAILED} {reason}")
            raise Refused(reason) from exc


def keep_mergeable(project_path: str) -> list[int]:
    """Correct the open pull requests whose only conflict is in the lessons.

    Run after a fetch, by the periodic check and `eng-crew sync`. Returns the
    tickets whose branch got the default branch merged into it. Never raises.
    """
    updated: list[int] = []
    if not enabled(project_path):
        return updated
    base = github_sync.default_ref(project_path)
    if not base:
        return updated
    for run in tracker.list_pull_request_runs(project_path):
        ticket_id = int(run["ticket_id"])
        try:
            branch = str(run.get("pr_branch") or "")
            # A shipped ticket's pull request is merged: nothing to ask about.
            if (not branch.startswith(REMOTE_PREFIX)
                    or (tracker.get_backlog_item(ticket_id) or {}).get("status")
                    != tickets.DONE):
                continue
            head = git_skill.rev_parse(project_path, f"refs/remotes/origin/{branch}")
            if (not head or git_skill.is_contained_in(project_path, head, base)
                    or git_skill.merges_cleanly(project_path, base, head) is not False):
                continue
            tip = lessons.mergeable(project_path, head, base)
            if tip == head:
                continue
            session = github_sync._Session(project_path)
            pull = session.api(f"repos/{session.repo.name}/pulls/{run['pr_number']}")
            if pull.get("state") != "open":
                continue
            _push(project_path, session, tip, branch)
            updated.append(ticket_id)
            tickets.note(ticket_id, lessons.ACTOR,
                         f"{lessons.NOTE_PREFIX} merged {base.removeprefix('origin/')} into "
                         f"the pull request branch, to keep both lessons")
        except Exception as exc:
            log.warning("could not keep the pull request of ticket %s mergeable: %s",
                        ticket_id, redact(str(exc)))
    return updated


def open_pull_request(ticket_id: int, actor: str, *, settings: Any = None) -> Result:
    """A person asking for a done ticket's pull request. Raises :class:`Refused`."""
    who = (actor or "").strip()
    if not who or who.lower() in tickets.ROBOTS:
        raise Refused(f"only a person can ask for a pull request — {actor!r} is not one")
    if not tracker.get_backlog_item(ticket_id):
        raise Refused(f"no ticket {ticket_id}")
    return _attempt(ticket_id, settings)


# ── By itself ─────────────────────────────────────────────────────────────────

_PENDING: set[threading.Thread] = set()
_PENDING_LOCK = threading.Lock()
_OPENING: set[int] = set()


def opening(ticket_id: int) -> bool:
    """Whether this process is opening this ticket's pull request now."""
    return ticket_id in _OPENING


def on_done(ticket_id: int, *, settings: Any = None) -> None:
    """A ticket just reached done. Never raises, and holds nothing up.

    Only work the gate passed and the reviewer approved opens by itself. The
    push runs on a thread that is not a daemon, so a CLI build waits for it.
    """
    try:
        ticket = tracker.get_backlog_item(ticket_id) or {}
        if not enabled(ticket.get("project_path") or ""):
            return
        run = tracker.get_ticket_run(ticket_id) or {}
        if run.get("status") != "completed" or _review_of(ticket_id) not in (
                "approve", "partial"):
            return

        def work() -> None:
            try:
                _attempt(ticket_id, settings)
            except Refused:
                pass                                # noted on the ticket
            except Exception as exc:                # pragma: no cover
                log.warning("pull request for ticket %s: %s", ticket_id,
                            github_sync.redact(str(exc)))
            finally:
                _OPENING.discard(ticket_id)
                tracker.close_connection()

        _OPENING.add(ticket_id)
        thread = threading.Thread(target=work, name="eng-crew-pull-request")
        with _PENDING_LOCK:
            _PENDING.difference_update([t for t in _PENDING if not t.is_alive()])
            _PENDING.add(thread)
        thread.start()
    except Exception as exc:                        # pragma: no cover
        log.warning("pull request for ticket %s: %s", ticket_id,
                    github_sync.redact(str(exc)))


def wait(timeout: float | None = None) -> bool:
    """Block until every automatic pull request is done. True if none are left."""
    with _PENDING_LOCK:
        threads = list(_PENDING)
    for thread in threads:
        thread.join(timeout)
    return not any(t.is_alive() for t in threads)
