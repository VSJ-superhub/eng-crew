"""Top-level pipeline: wires LangGraph StateGraph and manages run lifecycle."""
from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

from langgraph.graph import END, StateGraph

from eng_crew import git_skill, hitl as hitl_mod, run_marker, tracker, worktree_claims
from eng_crew.agents.architect import ArchitectAgent
from eng_crew.agents.complexity_classifier import ComplexityClassifierAgent
from eng_crew.agents.dispatcher import DispatcherAgent
from eng_crew.agents.executor import ExecutorAgent
from eng_crew.agents.orchestrator import OrchestratorAgent
from eng_crew.agents.reviewer import ReviewerAgent
from eng_crew.agents.simple_executor import SimpleExecutorAgent
from eng_crew.agents.verifier import VerifierAgent
from eng_crew.agents.single_agent import SingleAgentEngineer
from eng_crew.config import Settings
from eng_crew.project_context import load_project_context, prompt_context
from eng_crew import entroly_integration, github_sync, pull_requests, retro, usage_limit
from eng_crew.state import TeamState

log = logging.getLogger(__name__)


class RunCancelled(Exception):
    """Raised inside the graph when a run is cancelled while it sits paused."""


# Terminal statuses: reaching one while paused means the run is over.
_TERMINAL = {"failed", "completed", "cancelled", usage_limit.RUN_STATUS}


def _wait_while_paused(run_id: int | None, settings: Settings) -> None:
    """Block between graph nodes while a pause is requested.

    Pause used to be a button that wrote a flag nothing read. The check lives
    between nodes rather than inside them: an agent is a single long CLI call
    that cannot be interrupted halfway, so a node boundary is the only honest
    place to stop.
    """
    if not run_id or not tracker.is_pause_requested(run_id):
        return

    timeout = getattr(settings, "pause_timeout_seconds", 3600)
    interval = getattr(settings, "pause_poll_seconds", 1.0)
    waited = 0.0
    tracker.update_run_status(run_id, "paused")
    log.info("run %s paused", run_id)

    while tracker.is_pause_requested(run_id):
        detail = tracker.get_run_detail(run_id)
        if detail and detail.get("status") in _TERMINAL:
            # Cancelled while paused — the cancel endpoint already finished it.
            raise RunCancelled(f"run {run_id} was cancelled while paused")
        if timeout and waited >= timeout:
            tracker.set_pause_requested(run_id, False)
            raise RunCancelled(
                f"run {run_id} stayed paused longer than {timeout}s and was abandoned"
            )
        time.sleep(interval)
        waited += interval

    tracker.update_run_status(run_id, "running")
    log.info("run %s resumed after %.0fs", run_id, waited)


def pausable(fn, settings: Settings):
    """Wrap a graph node so a pause request is honoured before it runs.

    Returns a node function that blocks while paused and propagates
    RunCancelled if the run is cancelled or abandoned while waiting — so the
    wrapped node never starts.
    """
    def wrapped(state: TeamState) -> dict:
        _wait_while_paused(state.get("run_id"), settings)
        return fn(state)

    return wrapped


