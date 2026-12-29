"""Noticing that a ticket's work has landed, and shipping the ticket for it.

A run leaves its output on a branch. Somebody merges that branch into the
project's main branch by hand, and that is the moment the work is live — but
nothing told the tracker, so the ticket sat in ``in_review`` for ever holding
a WIP slot the queue could never get back. The queue then refused new work on
behalf of tickets that were finished weeks ago.

This module is the missing observation. For every ticket of a project that is
in flight or done, it asks git one question: has this ticket's work reached
the default branch? Two answers count, because there are two ways a branch
lands:

  - the run's commit is reachable from the default branch (a merge, fast
    forward or not), or
  - a commit on the default branch carries the run's commit line
    (:mod:`eng_crew.run_marker`), which is what survives a squash merge or a
    cherry-pick. The run's random marker identifies it, so another computer's
    run with the same number is not mistaken for it.

Either way the ticket is walked up the lifecycle to ``shipped`` through
:func:`eng_crew.tickets.move`, so the retro, the history and every other rule
hanging off that transition happen exactly as they do when a person ships it
from the dashboard. The actor is ``system`` and the note names the commit: the
merge was a person's act, and the record says which commit was the evidence.

It is read-only about git and best-effort about everything: a project that is
not a repository, a repository with no main branch, or a git command that
fails is skipped with a log line and changes no ticket. And it is
rate-limited — :func:`sweep` is called from the ticket listings every surface
reads, which must not mean a git process per page load.
"""
from __future__ import annotations

import logging
import os
import time
from collections.abc import Mapping
from typing import Any

from . import git_skill, github_sync, pull_requests, run_marker, tickets

log = logging.getLogger(__name__)

#: The branch names that mean "the project's trunk", in the order they are
#: tried. Each is looked for locally and then on ``origin``.
DEFAULT_BRANCHES: tuple[str, ...] = ("main", "master")

#: Statuses whose work may already have been merged: a ticket whose run has
#: landed and which is waiting on a review, on QA, or on somebody to ship it.
#: Anything earlier has no finished work to find.
SHIPPABLE: tuple[str, ...] = (tickets.IN_REVIEW, tickets.IN_QA, tickets.DONE)

#: Who the shipping move is credited to. A person did the merging; eng-crew
#: only noticed, which is what "system" says.
ACTOR = "system"

#: How long one project's answer is good for. A page load must not run git.
CHECK_INTERVAL_SECONDS = 60.0

_checked_at: dict[str, float] = {}


def _key(project_path: str) -> str:
    """One project, however its path is spelled."""
    return os.path.normcase(os.path.normpath(str(project_path or "")))


def forget(project_path: str | None = None) -> None:
    """Drop the rate limiter's memory, so the next sweep really runs.

    For the CLI (an on-demand check must not be silently skipped) and for
    tests, which cannot wait a minute between assertions.
    """
    if project_path is None:
        _checked_at.clear()
    else:
        _checked_at.pop(_key(project_path), None)


def check_interval(settings: Any = None) -> float:
    if settings is None:
        from .config import settings as _settings
        settings = _settings
    return max(0.0, float(getattr(settings, "shipped_check_interval_seconds",
                                  CHECK_INTERVAL_SECONDS)))


def default_refs(project_path: str) -> list[str]:
    """The refs this project's work lands on: main or master, local and origin.

    Both copies of the trunk, not the first one found: a branch merged on
    GitHub is on ``origin/main`` long before anybody pulls it into ``main``.
    Empty when the repository has neither — a project whose trunk eng-crew
    cannot name is one it must not draw conclusions about.
    """
    from . import tracker

    names: list[str] = []
    try:
        project = tracker.get_project_by_path(project_path) or {}
    except Exception:                                   # pragma: no cover
        project = {}
    configured = str(project.get("default_branch") or "").strip()
    if configured:
        names.append(configured)
    names += [n for n in DEFAULT_BRANCHES if n not in names]

    found: list[str] = []
    for name in names:
        found = [ref for ref in (name, f"origin/{name}")
                 if git_skill.rev_parse(project_path, ref)]
        if found:
            break
    # A pull request is merged into the default branch GitHub names, whatever
    # it is called.
    if pull_requests.enabled(project_path):
        ref = github_sync.default_ref(project_path)
        if ref and ref not in found:
            found.append(ref)
    return found


def landed_runs(project_path: str, branch_ref: str,
                runs: Mapping[int, str]) -> dict[int, str]:
    """Which of these runs have a commit on ``branch_ref``, and which commit.

    ``runs`` maps each run id to its stored marker, "" for a run recorded
    before markers. One git search for the whole sweep, not one per ticket: a
    dashboard poll is waiting on this. The run's commit is identified by its
    commit line rather than by its branch's tip, which also settles the awkward
    case of a run that made a branch and committed nothing — its branch tip
    *is* a trunk commit, and asking about reachability alone would read that
    as merged.
    """
    wanted = {int(i): str(marker or "")
              for i, marker in runs.items() if int(i or 0) > 0}
    if not wanted:
        return {}
    found: dict[int, str] = {}
    patterns = [run_marker.search_pattern(i, m) for i, m in wanted.items()]
    for sha, message in git_skill.search_commits(
            project_path, branch_ref, patterns):
        for run_id, marker in wanted.items():
            # Newest first, so the first commit matching a run is the one that
            # landed it; a later cherry-pick of the same work does not displace
            # it in the record.
            if run_id not in found and run_marker.matches(message, run_id, marker):
                found[run_id] = sha
    return found


