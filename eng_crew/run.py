"""High-level run helpers — wraps pipeline.run_pipeline for dashboard and CLI use."""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from . import verify
from .config import load_settings
from .pipeline import run_pipeline
from .state import TeamState

log = logging.getLogger(__name__)


def run_task(
    task: str,
    project_path: str,
    claude_md_path: str = "",
    *,
    settings=None,
    run_id: int | None = None,
) -> TeamState:
    """Run a single task end-to-end. Blocking.

    ``run_id`` lets a caller (e.g. the Discord bot) pre-create the run row so
    it can bridge the HITL approval gate via tracker.set_hitl_decision while
    the pipeline polls with tracker.get_hitl_decision.
    """
    cfg = settings or load_settings()
    return run_pipeline(task=task, project_path=project_path, settings=cfg, run_id=run_id)


def run_project(
    goal: str,
    project_id: int,
    project_path: str,
    claude_md_path: str = "",
    plan_id: Optional[int] = None,
    *,
    settings=None,
) -> list[dict]:
    """Plan a project: decompose the goal into tickets. Does not build anything.

    Returns the tickets created. Building is a separate step — pull a ticket off
    the queue with :func:`run_ticket`.
    """
    from .planning import plan_project

    cfg = settings or load_settings()
    return plan_project(
        goal=goal,
        project_id=project_id,
        project_path=project_path,
        claude_md_path=claude_md_path,
        plan_id=plan_id,
        settings=cfg,
    )