def _build_graph(settings: Settings) -> Any:
    classifier = ComplexityClassifierAgent(settings)
    orchestrator = OrchestratorAgent(settings)
    architect = ArchitectAgent(settings)
    dispatcher = DispatcherAgent(settings)
    reviewer = ReviewerAgent(settings)
    executor = ExecutorAgent(settings)
    simple_executor = SimpleExecutorAgent(settings)
    single_agent = SingleAgentEngineer(settings)
    verifier = VerifierAgent(settings)

    def classify_node(state: TeamState) -> dict:
        return classifier.run(state)

    def simple_execute_node(state: TeamState) -> dict:
        return simple_executor.run(state)

    def single_execute_node(state: TeamState) -> dict:
        return single_agent.run(state)

    def verify_node(state: TeamState) -> dict:
        return verifier.run(state)

    def _route_classify(state: TeamState) -> str:
        return state.get("_next") or "full"

    def orchestrator_node(state: TeamState) -> dict:
        return orchestrator.run(state)

    def architect_node(state: TeamState) -> dict:
        return architect.decompose(state)

    def hitl_gate_node(state: TeamState) -> dict:
        subtasks = state["subtasks"]
        run_id = state["run_id"]
        if settings.require_approval:
            _, approved, _feedback = hitl_mod.dashboard_prompt(subtasks, run_id)
        else:
            _, approved, _feedback = hitl_mod.prompt_user(subtasks, run_id, ci_mode=True)
        return {
            "plan_approved": approved,
            "_next": "dispatcher" if approved else "rejected",
        }

    def dispatcher_node(state: TeamState) -> dict:
        return dispatcher.dispatch(state)

    def reviewer_node(state: TeamState) -> dict:
        return reviewer.review(state)

    def executor_node(state: TeamState) -> dict:
        return executor.execute(state)

    def _route_orchestrator(state: TeamState) -> str:
        return state.get("_next") or "done"

    def _route_hitl(state: TeamState) -> str:
        return state.get("_next") or "rejected"

    def _route_reviewer(state: TeamState) -> str:
        return state.get("_next") or "done"

    def _pausable(fn):
        return pausable(fn, settings)

    graph = StateGraph(TeamState)
    graph.add_node("classify", _pausable(classify_node))
    graph.add_node("simple_execute", _pausable(simple_execute_node))
    graph.add_node("single_execute", _pausable(single_execute_node))
    graph.add_node("orchestrator", _pausable(orchestrator_node))
    graph.add_node("architect", _pausable(architect_node))
    graph.add_node("hitl_gate", _pausable(hitl_gate_node))
    graph.add_node("dispatcher", _pausable(dispatcher_node))
    graph.add_node("reviewer", _pausable(reviewer_node))
    graph.add_node("executor", _pausable(executor_node))
    graph.add_node("verify", _pausable(verify_node))

    graph.set_entry_point("classify")
    graph.add_conditional_edges("classify", _route_classify, {
        "simple": "simple_execute",
        "single": "single_execute",
        "full":   "orchestrator",
    })
    graph.add_edge("simple_execute", "verify")
    graph.add_edge("single_execute", "verify")
    graph.add_edge("verify", END)

    graph.add_conditional_edges(
        "orchestrator",
        _route_orchestrator,
        {
            "architect": "architect",
            "dispatcher": "dispatcher",
            "done": "verify",
        },
    )
    graph.add_edge("architect", "hitl_gate")
    graph.add_conditional_edges(
        "hitl_gate",
        _route_hitl,
        {
            "dispatcher": "dispatcher",
            "rejected": END,
        },
    )
    graph.add_edge("dispatcher", "reviewer")
    graph.add_conditional_edges(
        "reviewer",
        _route_reviewer,
        {
            "executor": "executor",
            "dispatcher": "dispatcher",
            "orchestrator": "orchestrator",
            "done": END,
        },
    )
    graph.add_edge("executor", "orchestrator")

    return graph.compile()


def _commit_run_output(work_path: str, task: str, run_id: int, final_state: dict) -> str | None:
    """Commit whatever the run produced. Returns the SHA, or None.

    The single-agent tier edits files and never commits, so without this a run's
    entire output lives as uncommitted changes in a worktree: not reviewable as
    a diff, and never safe to prune. Committing runs after the verification gate
    so the commit captures the repaired state rather than the broken one.

    A failed run is committed too — the work is still worth keeping and its
    branch stays unmerged, which is what keeps pruning away from it.
    """
    verified = final_state.get("verification_passed")
    if verified is False:
        outcome = "verification FAILED"
    elif final_state.get("verification_unverified"):
        outcome = "unverified"
    else:
        outcome = "verified"

    subject = pull_requests.commit_subject(run_id, task)
    marker = (tracker.get_run_detail(run_id) or {}).get("commit_marker") or ""
    line = run_marker.commit_line(run_id, outcome, marker)
    message = f"eng-crew: {subject}\n\n{line}"
    try:
        return git_skill.commit_all(work_path, message, add_all=True)
    except Exception as exc:
        # Unconfigured git identity, hooks, anything — the work stays on disk.
        log.warning("could not commit run output: %s", exc)
        return None