def ship(ticket_id: int, commit: str, branch_ref: str, *,
         settings: Any = None) -> bool:
    """Walk a ticket up the lifecycle to ``shipped``, naming the commit.

    Through :func:`eng_crew.tickets.move`, one legal step at a time, so a
    ticket shipped this way has the same history — and fires the same retro
    and the same notification — as one a person shipped by hand.
    """
    from . import tracker

    note = f"merged into {branch_ref} as {commit[:12]}"
    for _ in range(len(SHIPPABLE) + 1):
        ticket = tracker.get_backlog_item(ticket_id) or {}
        status = ticket.get("status") or tickets.BACKLOG
        if status == tickets.SHIPPED:
            return True
        nxt = {
            tickets.IN_REVIEW: tickets.IN_QA,
            tickets.IN_QA: tickets.DONE,
            tickets.DONE: tickets.SHIPPED,
        }.get(status)
        if not nxt:
            return False
        try:
            tickets.move(ticket_id, nxt, ACTOR, note,
                         settings=settings, human_act=True)
        except tickets.TransitionRefused as exc:
            log.warning("could not ship ticket %s: %s", ticket_id, exc)
            return False
    return False


def check_project(project_path: str, *, settings: Any = None) -> list[dict[str, Any]]:
    """Ship every ticket of this project whose work is on the default branch.

    Returns one record per ticket shipped. Never raises: a project eng-crew
    cannot read is skipped, loudly in the log and silently in the tracker.
    """
    from . import tracker

    path = str(project_path or "")
    if not path:
        return []
    try:
        if not git_skill.is_git_repo(path):
            log.info("shipped check skipped for %s: not a git repository", path)
            return []
        refs = default_refs(path)
        if not refs:
            log.info("shipped check skipped for %s: no main or master branch", path)
            return []
        candidates = [
            t for t in tracker.list_project_tickets(path)
            if (t.get("status") or tickets.BACKLOG) in SHIPPABLE
            # A person's correction stands: it is not undone because an old
            # commit is still on the trunk.
            and not tickets.set_by_hand(int(t["id"]))
        ]
        # The runs of every candidate, asked about in one git search: a
        # dashboard request is waiting on this, and a search of the trunk per
        # ticket would be a process per card.
        runs_of: dict[int, list[int]] = {}
        markers: dict[int, str] = {}
        for t in candidates:
            runs = tracker.get_ticket_runs(int(t["id"]))
            runs_of[int(t["id"])] = [int(r.get("id") or 0) for r in runs]
            markers.update({int(r.get("id") or 0):
                            str(r.get("commit_marker") or "") for r in runs})
        landed: dict[int, tuple[str, str]] = {}
        for ref in refs:
            for run_id, sha in landed_runs(path, ref, markers).items():
                landed.setdefault(run_id, (sha, ref))
    except Exception as exc:
        log.warning("shipped check skipped for %s: %s", path, exc)
        return []

    shipped: list[dict[str, Any]] = []
    for ticket in candidates:
        ticket_id = int(ticket["id"])
        # Newest run first: the last attempt is the one that counts, but an
        # earlier one whose work was merged is evidence too.
        hit = next((landed[i] for i in reversed(runs_of[ticket_id])
                    if i in landed), None)
        if not hit:
            continue
        commit, branch_ref = hit
        if ship(ticket_id, commit, branch_ref, settings=settings):
            log.info("ticket %s shipped: its work is on %s as %s",
                     ticket_id, branch_ref, commit[:12])
            shipped.append({
                "ticket_id": ticket_id,
                "title": str(ticket.get("title") or ""),
                "commit": commit,
                "branch": branch_ref,
            })
    return shipped


def sweep(project_path: str, *, force: bool = False,
          settings: Any = None) -> list[dict[str, Any]]:
    """The rate-limited check, for the listings that call it by themselves.

    Called where a project's tickets are listed (the board, the queue, the
    roadmap, the dashboard) and before each pull of autopilot's periodic check,
    so a ticket merged by hand frees its slot without anybody running a command.
    At most one git check per project per
    ``ENG_CREW_SHIPPED_CHECK_INTERVAL_SECONDS``,
    because a dashboard poll must not mean a git process.
    """
    path = str(project_path or "")
    if not path:
        return []
    now = time.monotonic()
    key = _key(path)
    if not force:
        last = _checked_at.get(key)
        if last is not None and now - last < check_interval(settings):
            return []
    # Recorded before the check, not after: a slow or failing check must not
    # let a second caller start another one behind it.
    _checked_at[key] = now
    return check_project(path, settings=settings)