def run_ticket(ticket_id: int, *, actor: str = "queue", log_path: str | None = None,
               base_branch: str | None = None, settings=None,
               resume_of: int | None = None) -> TeamState | None:
    """Build one ticket. Blocking.

    The task handed to the pipeline is the ticket itself — title, description,
    and acceptance criteria — and the run row is linked back to the ticket, so
    the ticket's history shows every run that attempted it. Moving the ticket to
    in_progress goes through the lifecycle, which means the WIP limit is
    enforced here too: over the limit, nothing is launched. A caller that
    already claimed the ticket (the dashboard does, so it can refuse over-limit
    requests with an HTTP error) finds it in_progress and keeps it there.

    ``base_branch`` stacks the ticket's run on that ref instead of the project
    checkout's HEAD, the same as a plain task run. Left out, the base is worked
    out from the ticket's prerequisites (:mod:`eng_crew.basing`): a prerequisite
    that is done but whose branch nobody has merged is still work this build
    must start from, or it would be built again. This is where every surface
    resolves it, because `eng-crew ticket <id>` is what all of them launch.

    A Claude usage limit that stops the run is a pause, not a failure: the run
    is recorded as paused, the ticket goes back to ``ready`` and autopilot waits
    for the reset time (:func:`_pause_for_usage_limit`). The next build of the
    ticket continues in the worktree that run left, on the same branch.

    ``resume_of`` is the run :func:`resume_run` is resuming. That caller never
    holds a claim, so the move to in_progress is always made, and a ticket that
    is building by now refuses it.
    """
    from . import basing, github_sync, tickets, tracker, usage_limit

    cfg = settings or load_settings()
    ticket = tracker.get_backlog_item(ticket_id)
    if not ticket:
        log.warning("run_ticket: no ticket %s", ticket_id)
        return None

    # A ticket another run is still building is not built twice: the CLI used
    # to find it in_progress, keep it there and race a second worktree beside
    # the first (#100794). Every surface launches this, so it is refused here.
    tickets.refuse_second_build(ticket_id)

    # Ask GitHub what blocks an imported ticket now. A caller that holds the
    # claim asked just before it took it.
    if ticket["status"] != tickets.IN_PROGRESS:
        github_sync.refresh_ticket(ticket_id)

    # Unfinished prerequisites next: that refusal is the lifecycle's, and
    # there is nothing to base on until they are done. Then the base itself —
    # before the claim, so a ticket whose prerequisites cannot be combined
    # stays exactly where it is, with the conflict named.
    unmet = tickets.unmet_prerequisites(ticket)
    if unmet:
        raise tickets.Blocked(ticket_id, unmet)
    paused = None if base_branch else _paused_run(ticket_id)
    try:
        if paused:
            # Where the paused run started is where its worktree's work is
            # based; re-resolving could pick a base that worktree is not on.
            recorded = (paused.get("base_branch") or "").strip()
            base = basing.Base(
                ref=None if recorded in ("", "HEAD") else recorded,
                reason=(f"continues run {paused['id']}, which a Claude usage limit "
                        f"paused, in its worktree on {paused['git_branch']}"),
            )
        else:
            base = basing.resolve_base(ticket, explicit_base=base_branch or "")
    except basing.ConflictingPrerequisites as exc:
        # Recorded on the ticket on the way out, which is what tells somebody
        # (eng_crew.notify) that a `/resolve` is waiting to be run. A surface
        # that pre-flighted with ensure_buildable has already recorded it and
        # never gets here.
        basing.record_conflict(exc)
        raise

    if resume_of is not None or ticket["status"] != tickets.IN_PROGRESS:
        tickets.move(ticket_id, tickets.IN_PROGRESS, actor, "build started", settings=cfg)

    task = tickets.task_text(ticket)
    project_path = ticket["project_path"]
    previous = tracker.get_ticket_run(ticket_id)
    run_id = tracker.create_run(task, project_path, log_path=log_path, ticket_id=ticket_id)
    if previous:
        # A paused run this build carries on from is not paused any more.
        tracker.mark_run_resumed(previous["id"], run_id)
    tracker.update_backlog_item(ticket_id, run_id=run_id)
    tracker.update_run_base(run_id, base.ref or "HEAD", base.reason)
    log.info("ticket %s builds on %s (%s)", ticket_id, base.ref or "HEAD", base.reason)

    try:
        state = run_pipeline(
            task=task, project_path=project_path, settings=cfg, run_id=run_id,
            base_branch=base.ref,
            # Which part of the product this is. A security area makes the
            # build's sessions think harder (eng_crew.models.effort_for).
            ticket_area=tickets.normalize_area(ticket.get("area")),
            resume_branch=(paused or {}).get("git_branch") or None,
        )
    except Exception as exc:
        limit = usage_limit.find(exc)
        if limit:
            _pause_for_usage_limit(ticket_id, run_id, actor, limit, exc, cfg)
            return None
        _close_open_run(run_id, exc)
        _settle_ticket(ticket_id, tickets.REJECTED, actor, f"run {run_id} raised")
        raise

    status = tracker.get_run_detail(run_id)
    landed = bool(status) and status["status"] in ("completed", "unverified")
    note = f"run {run_id} finished as {status['status'] if status else 'unknown'}"
    slow = verify.time_limit_of(str((status or {}).get("final_summary") or ""))
    if slow and not landed:
        note += f" — a check {slow}"
    _settle_ticket(
        ticket_id,
        tickets.IN_REVIEW if landed else tickets.REJECTED,
        actor,
        note,
    )
    if landed:
        _review_ticket(ticket_id, run_id, state, cfg)
    return state


def _paused_run(ticket_id: int) -> dict[str, Any] | None:
    """The ticket's latest run, if a usage limit paused it and its branch is known."""
    from . import tracker, usage_limit

    try:
        run = tracker.get_ticket_run(ticket_id)
    except Exception:
        return None
    if run and run.get("status") == usage_limit.RUN_STATUS and run.get("git_branch"):
        return run
    return None


