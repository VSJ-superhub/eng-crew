"""The daily job that removes spent build worktrees.

Once every ``ENG_CREW_WORKTREE_CLEANUP_INTERVAL_HOURS`` (24; 0 is off) the
dashboard goes through every registered project and removes a build worktree
only when all of this is shown to be true: eng-crew made it, no active,
starting or paused run uses it, it has no uncommitted files, it is more than 24
hours old, and its work is on the project's default branch or its run finished
with no changes. A condition that cannot be checked keeps the worktree. Only
the directory goes: no branch is ever deleted.

"Active or starting" is :mod:`eng_crew.worktree_claims`, the check every other
delete path makes. A paused run that has no process holding a claim (a Claude
usage limit) is read from its run row.

When it last ran is one row of ``app_state``, claimed atomically, so several
processes and restarts share one run per interval, and a dashboard that was off
when the job was due runs it at its next start.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import git_skill, shipping, tracker, usage_limit, worktree_claims

log = logging.getLogger(__name__)

#: A worktree younger than this is kept.
MIN_AGE_SECONDS = 24 * 3600.0
#: The ``app_state`` row saying when the job last ran.
LAST_RUN_KEY = "worktree_cleanup.last_run"
#: How often the dashboard asks whether the job is due.
CHECK_SECONDS = 600.0

#: Run statuses that wait to go on, and ones that have not ended at all.
_PAUSED = ("paused", "awaiting_approval", "awaiting_clarification")
_UNFINISHED = (*_PAUSED, "running", usage_limit.RUN_STATUS)
#: The detached checkouts eng-crew makes (the verification gate's scratch ones).
_SCRATCH_NAME = re.compile(r"^redphase-\d+$")


@dataclass
class Spent:
    """A worktree the job removed, or in a dry run would remove."""
    path: str
    branch: str
    reason: str


def _settings(settings: Any = None) -> Any:
    if settings is None:
        from .config import settings as current
        return current
    return settings


def _record(settings: Any, message: str, level: int = logging.INFO) -> None:
    """Log it, and keep it in ``<data dir>/logs/worktree_cleanup.log``.

    The file is what makes a removal findable: the dashboard configures no
    handler that would show an INFO line.
    """
    log.log(level, message)
    try:
        path = Path(settings.data_dir) / "logs" / "worktree_cleanup.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as out:
            out.write(f"{datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ} {message}\n")
    except OSError as exc:
        log.warning("could not write the worktree cleanup log: %s", exc)


# ── One worktree ──────────────────────────────────────────────────────────────

def _made_by_eng_crew(root: Path, path: Path, branch: str, settings: Any) -> bool:
    """Where eng-crew puts its worktrees, under the name eng-crew gives them."""
    parents = [git_skill.default_worktree_dir(root)]
    if settings.worktree_dir:
        parents.append(Path(settings.worktree_dir).expanduser())
    if path.parent not in [p.resolve() for p in parents]:
        return False
    if not branch:
        return _SCRATCH_NAME.match(path.name) is not None
    if path.name != branch.replace("/", "_"):
        return False
    return (branch.startswith((f"{settings.branch_prefix}/", "eng-crew/"))
            or bool(tracker.get_branch_runs(branch)))


def _paused(run: dict[str, Any]) -> bool:
    """Whether this run, the newest on its branch, still waits to go on."""
    if run.get("status") in _PAUSED:
        return True
    if run.get("status") != usage_limit.RUN_STATUS:
        return False
    if not run.get("ticket_id"):
        return True
    latest = tracker.get_ticket_run(int(run["ticket_id"])) or {}
    # The pause is over once the ticket builds somewhere else. A later run with
    # no branch yet is a build that may be about to continue in this worktree.
    return not latest.get("git_branch") or latest["git_branch"] == run.get("git_branch")


def _why_spent(root: Path, project_path: str, path: Path, branch: str) -> str | None:
    """Why this claimed worktree is no longer needed, or None to keep it.

    Raising keeps it too: every answer here has to be a definite yes.
    """
    if not (path / ".git").is_file():
        return None
    if git_skill.worktree_status(root, path)["dirty"]:
        return None
    changed = max(path.stat().st_mtime, (path / ".git").stat().st_mtime)
    if time.time() - changed <= MIN_AGE_SECONDS:
        return None

    runs = tracker.get_branch_runs(branch) if branch else []
    if any(_paused(run) for run in runs):
        return None

    head = git_skill.rev_parse(path, "HEAD")
    if not head:
        return None
    for ref in shipping.default_refs(project_path):
        if (git_skill.is_contained_in(root, head, ref)
                or git_skill.adds_nothing(root, head, ref)):
            return f"its work is in {ref}"

    if (runs and all(r.get("finished_at") and r.get("status") not in _UNFINISHED
                     for r in runs)
            and git_skill.never_committed(root, branch)):
        return f"run {max(r['id'] for r in runs)} finished with no changes"
    return None


# ── One project, then all of them ─────────────────────────────────────────────

def cleanup_project(project_path: str | Path, *, settings: Any = None,
                    dry_run: bool = False) -> list[Spent]:
    """Remove this project's spent worktrees. ``dry_run`` only lists them.

    Raises when the project cannot be read; one worktree that cannot be checked
    or removed is logged and kept.
    """
    cfg = _settings(settings)
    project_path = str(project_path)
    if not git_skill.is_git_repo(project_path):
        return []
    root = git_skill.repo_root(project_path).resolve()
    # Every project checkout, so none is ever removed, even one that is itself a
    # worktree in the place eng-crew uses.
    checkouts = [Path(p["project_path"]).expanduser().resolve()
                 for p in tracker.list_projects(active_only=False)]

    found: list[Spent] = []
    # git lists the main checkout first.
    for entry in git_skill.list_worktrees(root)[1:]:
        path = Path(entry["path"]).resolve()
        branch = entry.get("branch") or ""
        try:
            if (path == root or not path.is_dir()
                    or any(c == path or path in c.parents for c in checkouts)
                    or not _made_by_eng_crew(root, path, branch, cfg)):
                continue
            # Held while looking and deleting, so no run can take it up between.
            claim = worktree_claims.claim(root, path)
            if claim is None:
                continue
            try:
                reason = _why_spent(root, project_path, path, branch)
                if not reason:
                    continue
                if not dry_run:
                    git_skill.remove_worktree(root, path)
                    _record(cfg, f"removed worktree {path} (branch {branch or 'none'}): {reason}")
                found.append(Spent(str(path), branch, reason))
            finally:
                claim.release()
        except Exception as exc:
            _record(cfg, f"kept worktree {path}: {exc}", logging.WARNING)
    return found


def cleanup_all(settings: Any = None) -> list[Spent]:
    """The job itself: every registered project, a failure in one kept to it."""
    cfg = _settings(settings)
    removed: list[Spent] = []
    for project in tracker.list_projects():
        path = project.get("project_path") or ""
        try:
            removed += cleanup_project(path, settings=cfg)
        except Exception as exc:
            _record(cfg, f"cleanup of {path} failed: {exc}", logging.WARNING)
    _record(cfg, f"daily worktree cleanup removed {len(removed)} worktree(s)")
    return removed


def _interval_seconds(settings: Any) -> float:
    return max(0.0, float(settings.worktree_cleanup_interval_hours)) * 3600.0


def run_if_due(settings: Any = None) -> list[Spent] | None:
    """Run the job if nobody has in this interval. None: not due, or off."""
    cfg = _settings(settings)
    interval = _interval_seconds(cfg)
    if not interval:
        return None
    # Claimed before the work: of two processes exactly one gets it.
    now = f"{datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ}"
    if not tracker.claim_app_state(LAST_RUN_KEY, now, stale_after=interval):
        return None
    return cleanup_all(cfg)


# ── The dashboard's thread ────────────────────────────────────────────────────

_poller: threading.Thread | None = None
_poller_stop = threading.Event()


def start_poller(settings: Any = None) -> threading.Thread | None:
    """Run the job when due, on a daemon thread. Idempotent; None when off.

    It asks at once, which is how a day missed while nothing ran is made up.
    """
    global _poller, _poller_stop
    cfg = _settings(settings)
    interval = _interval_seconds(cfg)
    if not interval:
        return None
    if _poller is not None and _poller.is_alive() and not _poller_stop.is_set():
        return _poller
    stop = _poller_stop = threading.Event()

    def loop() -> None:
        try:
            while not stop.is_set():
                try:
                    run_if_due(cfg)
                except Exception as exc:
                    _record(cfg, f"daily worktree cleanup failed: {exc}", logging.WARNING)
                stop.wait(min(CHECK_SECONDS, interval))
        finally:
            tracker.close_connection()

    _poller = threading.Thread(target=loop, name="eng-crew-worktree-cleanup", daemon=True)
    _poller.start()
    return _poller


def stop_poller() -> None:
    """Ask the thread to finish. Returns without waiting for it."""
    _poller_stop.set()
