"""Failure triage — the cheap second opinion on a ticket that went wrong.

A failing ticket already records everything needed to understand it: the run's
status, the verification gate's own line, the run's log, the reviewer's
objections, the budget stop, the refused merge. What it did not record was the
one thing a person actually wants — *what kind* of failure this was, and
therefore what to do next. Working that out meant opening the dashboard and
reading the evidence by hand, which is exactly the work a cheap model is good
at and exactly the work nobody does at 2am.

This module is that model. Given a ticket, it gathers the evidence already in
the tracker, asks one bounded question, and writes one short diagnosis into the
ticket's history: a :data:`CATEGORIES` category, a plain-language summary, and a
suggested next step.

Four properties keep it from becoming another thing that can break a build:

  - **It is advisory only.** It never moves a ticket, starts a run, retries a
    build or changes a budget. The only thing it writes is one
    ``ticket_events`` note credited to :data:`ACTOR`, with the ticket's status
    unchanged on both sides. Deciding what to do about a failure stays a
    person's call; triage only shortens the reading.
  - **It is on by default**, and ``ENG_CREW_TRIAGE_ENABLED=false`` turns it
    off. With it off nothing here runs, nothing is recorded, and no model is
    called. ``eng-crew triage <id>`` is the exception: a person
    asking directly gets an answer whether or not the automatic hook is on.
  - **It is best-effort, and a non-answer is not a verdict.** A model that
    cannot be reached, errors, returns nothing or returns something
    unparseable records *no* diagnosis — it logs why and returns None.
    A guess recorded as a diagnosis would be worse than no diagnosis, because
    the next person would act on it.
  - **A recorded fact beats the model.** Two categories are not opinions:
    a budget stop and a refused merge are written into the ticket's history by
    :mod:`eng_crew.budget` and :mod:`eng_crew.basing`. Those are read straight
    out of the events, so they are right even with no model running at all,
    and they override whatever the model guessed.

It is meant for a local model — the default provider is :data:`DEFAULT_PROVIDER`
(Ollama), which costs nothing — so the call is deliberately *not* charged to the
ticket's budget and not logged against the run. A ticket that has run out of
spend authority is one of the cases most worth triaging, and a diagnosis that
needed authorising would never arrive.
"""
from __future__ import annotations

import json
import logging
import re
import threading
from pathlib import Path
from typing import Any, Callable

from . import failed_tests, prompts, tracker

log = logging.getLogger(__name__)

#: A tracker row — a ticket, a run, a ticket event — as sqlite hands it back.
Row = dict[str, Any]

#: A diagnosis: a category, a plain summary, a suggested next step, and
#: whether it came from the model or straight out of the ticket's events.
Diagnosis = dict[str, str]

#: The agent role whose provider/model the triage call uses. Configure with
#: ENG_CREW_TRIAGE_PROVIDER / ENG_CREW_TRIAGE_MODEL.
ROLE = "triage"

#: Who the ticket's history credits. Not a person — see tickets.ROBOTS — which
#: is the point: a diagnosis is a suggestion to one, not a decision.
ACTOR = "triage"

#: Every note this module writes starts here, so the history is greppable and
#: :func:`latest_diagnosis` can read its own work back.
NOTE_PREFIX = "triage:"

#: How the suggested next step is introduced, in the note and on the phone.
NEXT_STEP_PREFIX = "Next step:"

#: How a diagnosis reads at the top of a Discord push.
PUSH_PREFIX = "Triage"

#: The only categories a diagnosis may carry. Anything else the model invents
#: lands on "unknown" rather than inventing an eighth kind of failure.
CATEGORIES: tuple[str, ...] = (
    "real_bug",
    "flaky_test",
    "environment",
    "unclear_criteria",
    "budget_exhausted",
    "merge_conflict",
    "unknown",
)

#: What each category is called where a person reads it.
LABELS: dict[str, str] = {
    "real_bug": "Real bug",
    "flaky_test": "Flaky test",
    "environment": "Environment",
    "unclear_criteria": "Unclear criteria",
    "budget_exhausted": "Budget exhausted",
    "merge_conflict": "Merge conflict",
    "unknown": "Unknown",
}

