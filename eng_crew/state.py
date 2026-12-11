from typing import TypedDict


class Subtask(TypedDict):
    id: str
    description: str
    target_files: list[str]
    agent_type: str | None
    patch: str | None
    review_passed: bool | None
    review_feedback: str | None
    retry_count: int
    dependencies: list[str]
    human_comment: str | None
    clarification_question: str | None
    clarification_response: str | None
    status: str
    critic_feedback: str | None


class TeamState(TypedDict):
    run_id: int | None
    raw_task: str
    project_path: str
    claude_md_path: str
    project_context: str
    # Retros from tickets this project already shipped (eng_crew.retro).
    retro_lessons: str
    git_branch: str | None
    # The commit the run's branch started from. The gate diffs against this,
    # not HEAD, so a builder that commits its own work cannot hide it.
    base_commit: str | None
    # The ref the run's branch forked from, as the caller asked for it. Put
    # back into the agent's context after a compaction (eng_crew.hooks).
    base_branch: str | None
    subtasks: list[Subtask]
    current_subtask_idx: int
    active_subtask_ids: list[str]
    completed_subtask_ids: list[str]
    execution_results: list[str]
    final_summary: str | None
    plan_approved: bool
    orchestrator_loops: int
    _next: str | None
    _review_decision: str | None
    _skip_action: str | None
    _design_text: str | None
    _critique_text: str | None
    critic_replan_count: int
    test_fix_count: int
    failed_subtask_count: int
    plan_id: int | None
    _test_failed: bool | None
    clarification_requested: bool | None
    complexity_tier: str | None
    # The area of the ticket this run builds (eng_crew.tickets), or None for a
    # run with no ticket. Read when choosing a session's effort level: security
    # work does not get a cheap pass. See eng_crew.models.effort_for.
    ticket_area: str | None
    verification_passed: bool | None
    verification_summary: str | None
    verification_unverified: bool | None
    verification_test_lock_violations: list | None
    verification_red_phase: str | None
    verify_fix_count: int
    cli_session_id: str | None
    cli_session_cost_usd: float | None
    worktree_path: str | None
    main_project_path: str | None
