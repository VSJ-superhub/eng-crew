"""Planning a project produces tickets.

This used to launch a build of the goal text — asking "Plan project: ship v2" got
you an agent trying to *implement* the string "ship v2". Planning is not a build:
it reads the project, decomposes the goal into tickets with acceptance criteria,
and puts them in the queue. Building happens later, one ticket at a time, when
someone pulls from that queue.
"""
from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from . import prompts, tickets, tracker
from .agents.base import BaseAgent
from .project_context import load_project_context

_MAX_CONTEXT_CHARS = 6000
_MAX_TICKETS = 40
#: A plan with neither a result nor a ticket after this long has lost its planner.
_PLAN_STALE_AFTER = timedelta(minutes=30)
_FAILED_PREFIX = "planning failed: "


class PlanningFailed(RuntimeError):
    """The planner did not return a usable set of tickets."""


def _extract_json(text: str) -> dict:
    match = re.search(r"\{[\s\S]+\}", text or "")
    if not match:
        raise PlanningFailed("the planner returned no JSON")
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError as exc:
        raise PlanningFailed(f"the planner returned malformed JSON: {exc}") from exc


def _clean(raw: Any, index: int, areas: list[str] | None = None) -> dict | None:
    """Normalise one planner ticket. Returns None if it is not usable.

    ``areas`` is the set of area names seen so far in this plan, in the
    spelling they were first written. A ticket's own area is folded onto one of
    them when it is the same name in different casing, and a ticket that named
    none falls back to the plan's first area rather than inventing a label —
    the point of an area is that a project has a few, not one per ticket.
    """
    if not isinstance(raw, dict):
        return None
    title = str(raw.get("title") or "").strip()
    if not title:
        return None
    criteria = raw.get("acceptance_criteria") or ""
    if isinstance(criteria, list):
        criteria = "\n".join(f"- {str(c).strip()}" for c in criteria if str(c).strip())
    criteria = str(criteria).strip()
    ticket_type = str(raw.get("type") or "feature").strip().lower()
    if ticket_type not in ("feature", "bug", "chore"):
        ticket_type = "feature"
    try:
        priority = int(raw.get("priority"))
    except (TypeError, ValueError):
        priority = (index + 1) * 10
    area = tickets.canonical_area(raw.get("area"), areas or [])
    if not area and areas:
        area = areas[0]
    description = str(raw.get("description") or title).strip()
    return {
        "area": area,
        "title": title[:200],
        "name": tickets.model_name(raw.get("name"), title),
        "summary": tickets.model_summary(raw.get("summary"), title),
        "description": description,
        "acceptance_criteria": criteria,
        "type": ticket_type,
        "priority": priority,
        # Positions in this plan, 1-based: the planner is writing tickets that
        # do not exist yet, so it cannot name their ids.
        "depends_on": _positions(raw.get("depends_on"), index),
    }


def _positions(raw: Any, index: int) -> list[int]:
    """The 1-based plan positions one ticket says it depends on.

    Anything unusable is dropped rather than failing the plan — a bad edge is
    worth less than the tickets around it. A ticket depending on itself is
    dropped for the same reason.
    """
    if raw is None:
        return []
    items = raw if isinstance(raw, list) else [raw]
    out: list[int] = []
    for item in items:
        try:
            position = int(str(item).strip().lstrip("#tT"))
        except (TypeError, ValueError):
            continue
        if position >= 1 and position != index + 1 and position not in out:
            out.append(position)
    return out


def plan_tickets(
    goal: str,
    project_path: str,
    project_id: int | None = None,
    plan_id: int | None = None,
    *,
    settings: Any = None,
    actor: str = "planner",
    claude_md_path: str = "",
) -> list[dict]:
    """Decompose a goal into tickets and put them in the project's queue.

    Every ticket lands in `backlog`. Moving one to `ready` is the approval step —
    a human deciding the scope is worth building — so the planner proposes and
    never promotes. A ticket without acceptance criteria cannot be promoted
    until someone fills them in.
    """
    context = load_project_context(project_path).render()[:_MAX_CONTEXT_CHARS]
    prompt = prompts.render(
        "plan-tickets", project_context=context, goal=goal,
        ticket_writing=prompts.render("ticket-writing"),
    )

    result = BaseAgent(settings).call(prompt, role="architect")
    data = _extract_json(result.text)
    raw_tickets = data.get("tickets")
    if not isinstance(raw_tickets, list) or not raw_tickets:
        raise PlanningFailed("the planner produced no tickets")

    # The areas the planner declared up front, if it did, so a ticket that
    # spells one differently is folded onto the name already in play.
    areas: list[str] = []
    for name in (data.get("areas") if isinstance(data.get("areas"), list) else []):
        folded = tickets.canonical_area(name, areas)
        if folded and folded not in areas:
            areas.append(folded)

    created: list[dict] = []
    # position in the plan -> the ticket id it became, so the dependencies the
    # planner wrote between *positions* can be resolved once every ticket exists.
    ids_by_position: dict[int, int] = {}
    wanted: list[tuple[int, list[int]]] = []
    for index, raw in enumerate(raw_tickets[:_MAX_TICKETS]):
        cleaned = _clean(raw, index, areas)
        if cleaned is None:
            continue
        if cleaned["area"] and cleaned["area"] not in areas:
            areas.append(cleaned["area"])
        ticket_id = tracker.add_backlog_item(
            title=cleaned["title"],
            description=cleaned["description"],
            name=cleaned["name"],
            summary=cleaned["summary"],
            project_path=project_path,
            claude_md_path=claude_md_path,
            priority=cleaned["priority"],
            project_id=project_id,
            item_type=cleaned["type"],
            acceptance_criteria=cleaned["acceptance_criteria"],
            created_by=actor,
            plan_id=plan_id,
            area=cleaned["area"],
        )
        ids_by_position[index + 1] = ticket_id
        if cleaned["depends_on"]:
            wanted.append((ticket_id, cleaned["depends_on"]))
        created.append(tracker.get_backlog_item(ticket_id) or {})

    _save_dependencies(wanted, ids_by_position)

    if not created:
        raise PlanningFailed("the planner produced no usable tickets")
    return created