def _worktree_of_branch(project_path: str, branch: str | None) -> str | None:
    """Path of the worktree that has ``branch`` checked out, if any."""
    if not branch:
        return None
    try:
        for wt in git_skill.list_worktrees(project_path):
            if wt.get("branch") == branch:
                return wt["path"]
    except Exception:
        pass
    return None


#: A prune in another process holds a worktree's claim for a moment while it
#: looks at it (or removes it); a resumed run waits that long for its own.
_RECLAIM_WAIT_SECONDS = 5.0


def _reclaim_worktree(project_path: str, branch: str | None) -> str | None:
    """Claim the worktree an earlier run left on ``branch``, if it is free."""
    found = _worktree_of_branch(project_path, branch)
    if not found:
        return None
    path = str(Path(found))
    if not worktree_claims.hold(project_path, path, wait=_RECLAIM_WAIT_SECONDS):
        log.warning("worktree %s is in use — starting a fresh one", path)
        return None
    if not Path(path).is_dir():
        worktree_claims.release(path)
        return None
    return path


def _prune_spent_worktrees(
    project_path: str, settings: Settings, *, keep: list[str | None] | None = None
) -> list[str]:
    """Sweep clean, fully merged worktrees now that a run is done.

    ``keep`` spares paths the caller is not finished with. Failure here is
    cosmetic, so it never propagates into the run's status.
    """
    if not settings.worktree_prune_on_finish or not git_skill.is_git_repo(project_path):
        return []
    try:
        removed = git_skill.prune_spent_worktrees(
            project_path, exclude=[k for k in (keep or []) if k] or None
        )
        if removed:
            log.info("pruned %d spent worktree(s) after the run", len(removed))
        return removed
    except Exception as exc:
        log.warning("post-run worktree prune failed: %s", exc)
        return []


def _new_worktree(
    project_path: str, task: str, base_branch: str | None, settings: Settings,
    *, no_track: bool = False,
) -> tuple[str | None, str | None, str]:
    """Create this run's worktree. Returns (branch, worktree path, work path).

    Isolation is a safety improvement, not a precondition: if the worktree
    cannot be made, the run falls back to an in-place branch rather than failing.

    The worktree comes back claimed; the caller releases it.
    """
    wt = None
    try:
        branch = git_skill.make_branch_name(settings.branch_prefix, task[:48])
        wt = git_skill.create_worktree(
            project_path, branch,
            worktree_dir=settings.worktree_dir or None,
            base=base_branch or "HEAD",
            claim=True,
            no_track=no_track,
        )
        names = [n.strip() for n in settings.worktree_link_dirs.split(",") if n.strip()]
        linked = git_skill.link_into_worktree(
            git_skill.repo_root(project_path), wt, names
        )
        log.info(
            "worktree %s on branch %s (based on %s, linked: %s)",
            wt, branch, base_branch or "HEAD", ", ".join(linked) or "nothing",
        )
        return branch, str(wt), str(wt)
    except Exception as exc:
        worktree_claims.release(wt)     # made but unusable: nobody's now
        log.warning("worktree creation failed (%s) — falling back to in-place branch", exc)
        return None, None, project_path


