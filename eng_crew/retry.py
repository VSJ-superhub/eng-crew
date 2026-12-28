"""Putting a rejected ticket back in the queue — after looking at why it failed.

A rejected ticket can move back to ``ready``, and the next build will try it
again. Done blindly, that repeats the failure: a red phase that showed the
ticket's new tests pass without any change (so no code change was needed), a
build that has already failed the same way twice in a row, or work a person
looked at and turned down. :func:`check` reads the ticket's record for those
three, and :func:`retry` refuses on any of them unless the caller forces it —
which is recorded on the ticket, credited to whoever forced it.

Every surface that retries a ticket goes through :func:`retry` — Discord's
``/retry`` and ``eng-crew retry`` — so they cannot disagree about what is
retryable. The check also reports the ticket's spend against its budget, and
warns when less than :data:`LOW_BUDGET_FRACTION` of it is left, because a retry
that will be stopped by the budget is worth knowing about before it is queued.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from . import tracker

log = logging.getLogger(__name__)

#: Every note this module writes starts here, so a history is greppable.
NOTE_PREFIX = "retry:"

#: Under this share of its budget left, a retry warns before it is queued.
LOW_BUDGET_FRACTION = 0.25

#: The three reasons a retry is refused.
NO_CODE_CHANGE = "no_code_change"
SAME_FAILURE_TWICE = "same_failure_twice"
REJECTED_BY_PERSON = "rejected_by_person"

#: The line the verification gate writes when the red phase failed: the run's
#: new tests pass against the code as it was before, without the change.
RED_MARKER = "[RED]"


@dataclass
class Check:
    """What a retry of one ticket would meet. Reading it changes nothing."""
    ticket_id: int
    title: str = ""
    status: str = ""
    #: A reason no retry is possible at all — no ticket, not rejected. ``force``
    #: does not override it.
    error: str = ""
    #: ``(kind, reason)`` for each refusal that applies; ``force`` overrides these.
    refusals: list[tuple[str, str]] = field(default_factory=list)
    cause: str = ""
    spent_usd: float = 0.0
    budget_usd: float = 0.0
    remaining_usd: float = 0.0
    warning: str = ""

    @property
    def refusal(self) -> str:
        return "; ".join(reason for _, reason in self.refusals)

    def allowed(self, force: bool = False) -> bool:
        return not self.error and (force or not self.refusals)


@dataclass
class Outcome:
    """What :func:`retry` did."""
    ok: bool
    detail: str
    check: Check
    forced: bool = False
    #: The build ``build=True`` asked for (a :class:`eng_crew.dispatch.Dispatch`).
    build: Any = None


def _settings(settings: Any = None) -> Any:
    if settings is not None:
        return settings
    from .config import settings as _default
    return _default


def _gate_line(summary: str) -> str:
    """The verification gate's own line in a run's final summary, else ""."""
    from .notify import _GATE_MARKERS

    for line in str(summary or "").splitlines():
        line = line.strip()
        if any(line.startswith(marker) for marker in _GATE_MARKERS):
            return line
    return ""


def failure_of(run: dict[str, Any]) -> str:
    """How one failed run failed, in one line: the gate's line, else the first."""
    summary = str(run.get("final_summary") or "")
    line = _gate_line(summary)
    if line:
        return line
    first = next((ln.strip() for ln in summary.splitlines() if ln.strip()), "")
    return first[:300] or f"finished as {run.get('status') or 'unknown'}"


def _builds(ticket_id: int) -> list[dict[str, Any]]:
    """The ticket's builds, oldest first. A usage-limit pause is not a build."""
    from . import usage_limit

    return [r for r in tracker.get_ticket_runs(ticket_id)
            if r.get("status") not in usage_limit.NOT_A_BUILD]