def _pause_for_usage_limit(ticket_id: int, run_id: int, actor: str, limit: str,
                           exc: BaseException, settings: Any) -> None:
    """A usage limit stopped the run. Pause, and put the ticket back. Never raises.

    The pause comes first: putting the ticket back frees a WIP slot, and a freed
    slot is what makes autopilot pull — which must find itself paused.
    """
    from . import autopilot, tickets, tracker, usage_limit

    # A pipeline that never got as far as its own handler leaves the run open.
    run = tracker.get_run_detail(run_id) or {}
    if run.get("status") != usage_limit.RUN_STATUS:
        tracker.finish_run(run_id, status=usage_limit.RUN_STATUS,
                           final_summary=f"Paused by a Claude usage limit: {limit}")

    autopilot.pause_for_usage_limit(limit, ticket_id=ticket_id, settings=settings)

    until = usage_limit.reset_at(limit, settings=settings)
    worktree = getattr(exc, "worktree_path", None)
    note = (f"{usage_limit.NOTE_PREFIX} run {run_id} paused — {limit}. "
            f"Resets {usage_limit.describe(until, usage_limit.zone_named_in(limit), settings)}.")
    if worktree:
        note += f" The next build continues in {worktree}."
    try:
        tickets.move(ticket_id, tickets.READY, actor, note, settings=settings)
    except tickets.TransitionRefused as refused:
        # Not readyable (no criteria, a concurrent move): out of flight anyway.
        log.warning("ticket %s could not go back to ready: %s", ticket_id, refused)
        _settle_ticket(ticket_id, tickets.BACKLOG, actor, note)
    except Exception:
        log.exception("ticket %s was not put back after a usage limit", ticket_id)
    log.warning("ticket %s paused by a Claude usage limit (run %s)", ticket_id, run_id)


def _review_ticket(ticket_id: int, run_id: int, state, settings) -> None:
    """Hand the landed run to the independent reviewer. Never raises.

    The build already happened; a reviewer that cannot be reached or is not
    configured must leave the ticket awaiting review rather than lose the run.
    """
    from . import review

    try:
        # The diff is read from the run's branch, measured against the base
        # the run was built on (runs.base_branch) — not from the state.
        verdict = review.review_ticket(ticket_id, run_id, settings=settings)
    except review.ReviewUnavailable as exc:
        log.warning("ticket %s was not reviewed: %s", ticket_id, exc)
    except Exception:
        log.exception("reviewing ticket %s failed", ticket_id)
    else:
        if verdict:
            log.info(
                "ticket %s review: %s -> %s", ticket_id, verdict["verdict"], verdict["status"]
            )


def _settle_ticket(ticket_id: int, to_status: str, actor: str, note: str) -> None:
    """Move a ticket off in_progress once its run is over. Never raises — the
    run already happened, and a refused transition must not mask its result."""
    from . import tickets

    try:
        tickets.move(ticket_id, to_status, actor, note)
    except tickets.TransitionRefused as exc:
        log.warning("ticket %s stayed put after its run: %s", ticket_id, exc)


def _close_open_run(run_id: int, exc: BaseException) -> None:
    """Record a run that raised before the pipeline could, as failed."""
    from . import tracker

    run = tracker.get_run_detail(run_id) or {}
    if not run.get("finished_at"):
        tracker.finish_run(run_id, status="failed", final_summary=str(exc))


# ── Resume ────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Resume:
    """What a resume did. False when it was refused or failed; ``detail`` says why."""

    ok: bool
    detail: str
    run_id: int | None = None   # the run that continues the work

    def __bool__(self) -> bool:
        return self.ok


