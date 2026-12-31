"""The state of every project, for the dashboard's first page.

One read: what waits on a person across all projects, then a card per project.
Nothing here decides anything of its own. Why a ticket needs a person comes
from :mod:`eng_crew.triage`, :mod:`eng_crew.review` and :mod:`eng_crew.budget`,
what is next from the ticket queue, and the switch from
:mod:`eng_crew.autopilot` — so this page cannot disagree with the project page,
Discord or the CLI.
"""
from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

from . import autopilot, budget, resolve, retry, review, tickets, tracker, triage, verify

#: A project with nothing building and no activity for this long is "quiet".
QUIET_AFTER = timedelta(days=7)

#: A ticket that has waited longer than this goes to the closed "Older" list, so
#: what is new is not lost among builds that failed months ago.
OLDER_AFTER = timedelta(days=7)

#: What each of the verification gate's checks looks for, in plain words.
_CHECKS = {
    "pytest": "tests", "npm test": "tests", "cargo test": "tests", "go test": "tests",
    "ruff": "lint check", "eslint": "lint check", "npm run lint": "lint check",
    "cargo clippy": "lint check",
    "mypy": "type check", "tsc": "type check", "npm run typecheck": "type check",
    "npm run build": "project build",
}
_GATE_CHECKS = re.compile(r"\[VERIFICATION FAILED\] FAILED \((?P<names>[^)]*)\)")

#: Run statuses that hold a run until a person answers, and what to say.
_RUN_WAITS = {
    "awaiting_approval": ("approval", "the plan waits for your approval"),
    "awaiting_clarification": ("clarification", "the agent has a question for you"),
}


def _listed(words: list[str]) -> str:
    return " and ".join(filter(None, [", ".join(words[:-1]), words[-1]]))


def plain_name(ticket: dict[str, Any]) -> str:
    """The ticket's name, never its full task text."""
    return (str(ticket.get("name") or "").strip()
            or tickets.fallback_name(ticket.get("title"), ticket.get("description")))


def _short(text: str, limit: int = 160) -> str:
    line = " ".join(str(text or "").split())
    return line if len(line) <= limit else line[:limit - 1].rstrip() + "…"


def plain_failure(line: str) -> str:
    """A failed build's recorded line, in words for the person who must act.

    A line with no plain form is shown as it was recorded.
    """
    line = " ".join(str(line or "").split())
    if "[TEST LOCK]" in line:
        return "The repair changed tests that it must not change."
    if "[UNTESTED]" in line:
        return "The build added no tests for its checks."
    if "[RED]" in line:
        return "The new tests pass without the change, so they prove nothing."
    if re.search(r"\bhit your .*limit", line, re.IGNORECASE):
        return "The build stopped at the Claude usage limit."
    found = _GATE_CHECKS.search(line)
    if found:
        names = [n.strip() for n in re.split(r"[;,]", found["names"]) if n.strip()]
        cut = "truncated output" in names
        seconds, slow = verify.time_limit_parts(line) or (0, [])
        failed = list(dict.fromkeys(
            _CHECKS.get(n, n) for n in names
            if n != "truncated output" and n not in slow))
        said = []
        if failed:
            said.append(f"The {_listed(failed)} failed.")
        if slow:
            late = _listed(list(dict.fromkeys(_CHECKS.get(n, n) for n in slow)))
            # Short: the card cuts a long line, and the setting must stay.
            said.append(f"The {late} did not finish within the {seconds}-second time "
                        f"limit ({verify.TIME_LIMIT_SETTING}).")
        if said:
            if cut:
                said.append("The agent also stopped before it finished.")
            return " ".join(said)
    if "truncated before completion" in line:
        return "The agent stopped before it finished."
    return line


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
    if status == tickets.REJECTED and (
            retry.rejected_by_person(ticket_id) or retry.closed_by_person(ticket_id)):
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
            return "failed", _short(plain_failure(retry.failure_of(run)))
    return None


def _waiting_since(ticket: dict[str, Any]) -> datetime | None:
    """When something last happened to a ticket."""
    events = tickets.events(int(ticket["id"]))
    stamps = [e.get("created_at") for e in events] or [ticket.get("created_at")]
    parsed = [tracker._parse_ts(s) for s in stamps]
    return max((p if p.tzinfo else p.replace(tzinfo=UTC) for p in parsed if p),
               default=None)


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
        # Backlog tickets a person could approve now, by /ready's own checks.
        "to_approve": [_ref(t) for t in rows if not tickets.approval_skip(t)],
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
                "older": False,     # it holds a live run, whatever its age
            })
    return items


def overview(now: datetime | None = None) -> dict[str, Any]:
    """What waits on a person, and a status card for every project.

    What waits is newest first, and projects with the most recent activity.
    """
    now = now or datetime.now(UTC)
    projects = tracker.list_projects(active_only=False)
    by_path = {tracker.project_path_key(p["project_path"]): p for p in projects}
    dated: list[tuple[datetime, dict[str, Any]]] = []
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
                since = _waiting_since(ticket) or datetime.min.replace(tzinfo=UTC)
                dated.append((since, {
                    "kind": needs[0],
                    "ticket_id": ticket["id"],
                    "run_id": None,
                    "name": plain_name(ticket),
                    "project_id": project["id"],
                    "project_name": project.get("name") or "",
                    "reason": needs[1],
                    "older": now - since > OLDER_AFTER,
                }))
        cards.append(_card(project, rows, now))
    dated.sort(key=lambda pair: pair[0], reverse=True)
    # A plan or a question holds a live run, so it goes first.
    waiting = _waiting_runs(by_path) + [item for _, item in dated]
    cards.sort(key=lambda c: c["name"].lower())
    cards.sort(key=lambda c: c["last_activity"] or "", reverse=True)
    return {"waiting": waiting, "projects": cards}