def _save_dependencies(
    wanted: list[tuple[int, list[int]]], ids_by_position: dict[int, int]
) -> None:
    """Turn the planner's plan-position edges into real ticket dependencies.

    A second pass, because a ticket can be written before the one it depends
    on exists. An edge that cannot be stored — it points nowhere, or it would
    close a cycle — is dropped with a warning: the tickets are still worth
    more than the ordering mistake.
    """
    for ticket_id, positions in wanted:
        depends_on = [ids_by_position[p] for p in positions if p in ids_by_position]
        if not depends_on:
            continue
        try:
            tickets.set_dependencies(ticket_id, depends_on, actor="planner")
        except tickets.TransitionRefused as exc:
            print(f"[planning] dependency dropped: {exc}")


def record_failure(plan_id: int, reason: str) -> None:
    """Put why planning failed on the plan, where every surface reads it."""
    tracker.update_project_plan(plan_id, review_result=f"{_FAILED_PREFIX}{reason}")


def plan_state(project_id: int) -> tuple[str, str]:
    """Where a project's latest plan stands: (state, failure reason).

    The state is "none", "running", "planned" or "failed".
    """
    plan = tracker.get_active_plan(project_id)
    if not plan:
        return "none", ""
    result = plan.get("review_result") or ""
    if result.startswith(_FAILED_PREFIX):
        return "failed", result[len(_FAILED_PREFIX):]
    if result or tracker.list_plan_tickets(plan["id"]):
        return "planned", ""
    try:
        created = datetime.fromisoformat(str(plan["created_at"]).replace("Z", "+00:00"))
    except ValueError:
        return "running", ""
    if created.tzinfo is None:  # SQLite's CURRENT_TIMESTAMP is UTC, unmarked
        created = created.replace(tzinfo=UTC)
    if datetime.now(UTC) - created > _PLAN_STALE_AFTER:
        return "failed", "the planner did not finish"
    return "running", ""


def has_planned_tickets(project_id: int) -> bool:
    """Did the project's latest plan file tickets? Planning again would repeat them."""
    plan = tracker.get_active_plan(project_id)
    return bool(plan and tracker.list_plan_tickets(plan["id"]))


def plan_note(project_path: str) -> str:
    """One line for a ticket list when planning is under way or failed, else ""."""
    project = tracker.get_project_by_path(project_path)
    if not project:
        return ""
    state, reason = plan_state(project["id"])
    if state == "running":
        return "⏳ Planning in progress — the tickets show here when the planner finishes."
    if state == "failed":
        return f"⚠️ Planning failed: {reason}"
    return ""


def plan_project(
    goal: str,
    project_id: int,
    project_path: str,
    claude_md_path: str = "",
    plan_id: int | None = None,
    *,
    settings: Any = None,
    actor: str = "planner",
) -> list[dict]:
    """plan_tickets, wrapped so a plan row records how the planning went.

    Safe to call on a background thread: a failure is recorded on the plan (which
    the dashboard surfaces) rather than vanishing into a dead thread.
    """
    if plan_id is None:
        plan_id = tracker.create_project_plan(project_id, goal)
    try:
        created = plan_tickets(
            goal, project_path, project_id, plan_id,
            settings=settings, actor=actor, claude_md_path=claude_md_path,
        )
    except Exception as exc:
        record_failure(plan_id, str(exc))
        raise
    tracker.update_project_plan(
        plan_id, review_result=f"planned {len(created)} ticket(s)"
    )
    return created