def resume_refusal(run_id: int, *, settings: Any = None) -> str:
    """Why this run cannot be resumed now, or "". Starts nothing."""
    from . import basing, budget, github_sync, tickets, tracker, usage_limit

    cfg = settings or load_settings()
    run = tracker.get_run_detail(run_id)
    if not run:
        return f"run {run_id} not found"
    status = run.get("status") or ""

    ticket = None
    if run.get("ticket_id"):
        ticket_id = int(run["ticket_id"])
        ticket = tracker.get_backlog_item(ticket_id)
        if not ticket:
            return f"run {run_id} belongs to ticket {ticket_id}, which does not exist"
        current = ticket.get("status") or tickets.BACKLOG
        if current == tickets.IN_PROGRESS:
            return f"ticket {ticket_id} is already building"
        if current in (tickets.DONE, tickets.SHIPPED):
            return f"ticket {ticket_id} is already {current}"
        if current in tickets.IN_FLIGHT:
            return (f"ticket {ticket_id} is {tickets.status_label(current).lower()} — "
                    f"its build is over")
        latest = tracker.get_ticket_run(ticket_id) or {}
        if latest.get("id") != run_id:
            return (f"run {latest.get('id')} of ticket {ticket_id} replaced run "
                    f"{run_id} — resume run {latest.get('id')} instead")

    if status == usage_limit.RESUMED_STATUS and not ticket:
        return f"run {run_id} was already resumed — resume the run that continued it"
    if (status in ("running", "awaiting_approval")
            or (status == "paused" and tracker.is_pause_requested(run_id))):
        return (f"run {run_id} is still {status.replace('_', ' ')} — cancel it first "
                f"if its process is gone")
    if not ticket:
        return ""

    # What a build of the ticket would refuse, asked before anything changes.
    ticket_id = int(ticket["id"])
    github_sync.refresh_ticket(ticket_id)
    unmet = tickets.unmet_prerequisites(ticket)
    if unmet:
        return (f"ticket {ticket_id} is blocked by "
                f"{tickets.describe_prerequisites(unmet)} — finish them first")
    if not (ticket.get("acceptance_criteria") or "").strip():
        return f"ticket {ticket_id} has no acceptance criteria — it cannot be built"
    spend = budget.status(ticket_id, cfg)
    if spend and spend.get("exhausted"):
        return (f"ticket {ticket_id} has spent ${spend['spent_usd']:.2f} of its "
                f"${spend['budget_usd']:.2f} budget — raise it "
                f"(`eng-crew budget {ticket_id} <amount>`) and resume again")
    wip = tickets.wip(ticket.get("project_path") or "", cfg)
    if wip["slots"] <= 0:
        return (f"WIP limit reached ({wip['in_flight']}/{wip['limit']} in flight) — "
                f"finish something before resuming ticket {ticket_id}")
    # One build per project at a time: runs share the project's checkout.
    active = tracker.get_active_runs_for_project(ticket.get("project_path") or "")
    if any(other["id"] != run_id for other in active):
        return "a run is already active for this project"
    if status != usage_limit.RUN_STATUS:
        try:
            basing.ensure_buildable(ticket)
        except basing.ConflictingPrerequisites as exc:
            return str(exc)
    return ""


def resume_run(run_id: int, clarification_answer: str = "", *, actor: str = "user",
               settings: Any = None, log_path: str | None = None, detach: bool = False) -> Resume:
    """Resume an earlier run. The one function behind the CLI, MCP and dashboard.

    A resumed run of a ticket is a build of that ticket (:func:`run_ticket`): the
    same claim, WIP limit, budget, lifecycle, review and QA. A run a usage limit
    paused continues in the worktree it left. A refusal starts nothing and says
    why. Blocking, unless ``detach``: then the refusals are checked here and the
    resume runs in a process of its own.
    """
    cfg = settings or load_settings()
    reason = resume_refusal(run_id, settings=cfg)
    if reason:
        return Resume(False, f"{reason}; nothing was started")
    if detach:
        return _launch_resume(run_id)

    from . import tracker

    run = tracker.get_run_detail(run_id) or {}
    if run.get("ticket_id"):
        return _resume_ticket(int(run["ticket_id"]), run_id, actor, log_path, cfg)
    return _resume_plain(run, log_path, cfg)