#: The facts about a ticket that are worth a diagnosis. Deliberately the same
#: set :mod:`eng_crew.notify` pushes about: a ticket that needs a person is a
#: ticket worth having read for them first. Spelled out rather than imported so
#: that renaming one of notify's kinds fails a test instead of silently ending
#: the triage (tests/test_ticket_triage.py).
TRIGGERS: frozenset[str] = frozenset({
    "run_failed", "changes_requested", "review_unavailable",
    "budget_stopped", "conflict",
})

#: A local model, so triage costs nothing and works offline. Overridable.
DEFAULT_PROVIDER = "ollama"
DEFAULT_MODEL = "llama3.2"

#: How much of a run's log the model is shown, counted from the end — the tail
#: is where a failure is. Override with ENG_CREW_TRIAGE_MAX_LOG_CHARS.
MAX_LOG_CHARS = 8000

#: How long the one call may take before it is given up on. A local model on a
#: cold start is slow; a transition waiting on it is not allowed to be.
TIMEOUT_SECONDS = 60.0

#: What is left in place of the output a limit cut away.
TRUNCATION_NOTE = "[… earlier output truncated …]"

#: How many of a ticket's history events the model is shown, and how much of
#: each. A history is a timeline, not a transcript.
MAX_EVENTS = 40
MAX_EVENT_CHARS = 300

#: The shape an Ollama model's reply is held to. Ollama's structured output
#: constrains decoding to this schema, so the model cannot preface its answer
#: with paragraphs of reasoning — which is what made a 30B local model take
#: over a minute to say three things.
OLLAMA_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "category": {"type": "string", "enum": list(CATEGORIES)},
        "summary": {"type": "string"},
        "next_step": {"type": "string"},
    },
    "required": ["category", "summary", "next_step"],
}

#: Providers that drive an agentic session with file tools. A triage agent that
#: can edit the code it is diagnosing is not advisory, so a CLI provider is
#: rerouted onto the sandboxed, tool-less session the ticket reviewer uses
#: (:mod:`eng_crew.review`) rather than being trusted as configured.
_EDITING_PROVIDERS = frozenset({"claude_cli", "gemini_cli"})


def _settings(settings: Any = None) -> Any:
    if settings is not None:
        return settings
    from .config import settings as _default
    return _default


def enabled(settings: Any = None) -> bool:
    """Whether a failing ticket is triaged automatically. On by default."""
    return bool(getattr(_settings(settings), "triage_enabled", True))


def max_log_chars(settings: Any = None) -> int:
    """How much of a run's log one triage is shown before it is truncated."""
    value = getattr(_settings(settings), "triage_max_log_chars", MAX_LOG_CHARS)
    return int(value or MAX_LOG_CHARS)


def timeout_seconds(settings: Any = None) -> float:
    value = getattr(_settings(settings), "triage_timeout_seconds", TIMEOUT_SECONDS)
    return float(value or TIMEOUT_SECONDS)


def triage_config(settings: Any = None) -> dict[str, Any]:
    """The provider/model the diagnosis will use, and whether to sandbox it.

    Unlike every other role this does *not* fall through to the active stack or
    the global provider: triage is a local-model feature, and inheriting
    whichever expensive model the project builds with is not what switching it
    on asks for. Only ``ENG_CREW_TRIAGE_PROVIDER`` / ``_MODEL`` change it.
    """
    cfg = _settings(settings)
    provider = str(getattr(cfg, "triage_provider", None) or DEFAULT_PROVIDER).strip()
    model = str(getattr(cfg, "triage_model", None) or DEFAULT_MODEL).strip()
    if provider in _EDITING_PROVIDERS:
        from . import review as review_mod

        return {
            "provider": review_mod._SANDBOX_PROVIDER,
            "model": model if provider == review_mod._SANDBOX_PROVIDER
            else review_mod._SANDBOX_MODEL,
            "sandbox": True,
        }
    return {"provider": provider, "model": model, "sandbox": False}


