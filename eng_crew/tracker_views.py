"""Read-only text views of the tracker: a project's backlog, one ticket, the roadmap.

Discord's `/backlog`, `/ticket` and `/roadmap` and the MCP server's
`list_tickets`, `show_ticket` and `show_roadmap` all render through these, so
the two surfaces say the same thing about the same tickets. This module needs
no `discord` library: the MCP server runs where that optional extra may be
missing. Nothing here moves a ticket, records an event or starts a run.
"""
from __future__ import annotations

from typing import Any

STATUS_ICONS = {
    "backlog": "📥", "ready": "📋", "in_progress": "🔄", "in_review": "👀",
    "in_qa": "🧪", "done": "✅", "rejected": "❌", "shipped": "🚢",
}


def _status_icon(status: str) -> str:
    return STATUS_ICONS.get(status or "", "•")


def _money(ticket: dict[str, Any]) -> str:
    from . import budget as budget_mod

    spend = budget_mod.annotate(ticket)
    money = f"${spend['spent_usd']:.2f}/${spend['budget_usd']:.2f}"
    return f"{money} ⛔" if spend["budget_exhausted"] else money


def _depends(ticket: dict[str, Any]) -> str:
    """A one-line note of what a ticket waits on, and whether it is blocked."""
    from . import tickets as tickets_mod

    prereqs = tickets_mod.prerequisites(ticket)
    if not prereqs:
        return ""
    unmet = [p for p in prereqs if p.get("status") not in tickets_mod.MET]
    if unmet:
        return f" · ⛔ blocked by {tickets_mod.describe_prerequisites(unmet)}"
    return " · needs " + ", ".join(f"#{p['id']}" for p in prereqs) + " ✅"


def render_backlog(cfg: dict[str, Any], status: str | None = None,
                   limit: int = 20) -> tuple[str, str]:
    """(title, body) for a project's tracker. Tickets grouped in lifecycle order."""
    from . import tickets as tickets_mod

    name = cfg.get("name") or cfg.get("path") or "project"
    board = tickets_mod.board(cfg["path"], status=status, limit=limit)
    state = board["wip"]

    header = [
        f"**WIP** {state['in_flight']}/{state['limit']} in flight "
        f"({state['slots']} slot(s) free)",
    ]
    tally = " · ".join(
        f"{_status_icon(s)} {s} {n}" for s, n in board["counts"].items() if n
    )
    if tally:
        header.append(tally)

    if not board["tickets"]:
        header.append(
            f"\n*No {status} tickets.*" if status
            else "\n*No tickets yet — `/ideate` to write one.*"
        )
        return f"🗂️ Backlog — {name}", "\n".join(header)

    body = list(header)
    for group, items in board["groups"]:
        body.append(f"\n**{_status_icon(group)} {group}**")
        for ticket in items:
            flag = "" if (ticket.get("acceptance_criteria") or "").strip() else " ⚠️ no criteria"
            money = f"${ticket['spent_usd']:.2f}/${ticket['budget_usd']:.2f}"
            if ticket["budget_exhausted"]:
                money += " ⛔"
            body.append(
                f"`#{ticket['id']}` {str(ticket.get('title') or '')[:70]}"
                f"\n   p{ticket.get('priority', '?')} · {money}{flag}"
                f"{_depends(ticket)}"
            )
    if board["overflow"]:
        body.append(
            f"\n*+{board['overflow']} more — `/backlog` with a status, or the dashboard.*"
        )
    return f"🗂️ Backlog — {name}", "\n".join(body)


ROADMAP_ICONS = {
    "done": "✅", "ready_to_start": "▶️", "in_flight": "🔄", "blocked": "⛔",
}

#: Past this, a Discord embed description is rejected (the hard limit is 4096).
#: `limit` bounds the number of cards; this bounds what long titles can do with
#: them, so the message is always sendable.
ROADMAP_MAX_CHARS = 3900


def _roadmap_state(card: dict[str, Any]) -> str:
    """How a card's state reads on a phone, with what blocks it named."""
    from . import tickets as tickets_mod

    state = card["state"]
    text = (ROADMAP_ICONS.get(state, "•") + " "
            + str(tickets_mod.ROADMAP_LABELS.get(state, state)))
    if state == tickets_mod.ROADMAP_BLOCKED:
        text += " by " + tickets_mod.describe_prerequisites(
            card["unmet_prerequisites"]
        )
    return text


