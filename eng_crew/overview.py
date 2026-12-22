"""The state of every project, for the dashboard's first page.

One read: what waits on a person across all projects, then a card per project.
Nothing here decides anything of its own. Why a ticket needs a person comes
from :mod:`eng_crew.triage`, :mod:`eng_crew.review` and :mod:`eng_crew.budget`,
what is next from the ticket queue, and the switch from
:mod:`eng_crew.autopilot` — so this page cannot disagree with the project page,
Discord or the CLI.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from . import autopilot, budget, resolve, retry, review, tickets, tracker, triage

#: A project with nothing building and no activity for this long is "quiet".
QUIET_AFTER = timedelta(days=7)

#: Run statuses that hold a run until a person answers, and what to say.
_RUN_WAITS = {
    "awaiting_approval": ("approval", "the plan waits for your approval"),
    "awaiting_clarification": ("clarification", "the agent has a question for you"),
}


def plain_name(ticket: dict[str, Any]) -> str:
    """The ticket's name, never its full task text."""
    return (str(ticket.get("name") or "").strip()
            or tickets.fallback_name(ticket.get("title"), ticket.get("description")))


def _short(text: str, limit: int = 160) -> str:
    line = " ".join(str(text or "").split())
    return line if len(line) <= limit else line[:limit - 1].rstrip() + "…"


def _review_reason(ticket_id: int) -> str:
    """Why a ticket in review waits on a person, or "" while it does not."""
    reason = review.waiting_on_person(ticket_id)
    if reason:
        return reason
    stopped = review.why_unreviewed(ticket_id)
    if not stopped:
        return ""
    return "review unavailable — " + stopped.removeprefix(review.UNAVAILABLE_PREFIX).strip()


def waiting_reason(ticket: dict[str, Any]) -> tuple[str, str] | None:
    """(kind, reason) when a ticket needs a person now, else None.

    Kind is one of ``failed``, ``review``, ``budget`` or ``conflict``. A ticket
    that is finished, building, being resolved, replaced by another or turned
    down by a person needs nobody.
    """
    ticket_id = int(ticket["id"])
    status = ticket.get("status") or tickets.BACKLOG
    if status in tickets.MET or status == tickets.IN_PROGRESS:
        return None
    if tickets.replaced_by(ticket_id) or resolve.resolving(ticket_id):
        return None
    if status == tickets.REJECTED and retry.rejected_by_person(ticket_id):
        return None

    failure = triage.failure_kind(ticket_id)
    if failure == "budget_stopped":
        state = budget.status(ticket_id) or {}
        return "budget", (f"budget reached — ${state.get('spent_usd', 0):,.2f} of "
                          f"${state.get('budget_usd', 0):,.2f} spent")
    if failure == "conflict":
        return "conflict", "merge conflict — the work it builds on does not combine"
    if status == tickets.IN_REVIEW:
        reason = _review_reason(ticket_id)
        if reason:
            return "review", _short(reason)
    # A failed build that somebody has since queued again is already answered.
    # No run means no build failed: a ticket archived into ``rejected``.
    if failure == "run_failed" and status not in (tickets.BACKLOG, tickets.READY):
        run = tracker.get_ticket_run(ticket_id)
        if run:
            return "failed", _short("build failed — " + retry.failure_of(run))
    return None


def next_startable(project_path: str) -> dict[str, Any] | None:
    """The first ticket of the queue that a build would not refuse."""
    for ticket in tickets.queue(project_path):
        state = budget.status(ticket["id"])
        if state and state["exhausted"]:
            continue
        if triage.failure_kind(ticket["id"]) == "conflict":
            continue
        return ticket
    return None


def _ref(ticket: dict[str, Any]) -> dict[str, Any]:
    return {"ticket_id": ticket["id"], "name": plain_name(ticket)}


def _card(project: dict[str, Any], rows: list[dict[str, Any]],
          now: datetime) -> dict[str, Any]:
    path = project["project_path"]
    counts = tickets.summarize(rows)
    building = [_ref(t) for t in rows if t.get("status") == tickets.IN_PROGRESS]
    upcoming = next_startable(path)
    switch = autopilot.state(path)
    last = tracker.get_project_last_activity(path)
    return {
        "id": project["id"],
        "name": project.get("name") or "",
        "building": building,
        "counts": {
            "ready": counts[tickets.READY],
            "in_progress": counts[tickets.IN_PROGRESS],
            "done": sum(counts[s] for s in tickets.MET),
        },
        "next": _ref(upcoming) if upcoming else None,
        "autopilot": {
            "enabled": switch["enabled"],
            "paused_until_text": switch["paused_until_text"],
        },
        "last_activity": last.isoformat() if last else None,
        "quiet": not building and (last is None or now - last > QUIET_AFTER),
    }


def _waiting_runs(by_path: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    items = []
    for status, (kind, reason) in _RUN_WAITS.items():
        for run in tracker.get_runs_by_status(status):
            ticket_id = tracker.get_run_ticket_id(run["id"])
            ticket = tracker.get_backlog_item(ticket_id) if ticket_id else None
            project = by_path.get(tracker.project_path_key(run.get("project_path"))) or {}
            items.append({
                "kind": kind,
                "ticket_id": ticket_id,
                "run_id": run["id"],
                "name": (plain_name(ticket) if ticket
                         else tickets.fallback_name(run.get("task_text"))),
                "project_id": project.get("id"),
                "project_name": project.get("name") or "",
                "reason": reason,
            })
    return items


def overview(now: datetime | None = None) -> dict[str, Any]:
    """What waits on a person, and a status card for every project.

    Projects with the most recent activity come first.
    """
    now = now or datetime.now(UTC)
    projects = tracker.list_projects(active_only=False)
    by_path = {tracker.project_path_key(p["project_path"]): p for p in projects}
    # A plan or a question holds a live run, so it goes first.
    waiting = _waiting_runs(by_path)
    seen: set[int] = set()
    cards = []
    for project in projects:
        rows = tracker.list_project_tickets(project["project_path"])
        for ticket in rows:
            if ticket["id"] in seen:
                continue
            seen.add(ticket["id"])
            needs = waiting_reason(ticket)
            if needs:
                waiting.append({
                    "kind": needs[0],
                    "ticket_id": ticket["id"],
                    "run_id": None,
                    "name": plain_name(ticket),
                    "project_id": project["id"],
                    "project_name": project.get("name") or "",
                    "reason": needs[1],
                })
        cards.append(_card(project, rows, now))
    cards.sort(key=lambda c: c["name"].lower())
    cards.sort(key=lambda c: c["last_activity"] or "", reverse=True)
    return {"waiting": waiting, "projects": cards}