# -- the lifecycle hook --------------------------------------------------------

def wanted(kind: str, settings: Any = None) -> bool:
    """Whether this fact about a ticket will be triaged automatically."""
    return enabled(settings) and kind in TRIGGERS


# A diagnosis is one model call, and a local model can take a minute over it.
# The transition that triggered it must not wait that long — it may be a
# dashboard request or a Discord command — so automatic triage runs on a
# thread of its own. One at a time, because a burst of failures should queue
# on the local model rather than load it N times over. The threads are not
# daemons: a CLI process that recorded a failure waits for its diagnosis on
# the way out instead of dropping it.
_ONE_AT_A_TIME = threading.Lock()
_PENDING: set[threading.Thread] = set()
_PENDING_LOCK = threading.Lock()


def in_background(fn: Callable[..., Any], *args: Any) -> threading.Thread:
    """Run ``fn(*args)`` on a triage thread. Never raises into the caller."""
    def work() -> None:
        try:
            with _ONE_AT_A_TIME:
                fn(*args)
        except Exception as exc:
            log.warning("background triage failed: %s", exc)
        finally:
            # The tracker keeps one connection per thread; this thread is done.
            tracker.close_connection()
            with _PENDING_LOCK:
                _PENDING.discard(thread)

    thread = threading.Thread(target=work, name="eng-crew-triage", daemon=False)
    with _PENDING_LOCK:
        _PENDING.add(thread)
    thread.start()
    return thread


def wait(timeout: float | None = None) -> bool:
    """Block until every queued triage has finished. True if none are left."""
    with _PENDING_LOCK:
        threads = list(_PENDING)
    for thread in threads:
        thread.join(timeout)
    with _PENDING_LOCK:
        return not any(t.is_alive() for t in _PENDING)


def on_ticket_event(ticket_id: int, kind: str, reason: str = "",
                    *, settings: Any = None) -> Diagnosis | None:
    """Triage a ticket because something happened to it that needs a person.

    Called from :func:`eng_crew.notify.ticket_event`, which is where every
    surface's "this ticket is waiting on you" fact is already recognised.
    Returns None — doing nothing at all — unless triage is switched on and this
    is one of :data:`TRIGGERS`, or when the ticket is already being diagnosed
    because a person asked.
    """
    cfg = _settings(settings)
    if not enabled(cfg) or kind not in TRIGGERS:
        return None
    if not _claim(ticket_id):
        return None
    try:
        return diagnose(ticket_id, kind=kind, reason=reason, settings=cfg)
    finally:
        _release(ticket_id)


# -- asking for a diagnosis ----------------------------------------------------
#
# The dashboard's Diagnose button and Discord's /triage. Both share one
# pre-flight (:func:`refusal`) so they cannot disagree about what can be
# diagnosed, and both work whether or not automatic triage is switched on:
# clicking is asking. `eng-crew triage <id>` predates them and is looser — it
# diagnoses any ticket it is pointed at.

class TriageRefused(Exception):
    """There is nothing about this ticket to diagnose right now."""


#: Tickets past needing a diagnosis: their failures, if any, are history.
_SETTLED = frozenset({"done", "shipped"})

_diagnosing: set[int] = set()
_diagnosing_lock = threading.Lock()


def diagnosing(ticket_id: int) -> bool:
    """Whether a diagnosis of this ticket is running in this process."""
    with _diagnosing_lock:
        return int(ticket_id) in _diagnosing


def _claim(ticket_id: int) -> bool:
    with _diagnosing_lock:
        if int(ticket_id) in _diagnosing:
            return False
        _diagnosing.add(int(ticket_id))
        return True


def _release(ticket_id: int) -> None:
    with _diagnosing_lock:
        _diagnosing.discard(int(ticket_id))