def run_pipeline(
    task: str,
    project_path: str,
    settings: Settings,
    *,
    run_id: int | None = None,
    log_path: str | None = None,
    base_branch: str | None = None,
    ticket_area: str | None = None,
    resume_branch: str | None = None,
) -> TeamState:
    """Create git branch, build graph, run agents, finalize tracker.

    If ``run_id`` is provided, the caller has already created the run row
    (e.g. the Discord bot, which pre-creates the run so it can poll the DB
    for the HITL approval gate). Otherwise a new run is created here.

    ``base_branch`` bases the run's branch on that ref instead of whatever the
    checkout currently has checked out — which is how a run stacks on top of a
    previous run's branch rather than forking from main behind it.

    ``resume_branch`` continues in the worktree that branch is checked out in —
    the one a run stopped by a Claude usage limit left — instead of creating a
    new one, so the work that run finished is still there. With no such
    worktree left (it held nothing and was pruned), a fresh one is made.

    The run's worktree is claimed from the moment it is made until this returns
    or raises, so no other build's prune can delete it.
    """
    claimed: list[str] = []
    try:
        return _run_claimed(
            task, project_path, settings, claimed, run_id=run_id, log_path=log_path,
            base_branch=base_branch, ticket_area=ticket_area, resume_branch=resume_branch,
        )
    finally:
        for path in claimed:
            worktree_claims.release(path)