def _resume_ticket(ticket_id: int, run_id: int, actor: str,
                   log_path: str | None, cfg: Any) -> Resume:
    from . import basing, tickets, tracker

    ticket = tracker.get_backlog_item(ticket_id) or {}
    try:
        if ticket.get("status") in (tickets.BACKLOG, tickets.REJECTED):
            tickets.move(ticket_id, tickets.READY, actor,
                         f"approved to resume run {run_id}", settings=cfg)
        run_ticket(ticket_id, actor=actor, log_path=log_path, settings=cfg,
                   resume_of=run_id)
    except (tickets.TransitionRefused, basing.ConflictingPrerequisites) as exc:
        return Resume(False, f"{exc}; nothing was started")
    except Exception as exc:
        log.error("resume_run(%s) failed: %s", run_id, exc)
        new = tracker.get_ticket_run(ticket_id) or {}
        return Resume(False, f"resumed run {new.get('id')} failed: {exc}", new.get("id"))
    return _outcome(int((tracker.get_ticket_run(ticket_id) or {})["id"]))


def _resume_plain(run: dict[str, Any], log_path: str | None, cfg: Any) -> Resume:
    """Resume a run nobody filed a ticket for."""
    from . import autopilot, git_skill, tracker, usage_limit

    run_id = int(run["id"])
    task, project_path = run["task_text"], run["project_path"]
    paused = run.get("status") == usage_limit.RUN_STATUS
    base = (run.get("base_branch") or "").strip()
    if base in ("", "HEAD") or not git_skill.branch_exists(project_path, base):
        base = ""

    new_id = tracker.create_run(task, project_path, log_path)
    if paused:
        tracker.update_run_base(new_id, base or "HEAD", f"continues run {run_id}")
        tracker.mark_run_resumed(run_id, new_id)
    try:
        run_pipeline(
            task=task, project_path=project_path, settings=cfg, run_id=new_id,
            base_branch=base or None,
            resume_branch=(run.get("git_branch") or None) if paused else None,
        )
    except Exception as exc:
        limit = usage_limit.find(exc)
        if not limit:
            log.error("resume_run(%s) failed: %s", run_id, exc)
            _close_open_run(new_id, exc)
            return Resume(False, f"resumed run {new_id} failed: {exc}", new_id)
        if (tracker.get_run_detail(new_id) or {}).get("status") != usage_limit.RUN_STATUS:
            tracker.finish_run(new_id, status=usage_limit.RUN_STATUS,
                               final_summary=f"Paused by a Claude usage limit: {limit}")
        autopilot.pause_for_usage_limit(limit, settings=cfg)
    return _outcome(new_id)


def _outcome(run_id: int) -> Resume:
    from . import tracker, usage_limit

    status = (tracker.get_run_detail(run_id) or {}).get("status") or "unknown"
    if status == usage_limit.RUN_STATUS:
        return Resume(True, f"run {run_id} was paused again by a Claude usage limit", run_id)
    return Resume(True, f"run {run_id} finished as {status}", run_id)


def _launch_resume(run_id: int) -> Resume:
    """Run ``eng-crew resume`` in its own process, which outlives its caller."""
    from .config import DATA_DIR
    from .dispatch import _python_exe

    log_file = DATA_DIR / "logs" / f"resume_{run_id}_{int(time.time())}.log"
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with open(log_file, "w") as out:
            proc = subprocess.Popen(
                [_python_exe(), "-u", "-m", "eng_crew", "resume", str(run_id),
                 "--log-path", str(log_file)],
                cwd=str(Path(__file__).resolve().parents[1]),
                env={**os.environ, "PYTHONIOENCODING": "utf-8",
                     "ENG_CREW_REQUIRE_APPROVAL": "false"},
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=out,
                creationflags=(
                    subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
                ),
            )
    except Exception as exc:
        return Resume(False, f"run {run_id} could not be launched: {exc}")
    return Resume(True, f"resume of run {run_id} dispatched (pid={proc.pid}), log: {log_file}")