def failure_kind(ticket_id: int, settings: Any = None) -> str:
    """Which of :data:`TRIGGERS` this ticket is in right now, or "" for none.

    The same facts the automatic hook fires on, read from the ticket's present
    state rather than from the moment they happened — so a failure from before
    triage was switched on can still be diagnosed, and a ticket that has since
    been built, reviewed or resolved past its failure is not offered one.
    """
    from . import basing, tickets
    from . import budget as budget_mod
    from . import resolve as resolve_mod
    from . import review as review_mod

    row = tracker.get_backlog_item(ticket_id)
    if not row:
        return ""
    status = row.get("status") or ""
    if status in _SETTLED:
        return ""
    state = budget_mod.status(ticket_id, settings)
    if state and state.get("exhausted"):
        return "budget_stopped"
    if status == tickets.IN_REVIEW:
        verdict = review_mod.latest_verdict(ticket_id) or {}
        if verdict.get("verdict") == review_mod.CHANGES_REQUESTED:
            return "changes_requested"
        if (review_mod.awaiting_review(ticket_id) is not None
                and review_mod.why_unreviewed(ticket_id)):
            return "review_unavailable"
    if status == tickets.IN_PROGRESS:
        return ""
    run = tracker.get_ticket_run(ticket_id) or {}
    if run.get("status") == "failed" or status == tickets.REJECTED:
        return "run_failed"
    if status in (tickets.BACKLOG, tickets.READY):
        # A refused merge is a failure until a build starts or a resolution
        # lands after it.
        for event in reversed(tickets.events(ticket_id)):
            note = (event.get("note") or "").strip()
            if (event.get("to_status") == tickets.IN_PROGRESS
                    or note.startswith(f"{resolve_mod.NOTE_PREFIX} resolved")):
                break
            if note.startswith(basing.CONFLICT_NOTE_PREFIX):
                return "conflict"
    return ""


def refusal(ticket_id: int, settings: Any = None) -> str | None:
    """Why a diagnosis of this ticket cannot start, or None if it can."""
    row = tracker.get_backlog_item(ticket_id)
    if not row:
        return f"there is no ticket {ticket_id}"
    if diagnosing(ticket_id):
        return f"#{ticket_id} is already being diagnosed"
    if not failure_kind(ticket_id, settings):
        return (f"#{ticket_id} has nothing to diagnose — it is "
                f"{row.get('status')} and nothing about it has failed")
    return None


def start(ticket_id: int, settings: Any = None) -> str | None:
    """Diagnose a ticket on a triage thread. The refusal, or None once started.

    For a surface that answers at once and lets the history carry the outcome
    (the dashboard). The ticket counts as being diagnosed from this call on, so
    a second click is refused rather than queued.
    """
    reason = refusal(ticket_id, settings)
    if reason:
        return reason
    kind = failure_kind(ticket_id, settings)
    if not _claim(ticket_id):
        return f"#{ticket_id} is already being diagnosed"

    def work() -> None:
        try:
            diagnose(ticket_id, kind=kind, settings=settings)
        finally:
            _release(ticket_id)

    in_background(work)
    return None


def request(ticket_id: int, settings: Any = None) -> Diagnosis | None:
    """Diagnose a ticket now and return the diagnosis (None if none was made).

    For a surface that waits for the answer itself (Discord's /triage, on its
    executor). Raises :class:`TriageRefused` with :func:`refusal`'s reason.
    Queues behind any automatic triage running, like every other diagnosis.
    """
    reason = refusal(ticket_id, settings)
    if reason:
        raise TriageRefused(reason)
    kind = failure_kind(ticket_id, settings)
    if not _claim(ticket_id):
        raise TriageRefused(f"#{ticket_id} is already being diagnosed")
    try:
        with _ONE_AT_A_TIME:
            return diagnose(ticket_id, kind=kind, settings=settings)
    finally:
        _release(ticket_id)


# -- the diagnosis -------------------------------------------------------------

def diagnose(ticket_id: int, *, kind: str = "", reason: str = "",
             settings: Any = None) -> Diagnosis | None:
    """Read a ticket's recorded evidence and record a diagnosis of its failure.

    Returns ``{category, summary, next_step, source}``, or None when no
    diagnosis could be made — which is a real outcome, not an error: an
    unreachable model, an unparseable reply and a ticket that does not exist
    all leave the history untouched.

    Never raises. It is called from inside a status change, and a diagnosis
    that could refuse a transition would be a worse feature than no diagnosis.
    """
    try:
        return _diagnose(ticket_id, kind=kind, reason=reason, settings=settings)
    except Exception as exc:
        log.warning("could not triage ticket %s: %s", ticket_id, exc)
        return None