def _rejection(events: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The event that last moved the ticket into ``rejected``."""
    from . import tickets

    for event in reversed(events):
        if (event.get("to_status") == tickets.REJECTED
                and event.get("from_status") != tickets.REJECTED):
            return event
    return None


def _by_a_person(event: dict[str, Any] | None) -> bool:
    """True when a person turned the work down, rather than a run failing.

    A build started from Discord settles in the name of whoever started it, so
    the actor alone does not say it: a run-settling note ("run 12 finished as
    failed", "run 12 raised") is a failed run whoever it is credited to.
    """
    from . import tickets
    from .notify import _RUN_NOTE

    if not event:
        return False
    if event.get("manual"):
        return True
    actor = (event.get("actor") or "system").strip().lower()
    if actor in tickets.ROBOTS:
        return False
    return not _RUN_NOTE.search(event.get("note") or "")


def rejected_by_person(ticket_id: int) -> bool:
    """True when this ticket's last rejection was a person turning it down."""
    from . import tickets

    return _by_a_person(_rejection(tickets.events(ticket_id)))


def closed_by_person(ticket_id: int) -> bool:
    """True when a person closed a rejected ticket with a "Closed…" note.

    A failed run leaves its ticket in ``rejected``, and there is no status for
    "and nobody is going to retry it", so the note is what says so.
    """
    from . import tickets

    for event in reversed(tickets.events(ticket_id)):
        if event.get("from_status") != event.get("to_status"):
            return False        # moved since any earlier note
        actor = (event.get("actor") or "system").strip().lower()
        if (actor not in tickets.ROBOTS
                and (event.get("note") or "").lstrip().lower().startswith("closed")):
            return True
    return False


def check(ticket_id: int, settings: Any = None) -> Check:
    """Read whether a rejected ticket may go back to ``ready``, and why not."""
    from . import budget as budget_mod
    from . import tickets

    cfg = _settings(settings)
    ticket = tracker.get_backlog_item(ticket_id)
    if not ticket:
        return Check(ticket_id, error=f"there is no ticket {ticket_id}")

    status = ticket.get("status") or tickets.BACKLOG
    result = Check(ticket_id, title=str(ticket.get("title") or ""), status=status)

    state = budget_mod.status(ticket_id, cfg) or {}
    result.spent_usd = float(state.get("spent_usd") or 0.0)
    result.budget_usd = float(state.get("budget_usd") or 0.0)
    result.remaining_usd = float(state.get("remaining_usd") or 0.0)

    if status != tickets.REJECTED:
        result.error = (f"ticket {ticket_id} is {status}, not rejected — only a "
                        f"rejected ticket can be retried")
        return result

    events = tickets.events(ticket_id)
    rejection = _rejection(events)
    builds = _builds(ticket_id)
    last = builds[-1] if builds else None

    if _by_a_person(rejection):
        assert rejection is not None
        who = rejection.get("actor") or "a person"
        why = (rejection.get("note") or "").strip()
        result.cause = f"rejected by {who}" + (f" — {why}" if why else "")
        result.refusals.append((
            REJECTED_BY_PERSON,
            f"{who} rejected this ticket" + (f" ({why})" if why else "")
            + " — a person turned the work down, so a build would not change that",
        ))
    elif last and last.get("status") == "failed":
        result.cause = f"run {last['id']} failed — {failure_of(last)}"
    elif last:
        result.cause = f"run {last['id']} finished as {last.get('status') or 'unknown'}"
    else:
        note = ((rejection or {}).get("note") or "").strip()
        result.cause = note or "no failure is recorded"

    if last and last.get("status") == "failed":
        if _gate_line(str(last.get("final_summary") or "")).startswith(RED_MARKER):
            result.refusals.append((
                NO_CODE_CHANGE,
                f"the red phase of run {last['id']} found the new tests pass "
                f"without the change — the ticket may need no code change at all, "
                f"so read it before building it again",
            ))
        if len(builds) >= 2:
            before = builds[-2]
            if (before.get("status") == "failed"
                    and failure_of(before) == failure_of(last)):
                result.refusals.append((
                    SAME_FAILURE_TWICE,
                    f"runs {before['id']} and {last['id']} failed the same way "
                    f"twice in a row ({failure_of(last)}) — a third build would "
                    f"most likely repeat it",
                ))

    diagnosis = _fresh_diagnosis(ticket_id, events, rejection)
    if diagnosis:
        result.cause += (f" · triage: {diagnosis['category']} — "
                         f"{diagnosis['summary']}")

    result.warning = budget_warning(ticket_id, result.spent_usd, result.budget_usd)
    return result


def _fresh_diagnosis(ticket_id: int, events: list[dict[str, Any]],
                     rejection: dict[str, Any] | None) -> dict[str, Any] | None:
    """The triage diagnosis recorded since the last rejection, if there is one."""
    from . import triage

    if rejection is None:
        return None
    later = events[events.index(rejection) + 1:] if rejection in events else []
    if not any(e.get("actor") == triage.ACTOR for e in later):
        return None
    return triage.latest_diagnosis(ticket_id)


def budget_warning(ticket_id: int, spent: float, budget: float) -> str:
    """A warning when less than a quarter of the budget is left, else ""."""
    remaining = budget - spent
    if budget > 0 and remaining >= budget * LOW_BUDGET_FRACTION:
        return ""
    raise_it = (f"raise it with `eng-crew budget {ticket_id} <amount>` "
                f"or on the dashboard")
    if remaining <= 0:
        return (f"the budget is spent (${spent:.2f} of ${budget:.2f}) — the next "
                f"build will be refused until you {raise_it}")
    share = remaining / budget * 100 if budget > 0 else 0
    return (f"only ${remaining:.2f} of the ${budget:.2f} budget is left "
            f"({share:.0f}%) — {raise_it} before the build")


def retry(ticket_id: int, actor: str, *, force: bool = False, build: bool = False,
          settings: Any = None) -> Outcome:
    """Move a rejected ticket back to ``ready`` if :func:`check` allows it.

    ``force`` overrides the refusals (never an error such as the ticket not
    being rejected) and is recorded in the ticket's history with ``actor``.
    Only a person can force: eng-crew itself never overrides its own check.
    ``build`` starts the build at once through
    :func:`eng_crew.dispatch.build_ticket`, under the WIP limit and the
    budget; without it the ticket waits in ``ready`` for autopilot or
    ``/build``.
    """
    from . import tickets

    cfg = _settings(settings)
    found = check(ticket_id, cfg)
    if found.error:
        return Outcome(False, found.error, found)
    if found.refusals and not force:
        return Outcome(
            False,
            f"ticket {ticket_id} was not retried: {found.refusal}. Pass force "
            f"to retry it anyway",
            found,
        )
    forced = bool(found.refusals)
    if forced and (actor or "system").strip().lower() in tickets.ROBOTS:
        return Outcome(
            False,
            f"only a person can force a retry of ticket {ticket_id} — "
            f"{actor!r} is eng-crew itself",
            found,
        )

    if forced:
        tickets.note(ticket_id, actor,
                     f"{NOTE_PREFIX} forced by {actor} past the check — {found.refusal}")
    try:
        tickets.move(ticket_id, tickets.READY, actor,
                     f"{NOTE_PREFIX} back in the queue after {found.cause}",
                     settings=cfg)
    except tickets.TransitionRefused as exc:
        return Outcome(False, str(exc), found, forced=forced)

    if not build:
        return Outcome(True, f"ticket {ticket_id} is ready", found, forced=forced)

    from . import dispatch

    started = dispatch.build_ticket(ticket_id, actor=actor, settings=cfg)
    return Outcome(True, started.detail, found, forced=forced, build=started)