def _run_claimed(
    task: str,
    project_path: str,
    settings: Settings,
    claimed: list[str],
    *,
    run_id: int | None,
    log_path: str | None,
    base_branch: str | None,
    ticket_area: str | None,
    resume_branch: str | None,
) -> TeamState:
    """:func:`run_pipeline`, listing in ``claimed`` the worktrees it holds."""
    # Callers (CLI/typer with resolve_path, dashboard) may pass a Path object.
    # Coerce once at the boundary so tracker binds, state, and git all see a str.
    project_path = str(project_path)
    base_branch = (base_branch or "").strip() or None
    # A project that syncs with GitHub starts new work from the newest default
    # branch there, and its checkout is never switched to do it.
    synced = github_sync.enabled(project_path)
    newest = ""
    if synced and not base_branch and not resume_branch:
        newest = github_sync.base_ref(project_path)
        if newest != "HEAD":
            base_branch = newest
    if base_branch and not git_skill.branch_exists(project_path, base_branch):
        # Fail before a run row exists: silently forking from HEAD instead would
        # give the user a branch based on the wrong code.
        raise ValueError(f"base branch not found in {project_path}: {base_branch}")
    if run_id is None:
        run_id = tracker.create_run(task, project_path, log_path)
    elif log_path:
        # Pre-created run (Discord's HITL gate, the dashboard): the row exists
        # before the caller knows where output is going.
        tracker.update_run_log_path(run_id, log_path)
    tracker.update_run_status(run_id, "running")

    # What this run forked from, for anyone reading its diff later. A ticket's
    # run already recorded a fuller reason (its prerequisites' branches, see
    # eng_crew.basing), so only a run that has none says it plainly here.
    if not ((tracker.get_run_detail(run_id) or {}).get("base_reason") or ""):
        tracker.update_run_base(
            run_id, base_branch or "HEAD",
            f"{newest} — the newest default branch on GitHub"
            if base_branch and base_branch == newest
            else f"the caller asked to base this run on {base_branch}" if base_branch
            else "the project checkout's HEAD",
        )

    branch: str | None = None
    worktree_path: str | None = None
    main_project_path = project_path
    # work_path is where the agents actually edit. With worktree isolation that
    # is a private checkout; without it, the project itself.
    work_path = project_path

    isolate = settings.worktree_isolation or synced
    if isolate and git_skill.is_git_repo(project_path):
        reused = _reclaim_worktree(project_path, (resume_branch or "").strip() or None)
        if reused:
            claimed.append(reused)
        if settings.worktree_auto_prune:
            # Prune before creating this run's worktree, never after — the run's
            # own output must not be a pruning candidate.
            try:
                pruned = git_skill.prune_worktrees(
                    project_path,
                    keep_last=settings.worktree_keep_last,
                    max_age_days=settings.worktree_retention_days,
                    exclude=[reused] if reused else None,
                )
                if pruned:
                    log.info("pruned %d stale worktree(s)", len(pruned))
            except Exception as exc:
                log.warning("worktree prune failed: %s", exc)
        if reused:
            # A run a usage limit stopped: its worktree still holds the work.
            branch, worktree_path, work_path = resume_branch, reused, reused
            log.info("continues in worktree %s on branch %s", reused, branch)
        else:
            branch, worktree_path, work_path = _new_worktree(
                project_path, task, base_branch, settings, no_track=synced
            )
            if worktree_path:
                claimed.append(worktree_path)

    if branch is None and synced and git_skill.is_git_repo(project_path):
        reason = ("could not make a worktree for this run — the checkout of a "
                  "project synced with GitHub is not switched to build in it")
        tracker.finish_run(run_id, status="failed", final_summary=reason)
        raise RuntimeError(reason)

    if branch is None:
        try:
            branch = git_skill.ensure_branch(
                project_path, settings.branch_prefix, task[:48], base=base_branch
            )
        except Exception as exc:
            log.warning("git branch creation failed: %s", exc)

    if run_id and branch:
        tracker.update_run_branch(run_id, branch)

    try:
        base_commit = git_skill.head_commit(work_path)
    except Exception as exc:
        log.warning("could not record the run's base commit: %s", exc)
        base_commit = None

    # Entroly, when enabled and installed, indexes the project before the
    # agents start and compresses the context they are handed. Both are
    # best-effort: a context optimizer must never be what fails a run.
    try:
        if entroly_integration.init_project(work_path):
            log.info("entroly index refreshed for %s", work_path)
    except Exception as exc:
        log.warning("entroly indexing failed: %s", exc)

    ctx = load_project_context(work_path)
    # The builder's own CLI discovers the project's CLAUDE.md in the directory
    # the session runs in, so carrying it in the prompt as well would send it
    # twice and spend the orientation block's token budget on a copy.
    project_context = prompt_context(
        ctx, work_path, settings.get_agent_config("single_agent")["provider"]
    )
    try:
        project_context = entroly_integration.compress_context(
            project_context, query=task
        )
    except Exception as exc:
        log.warning("entroly context compression failed: %s", exc)
    claude_md_path = str(Path(work_path).expanduser().resolve() / "CLAUDE.md")

    # Retros from tickets this project already shipped. Looked up against the
    # main checkout, not the worktree: the lessons store is keyed by the
    # project, and a run's private worktree is not one.
    try:
        retro_lessons = retro.lessons_block(main_project_path, task)
    except Exception as exc:
        log.warning("could not load past retros: %s", exc)
        retro_lessons = ""
    if retro_lessons:
        log.info("carrying past ticket retros into the build")

    initial_state: TeamState = {
        "run_id": run_id,
        "raw_task": task,
        "project_path": work_path,
        "claude_md_path": claude_md_path,
        "project_context": project_context,
        "retro_lessons": retro_lessons,
        "git_branch": branch,
        "base_commit": base_commit,
        "base_branch": base_branch or "HEAD",
        "subtasks": [],
        "current_subtask_idx": 0,
        "active_subtask_ids": [],
        "completed_subtask_ids": [],
        "execution_results": [],
        "final_summary": None,
        "plan_approved": False,
        "orchestrator_loops": 0,
        "_next": None,
        "_review_decision": None,
        "_skip_action": None,
        "_design_text": None,
        "_critique_text": None,
        "critic_replan_count": 0,
        "test_fix_count": 0,
        "failed_subtask_count": 0,
        "plan_id": None,
        "_test_failed": None,
        "clarification_requested": None,
        "complexity_tier": None,
        "ticket_area": (ticket_area or "").strip() or None,
        "verification_passed": None,
        "verification_summary": None,
        "verification_unverified": None,
        "verification_test_lock_violations": None,
        "verification_red_phase": None,
        "verify_fix_count": 0,
        "cli_session_id": None,
        "cli_session_cost_usd": None,
        "worktree_path": worktree_path,
        "main_project_path": main_project_path,
    }

    # Stacking on another run's branch makes that run's commits reachable from
    # this one, which would make its worktree look merged and therefore spent.
    # It is not: the user asked to build on it, so hold it back.
    base_worktree = _worktree_of_branch(main_project_path, base_branch)

    compiled = _build_graph(settings)
    pruned_on_finish = False
    try:
        final_state: TeamState = compiled.invoke(initial_state)
        summary = final_state.get("final_summary") or "Pipeline completed."

        sha = None
        if settings.commit_run_output:
            sha = _commit_run_output(work_path, task, run_id, final_state)
            if sha:
                log.info("committed run output as %s", sha[:12])

        # Prune after the commit, not before: until the run's output is
        # committed the worktree reads as dirty, and a dirty worktree is held
        # back. This run's own worktree is a candidate — if it holds nothing
        # another branch does not already hold, there is nothing to review — so
        # its claim is dropped first. Other active runs keep theirs.
        worktree_claims.release(worktree_path)
        _prune_spent_worktrees(main_project_path, settings, keep=[base_worktree])
        pruned_on_finish = True

        if worktree_path:
            if Path(worktree_path).is_dir():
                summary = f"{summary}\n\nWorktree: {worktree_path} (branch {branch})"
            else:
                summary = (
                    f"{summary}\n\nWorktree removed — branch {branch} added nothing "
                    f"that is not already on another branch."
                )
        if sha:
            summary = f"{summary}\nCommit: {sha[:12]}"

        # The verification gate, not the absence of an exception, decides success.
        # Only an explicit pass counts: None means the gate never reported (the
        # implementation step died, or the node crashed), and treating that as
        # success is what let runs that produced nothing report "completed".
        #
        # "unverified" is its own terminal status, not a flavour of completed: the
        # work landed but no check vouched for it, which is a branch to review
        # rather than a result to trust.
        verified = final_state.get("verification_passed")
        if verified is not True:
            status = "failed"
        elif final_state.get("verification_unverified"):
            status = "unverified"
        else:
            status = "completed"

        if verified is False:
            log.warning(
                "Run %s failed verification: %s",
                run_id, final_state.get("verification_summary"),
            )
        elif verified is None:
            log.warning(
                "Run %s never reached the verification gate — marking failed", run_id
            )
            summary = f"{summary}\n\n[NOT VERIFIED] The verification gate never reported."
        elif status == "unverified":
            log.warning(
                "Run %s produced no verifiable evidence: %s",
                run_id, final_state.get("verification_summary"),
            )
        tracker.finish_run(run_id, status=status, final_summary=summary)
        return final_state
    except RunCancelled as exc:
        # The cancel endpoint already finished the run; do not overwrite it.
        log.info("Pipeline stopped: %s", exc)
        return initial_state
    except Exception as exc:
        limit = usage_limit.find(exc)
        if limit:
            # Not a failure: the account is out of usage until a reset time.
            # The run is paused, and its worktree is kept (below) for the next
            # build of the same ticket to continue in.
            log.warning("Run %s paused by a Claude usage limit: %s", run_id, limit)
            summary = f"Paused by a Claude usage limit: {limit}"
            if worktree_path:
                summary += f"\n\nWorktree: {worktree_path} (branch {branch})"
            tracker.finish_run(run_id, status=usage_limit.RUN_STATUS, final_summary=summary)
            raise usage_limit.UsageLimitReached(
                limit, run_id=run_id, branch=branch, worktree_path=worktree_path,
            ) from exc
        log.exception("Pipeline failed: %s", exc)
        tracker.finish_run(run_id, status="failed", final_summary=str(exc))
        raise
    finally:
        # A cancelled or crashed run still leaves empty worktrees behind. Its
        # own is spared here: nobody has looked at what it left.
        if not pruned_on_finish:
            _prune_spent_worktrees(
                main_project_path, settings, keep=[worktree_path, base_worktree]
            )