def _diagnose(ticket_id: int, *, kind: str, reason: str,
              settings: Any) -> Diagnosis | None:
    from . import tickets

    cfg = _settings(settings)
    ticket = tracker.get_backlog_item(ticket_id)
    if not ticket:
        log.warning("triage: no ticket %s", ticket_id)
        return None

    history = tickets.events(ticket_id)
    recorded = recorded_category(ticket_id, kind=kind, events=history)
    answer = _ask(ticket, history, kind=kind, reason=reason, settings=cfg)

    if answer is None:
        if not recorded:
            # Nothing judged the failure and nothing in the history settles it.
            # Recording a guess here would be worse than recording nothing.
            return None
        diagnosis = _from_the_record(recorded, ticket_id, history, reason)
    else:
        diagnosis = {
            # A budget stop and a refused merge are facts, not readings of the
            # evidence; the model's summary of them is still worth keeping.
            "category": recorded or answer["category"],
            "summary": answer["summary"],
            "next_step": answer["next_step"],
            "source": "model",
        }

    tickets.note(ticket_id, ACTOR, note_text(diagnosis))
    return diagnosis


def note_text(diagnosis: Diagnosis) -> str:
    """The one line (and a bit) a diagnosis leaves in the ticket's history."""
    return (
        f"{NOTE_PREFIX} {diagnosis['category']} — {diagnosis['summary']}\n"
        f"{NEXT_STEP_PREFIX} {diagnosis['next_step']}"
    )


def push_line(diagnosis: Diagnosis | None) -> str:
    """How a diagnosis reads in a Discord notification, or "" for none."""
    if not diagnosis:
        return ""
    category = diagnosis.get("category") or "unknown"
    return (
        f"{PUSH_PREFIX}: **{LABELS.get(category, category)}** (`{category}`) — "
        f"{NEXT_STEP_PREFIX} {diagnosis.get('next_step') or '(none given)'}"
    )


def latest_diagnosis(ticket_id: int) -> Row | None:
    """The most recent diagnosis recorded on a ticket, or None."""
    from . import tickets

    for event in reversed(tickets.events(ticket_id)):
        if event.get("actor") != ACTOR:
            continue
        note = (event.get("note") or "")
        if not note.startswith(NOTE_PREFIX):
            continue
        body = note[len(NOTE_PREFIX):].strip()
        head, _, rest = body.partition("\n")
        category, _, summary = head.partition("—")
        step = rest.strip()
        if step.startswith(NEXT_STEP_PREFIX):
            step = step[len(NEXT_STEP_PREFIX):].strip()
        return {
            "category": category.strip(),
            "summary": summary.strip(),
            "next_step": step,
            "at": event.get("created_at"),
        }
    return None


# -- what the history already settles -----------------------------------------

def recorded_category(ticket_id: int, *, kind: str = "",
                      events: list[Row] | None = None) -> str:
    """The category the ticket's own records establish, or "" if none do.

    Two of the seven are recorded facts rather than judgements, so triage knows
    them without a model: :mod:`eng_crew.budget` writes a stop into the history
    when a ticket's spend authority refuses the next paid step, and
    :mod:`eng_crew.basing` writes a conflict when a build is refused because
    its prerequisites' branches will not combine.
    """
    from . import basing, tickets
    from . import budget as budget_mod

    if kind == "conflict":
        return "merge_conflict"
    if kind == "budget_stopped":
        return "budget_exhausted"
    history = events if events is not None else tickets.events(ticket_id)
    for event in reversed(history):
        note = (event.get("note") or "").strip()
        actor = event.get("actor") or ""
        if note.startswith(basing.CONFLICT_NOTE_PREFIX):
            return "merge_conflict"
        if actor == budget_mod.ACTOR and note.startswith(budget_mod.STOP_NOTE_PREFIX):
            return "budget_exhausted"
    return ""