def render_roadmap(cfg: dict[str, Any], limit: int = 30) -> tuple[str, str]:
    """(title, body) for a project's roadmap — one section per area.

    The same grouping, order and states the dashboard's Roadmap tab draws:
    both read ``tickets.roadmap``, so the two surfaces cannot disagree about
    what is blocked. Bounded like ``/backlog``, because an embed has a size
    whatever the backlog's length.
    """
    from . import tickets as tickets_mod

    name = cfg.get("name") or cfg.get("path") or "project"
    board = tickets_mod.roadmap(cfg["path"], limit=limit)
    title = f"🗺️ Roadmap — {name}"

    tally = " · ".join(
        f"{ROADMAP_ICONS.get(state, '•')} "
        f"{tickets_mod.ROADMAP_LABELS[state]} {board['counts'][state]}"
        for state in tickets_mod.ROADMAP_STATES if board["counts"][state]
    )
    header = [tally] if tally else []

    if not board["cards"]:
        return title, "\n".join(
            header + ["\n*No tickets yet — `/ideate` to write one.*"]
        )

    body = list(header)
    for area, cards in board["groups"]:
        body.append(f"\n**📁 {area}**")
        for card in cards:
            body.append(
                f"`#{card['id']}` {card['title'][:60]}"
                f"\n   {card['status']} · {_roadmap_state(card)}"
            )
    if board["overflow"]:
        body.append(
            f"\n*+{board['overflow']} more ticket(s) — the dashboard's Roadmap "
            f"tab has the rest.*"
        )
    text = "\n".join(body)
    if len(text) > ROADMAP_MAX_CHARS:
        text = (text[:ROADMAP_MAX_CHARS].rsplit("\n", 1)[0]
                + "\n*… truncated — more on the dashboard.*")
    return title, text


def render_ticket(ticket_id: int) -> tuple[str, str] | None:
    """(title, body) for one ticket, or None if there is no such ticket."""
    from . import review as review_mod
    from . import tickets as tickets_mod
    from . import tracker

    ticket = tracker.get_backlog_item(ticket_id)
    if not ticket:
        return None

    status = ticket.get("status") or tickets_mod.BACKLOG
    body = [
        f"{_status_icon(status)} **{status}** · p{ticket.get('priority', '?')} · "
        f"{_money(ticket)} · 📁 {tickets_mod.area_of(ticket)}"
    ]

    prereqs = tickets_mod.prerequisites(ticket)
    if prereqs:
        unmet = tickets_mod.unmet_prerequisites(ticket)
        body.append(
            "\n**Depends on**" + ("  ⛔ blocked" if unmet else "  ✅ all finished")
        )
        for prereq in prereqs:
            icon = "⛔" if prereq.get("status") not in tickets_mod.MET else "✅"
            body.append(
                f"  • {icon} `#{prereq['id']}` {str(prereq.get('title') or '')[:60]}"
                f" · {prereq.get('status') or ''}"
            )

    description = str(ticket.get("description") or "").strip()
    if description and description != str(ticket.get("title") or "").strip():
        body.append(f"\n{description[:900]}")

    criteria = str(ticket.get("acceptance_criteria") or "").strip()
    body.append(
        f"\n**Acceptance criteria**\n{criteria[:900]}" if criteria
        else "\n⚠️ **No acceptance criteria** — the lifecycle will refuse to make "
             "this ticket `ready`."
    )

    verdict = review_mod.latest_verdict(ticket_id)
    if verdict:
        icon = {review_mod.APPROVE: "✅", review_mod.CHANGES_REQUESTED: "🔁"}.get(
            verdict["verdict"], "⚠️"
        )
        reasons = (verdict["reasons"] or "")[:300]
        body.append(f"\n**Review** {icon} {verdict['verdict']} — {reasons}")

    runs = tracker.get_ticket_runs(ticket_id)
    if runs:
        body.append("\n**Runs**")
        for run in runs[-3:]:
            branch = run.get("git_branch") or ""
            # Where it forked from, when that was not simply HEAD: a run stacked
            # on a prerequisite's branch built on different code.
            base = run.get("base_branch") or ""
            body.append(
                f"  • #{run['id']} {run.get('status', '?')}"
                + (f" · `{branch}`" if branch else "")
                + (f" · on `{base}`" if base and base != "HEAD" else "")
            )

    history = tickets_mod.events(ticket_id)
    if history:
        body.append("\n**History**")
        for event in history[-5:]:
            move = (
                f"{event.get('from_status')} → {event.get('to_status')}"
                if event.get("from_status") != event.get("to_status") else "note"
            )
            note = (event.get("note") or "").strip()
            body.append(
                f"  • {move} by {event.get('actor', '?')}"
                + (f" — {note[:120]}" if note else "")
            )

    return f"🎫 #{ticket_id} {str(ticket.get('title') or '')[:200]}", "\n".join(body)