#: What to do about the two failures the record settles on its own. Neither
#: needs a model to work out, and neither is retryable: both wait on a person
#: with authority the agents do not have.
FROM_THE_RECORD: dict[str, dict[str, str]] = {
    "budget_exhausted": {
        "summary": "the ticket reached its spending budget, so the next paid "
                   "step was never started — nothing about the work itself failed",
        "next_step": "raise the ticket's budget (`eng-crew budget <id> <amount>`, "
                     "or the dashboard) if the work is worth more, or close the ticket",
    },
    "merge_conflict": {
        "summary": "the build was refused before it started because the ticket's "
                   "prerequisites' branches will not combine with each other or HEAD",
        "next_step": "resolve the prerequisite conflicts with `eng-crew resolve <id>` "
                     "(or `/resolve <id>` in Discord), then build it again",
    },
}


def _from_the_record(category: str, ticket_id: int, events: list[Row],
                     reason: str) -> Diagnosis:
    """A diagnosis built from the history alone, for when no model answered."""
    template = FROM_THE_RECORD.get(category, {})
    detail = _one_line(reason) or _one_line(_latest_note(events, category))
    summary = template.get("summary", "the ticket needs a person")
    if detail:
        summary = f"{summary} ({detail})"
    return {
        "category": category,
        "summary": summary,
        "next_step": template.get("next_step", "read the ticket's history"),
        "source": "events",
    }


def _latest_note(events: list[Row], category: str) -> str:
    from . import basing
    from . import budget as budget_mod

    marker = (basing.CONFLICT_NOTE_PREFIX if category == "merge_conflict"
              else budget_mod.STOP_NOTE_PREFIX)
    for event in reversed(events or []):
        note = (event.get("note") or "").strip()
        if note.startswith(marker):
            return note[len(marker):].strip()
    return ""


# -- the evidence --------------------------------------------------------------

def evidence(ticket: Row, events: list[Row], *, kind: str = "",
             reason: str = "", settings: Any = None) -> str:
    """Everything already recorded about why this ticket needs a person.

    Only recorded facts: the ticket and its criteria, the latest run's status
    and the verification gate's own summary line, the tail of that run's log,
    the latest review verdict, and the ticket's history. Nothing here reads the
    project's code or runs anything.
    """
    cfg = _settings(settings)
    limit = max_log_chars(cfg)
    run = tracker.get_ticket_run(int(ticket.get("id") or 0)) or {}

    parts = [
        "## Ticket",
        f"#{ticket.get('id')} {str(ticket.get('title') or 'untitled').strip()}",
        f"project: {ticket.get('project_path') or '?'} · status: "
        f"{ticket.get('status') or '?'} · area: {ticket.get('area') or 'Unassigned'}",
        "",
        str(ticket.get("description") or "(no description)").strip(),
        "",
        "## Acceptance criteria",
        str(ticket.get("acceptance_criteria") or "").strip()
        or "(none recorded — which may itself be the problem)",
        "",
        "## What just happened",
        f"{kind or 'a failure was recorded'}"
        + (f" — {_one_line(reason)}" if reason else ""),
    ]

    if run:
        parts += [
            "",
            "## The latest run",
            f"run {run.get('id')} finished as {run.get('status') or 'unknown'} "
            f"on branch {run.get('git_branch') or '(none)'}, built on "
            f"{run.get('base_branch') or 'HEAD'}",
        ]
        summary = _tail(str(run.get("final_summary") or "").strip(), limit)
        if summary:
            parts += ["", "### The run's final summary (the gate's own words)",
                      summary]
        for title, body in failure_data(run, limit):
            parts += ["", f"### {title}", body]
        tail = log_tail(run, limit)
        if tail:
            parts += ["", "### The end of the run's log", tail]

    verdict = _latest_verdict(int(ticket.get("id") or 0))
    if verdict:
        parts += ["", "## The last review verdict",
                  f"{verdict.get('verdict')} — {_one_line(verdict.get('reasons'))}"]

    parts += ["", "## The ticket's history (oldest first)", _history(events)]
    return "\n".join(parts)


def failure_data(run: Row | None, limit: int) -> list[tuple[str, str]]:
    """The run's failed test names and its last repair pass's closing note, as
    (title, text) pairs whose texts together are at most ``limit`` characters.

    The note may have at least a third of the room; it is cut from its start.
    """
    from . import verify
    from .agents.verifier import REPAIR_EVENT_PREFIX

    run = run or {}
    repairs = [e for e in tracker.get_run_events(int(run.get("id") or 0))
               if str(e.get("agent_name")).startswith(REPAIR_EVENT_PREFIX)]
    note = str(repairs[-1].get("result_text") or "").strip() if repairs else ""
    # A pass cut off by its turn limit left no account of its work.
    if verify.TRUNCATION_MARKER in note:
        note = ""
    if note:
        note = failed_tests.redact(note, str(run.get("project_path") or ""))

    names = failed_tests.as_text(failed_tests.load(run.get("failed_tests")),
                                 limit - min(len(note), limit // 3))
    room = limit - len(names)
    if len(note) > room:
        marker = f"{TRUNCATION_NOTE}\n"
        note = marker + note[len(note) - room + len(marker):] if room > len(marker) else ""
    found = [("The checks that failed (read from their output)", names),
             ("The last repair pass's closing note", note)]
    return [(title, body) for title, body in found if body]


def log_tail(run: Row | None, limit: int) -> str:
    """The end of a run's log file, truncated to ``limit`` characters.

    Best effort: a log that was never written, has been deleted, or cannot be
    read is simply not part of the evidence. The *end* is what matters — a
    failure is at the bottom of a log, not the top.
    """
    path = str((run or {}).get("log_path") or "").strip()
    if not path:
        return ""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        log.info("triage: could not read the run log %s: %s", path, exc)
        return ""
    return _tail(text.strip(), limit)


def _tail(text: str, limit: int) -> str:
    """The last ``limit`` characters of ``text``, saying so when it cut."""
    body = text or ""
    if limit <= 0 or len(body) <= limit:
        return body
    return f"{TRUNCATION_NOTE}\n{body[-limit:]}"


def _history(events: list[Row]) -> str:
    lines = []
    for event in (events or [])[-MAX_EVENTS:]:
        note = _one_line(event.get("note"), MAX_EVENT_CHARS)
        moved = ""
        if event.get("from_status") != event.get("to_status"):
            moved = f" {event.get('from_status')} -> {event.get('to_status')}"
        lines.append(
            f"- {event.get('created_at') or '?'} {event.get('actor') or '?'}"
            f"{moved}: {note or '(no note)'}"
        )
    return "\n".join(lines) or "(no history)"


def _latest_verdict(ticket_id: int) -> Row | None:
    from . import review as review_mod

    try:
        return review_mod.latest_verdict(ticket_id)
    except Exception:                                          # pragma: no cover
        return None


# -- the one model call --------------------------------------------------------

def _ask(ticket: Row, events: list[Row], *, kind: str, reason: str,
         settings: Any) -> Diagnosis | None:
    """Ask the configured model for a diagnosis. None if it did not give one."""
    from .agents.base import BaseAgent

    model_cfg = triage_config(settings)
    prompt = prompts.render(
        "triage-failure",
        categories="\n".join(f"- {name}" for name in CATEGORIES),
        evidence=evidence(ticket, events, kind=kind, reason=reason,
                          settings=settings),
    )
    extra: dict[str, Any] = {"timeout": timeout_seconds(settings)}
    if model_cfg["provider"] == "ollama":
        # A local reasoning model (qwen3, deepseek-r1) left to itself thinks
        # for thousands of tokens and then answers in prose; with no thinking
        # phase and the reply held to the schema it answers in seconds.
        extra.update(think=False, format=OLLAMA_SCHEMA)
    if model_cfg["sandbox"]:
        from . import review as review_mod

        extra.update(review_mod.SANDBOX_KWARGS)
    try:
        # run_id is deliberately 0: the call is not logged against the run and
        # so is never charged to the ticket's budget. See the module docstring.
        result = BaseAgent(settings).call(
            prompt, role=ROLE,
            override={"provider": model_cfg["provider"], "model": model_cfg["model"]},
            extra=extra,
        )
    except Exception as exc:
        log.warning("the triage model %s/%s could not be reached: %s",
                    model_cfg["provider"], model_cfg["model"], exc)
        return None
    answer = parse(getattr(result, "text", ""))
    if answer is None:
        log.warning(
            "the triage model %s/%s gave no readable diagnosis: %r",
            model_cfg["provider"], model_cfg["model"],
            (getattr(result, "text", "") or "")[:200],
        )
    return answer


#: The three things the reply must carry, and the labels a model actually uses
#: for them. Longest alias first so "suggested next step" is not read as a
#: summary of something.
_FIELD_ALIASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("category", ("failure category", "category")),
    ("summary", ("summary", "what happened")),
    ("next_step", ("suggested next step", "next step", "next_step", "suggestion")),
)

#: Stripped before a line is matched, so "**CATEGORY:**" and "`real_bug`" read
#: the same as the plain words the prompt asked for.
_DECORATION = str.maketrans({"*": "", "`": "", "_": " ", "#": ""})


def parse(text: str) -> Diagnosis | None:
    """``{category, summary, next_step}`` from the model's reply, or None.

    None for anything that does not carry all three — an empty reply, a refusal,
    a paragraph of prose. That is not a strict format for its own sake: a reply
    nobody can read is not a diagnosis, and :func:`diagnose` records nothing
    rather than inventing one.
    """
    structured = _parse_json(text)
    if structured is not None:
        return structured
    fields: dict[str, str] = {}
    current = ""
    for raw in str(text or "").splitlines():
        line = raw.translate(_DECORATION).strip().lstrip("->").strip()
        if not line:
            continue
        key, value = _labelled(line)
        if key:
            current = key
            fields[key] = value
        elif current:
            fields[current] = f"{fields.get(current, '')} {line}".strip()

    category = _category(fields.get("category", ""))
    summary = " ".join(fields.get("summary", "").split())
    next_step = " ".join(fields.get("next_step", "").split())
    if not category or not summary or not next_step:
        return None
    return {"category": category, "summary": summary, "next_step": next_step}


def _parse_json(text: str) -> Diagnosis | None:
    """The diagnosis from a JSON reply (:data:`OLLAMA_SCHEMA`), or None.

    None both for a reply that is not JSON — the labelled-lines reader then
    gets its turn — and for JSON missing one of the three fields.
    """
    raw = str(text or "").strip()
    if not raw.startswith("{"):
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    category = _category(str(data.get("category") or ""))
    summary = " ".join(str(data.get("summary") or "").split())
    next_step = " ".join(str(data.get("next_step") or "").split())
    if not category or not summary or not next_step:
        return None
    return {"category": category, "summary": summary, "next_step": next_step}


def _labelled(line: str) -> tuple[str, str]:
    """(field, value) when this line opens one of the fields, else ("", "")."""
    low = line.lower()
    for key, aliases in _FIELD_ALIASES:
        for alias in aliases:
            if not low.startswith(alias):
                continue
            rest = line[len(alias):].lstrip()
            if rest[:1] in (":", "-", "—", "="):
                return key, rest[1:].strip()
            if not rest:
                return key, ""
    return "", ""


def _category(value: str) -> str:
    """The first word of the model's category, as one of :data:`CATEGORIES`.

    A category outside the seven is "unknown": the point of a fixed set is that
    a surface can rely on it, and an eighth name invented on the spot carries
    no more information than admitting ignorance.
    """
    words = re.findall(r"[A-Za-z_][A-Za-z_ -]*", value or "")
    if not words:
        return ""
    name = words[0].strip().lower().replace(" ", "_").replace("-", "_")
    return name if name in CATEGORIES else "unknown"


def _one_line(text: Any, limit: int = 400) -> str:
    flat = " ".join(str(text or "").split())
    return flat[:limit - 1] + "…" if len(flat) > limit else flat
