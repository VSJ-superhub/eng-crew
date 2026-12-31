"""Autopilot — the queue pulls its own next ticket.

A ticket queue that needs a person to type ``/build`` once per ticket is a queue
only as fast as that person's attention. Planning writes twenty tickets in a
minute; building them was twenty messages. Autopilot closes that gap without
moving either place a person actually decides something:

  - **Approval stays at ``ready``.** Autopilot pulls from the *ready* queue and
    never approves anything into it. A ``backlog`` ticket is still a human's
    call, which is why this never calls :func:`eng_crew.dispatch.build_ticket`
    on one (that function would approve it, credited to the caller).
  - **Approval stays at merge.** A run's output is a branch, as it always was.
    Autopilot never merges, never pushes and — because ``autopilot`` is one of
    :data:`eng_crew.tickets.ROBOTS` — cannot move a ticket to ``shipped``.

What it does is exactly what ``/build`` does, so nothing new can go wrong on the
way: :func:`eng_crew.dispatch.build_ticket`, under the same lifecycle, the same
WIP limit, the same per-ticket budget, the same independent review.

It is bounded in five ways, because an agent that spends money unattended needs
to be:

  - **The switch is per project and off by default** (``projects.autopilot_enabled``),
    set from the CLI (``eng-crew autopilot <path> on``) or Discord (``/autopilot``).
  - **A daily spend cap, per project.** What autopilot's own builds may cost in
    one day (``projects.autopilot_daily_cap_usd``, else
    ``ENG_CREW_AUTOPILOT_DAILY_CAP_USD``). At the cap autopilot switches itself
    off and says so. A build a person started is their spend, not the cap's
    business.
  - **Any failure switches it off.** A failed run, a rejection, a prerequisite
    conflict or a budget stop stops the whole project's autopilot and posts the
    cause. It never retries a ticket: a thing that failed is a thing a person
    should look at, and an agent that retries unattended is how a budget
    disappears overnight.
  - **A Claude usage limit is a pause, not a failure.** The limit is
    account-wide and temporary, so it pauses autopilot for every project until
    the reset time the message names (:func:`pause_for_usage_limit`), posts that
    once, and continues by itself afterwards. Three automatic continues in one
    day is the most it takes: a fourth limit switches autopilot off and asks a
    person, so it cannot loop on a limit.
  - **It only ever fills a free slot.** The pull runs when one frees (a ticket
    reached ``done``, a claim came off) and on a periodic sweep in case that
    signal was lost; both go through the WIP limit, and a blocked ticket is
    passed over rather than refused over and over.

Nothing here raises into its caller. The hooks are in the ticket lifecycle
(:func:`eng_crew.tickets.move`) and in the one place every surface's "this
ticket needs a person" fact is already recognised
(:func:`eng_crew.notify.ticket_event`), beside the budget check, the retro and
triage, and for the same reason: every surface then behaves identically and the
Discord bot does not have to be running.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from . import tracker, usage_limit

log = logging.getLogger(__name__)

#: Who the ticket's history credits for a build autopilot started. Not a
#: person — see :data:`eng_crew.tickets.ROBOTS` — which is what keeps it out of
#: ``shipped``.
ACTOR = "autopilot"

#: Every note this module writes starts here, so a history is greppable.
NOTE_PREFIX = "autopilot:"

#: What autopilot's builds may cost one project in a day when nothing is
#: configured. Roughly three default ticket budgets: enough for a night's work,
#: not enough for a surprise.
DEFAULT_DAILY_CAP_USD = 45.0

#: How often the periodic check sweeps, when nothing is configured.
DEFAULT_POLL_SECONDS = 300.0


#: How many times a day autopilot continues by itself after a usage limit. The
#: next limit that day switches it off and asks a person instead.
MAX_LIMIT_CONTINUES_PER_DAY = 3

#: Where the usage-limit pause and today's continues are kept (``app_state``).
#: In the database, because the build that meets the limit runs in its own
#: process and the pull that must wait runs in the dashboard or the bot.
PAUSE_KEY = "autopilot.usage_limit_pause"
CONTINUES_KEY = "autopilot.usage_limit_continues"


def _now() -> datetime:
    """The current time, timezone-aware. One seam, so tests can move it."""
    return datetime.now(UTC)


def _settings(settings: Any = None) -> Any:
    if settings is not None:
        return settings
    from .config import settings as _default
    return _default


# ── The switch and the cap ────────────────────────────────────────────────────

def project_row(project_path: str) -> dict[str, Any] | None:
    return tracker.get_project_by_path(tracker.normalize_project_path(project_path))


def enabled(project_path: str) -> bool:
    """True when this project's queue pulls its own work. Default False."""
    row = project_row(project_path) or {}
    return bool(row.get("autopilot_enabled"))


def cap_for(project_path: str, settings: Any = None) -> float:
    """What autopilot may spend on this project in a day."""
    row = project_row(project_path) or {}
    own = row.get("autopilot_daily_cap_usd")
    if own is not None:
        return float(own)
    return float(getattr(_settings(settings), "autopilot_daily_cap_usd",
                         DEFAULT_DAILY_CAP_USD))


def spend_today(project_path: str) -> float:
    """What autopilot's own builds have cost this project today."""
    return tracker.autopilot_spend_today(project_path)


def state(project_path: str, settings: Any = None) -> dict[str, Any]:
    """The switch, the cap and today's spend against it — for any surface."""
    row = project_row(project_path) or {}
    cap = cap_for(project_path, settings)
    spent = spend_today(project_path)
    until = paused_until()
    read = _read_pause() if until else None
    zone = (read[1].get("zone") or "") if read else ""
    return {
        "project_path": tracker.normalize_project_path(project_path),
        "project_id": row.get("id"),
        "name": row.get("name") or "",
        "registered": bool(row),
        "enabled": bool(row.get("autopilot_enabled")),
        "cap_usd": cap,
        "spent_usd": spent,
        "remaining_usd": cap - spent,
        "at_cap": spent >= cap,
        # Set while a Claude usage limit holds every project's autopilot.
        "paused_until": until.isoformat() if until else None,
        "paused_until_text": (usage_limit.describe(until, zone, settings)
                              if until else ""),
    }


def set_enabled(project_path: str, on: bool, actor: str = "user", *,
                settings: Any = None) -> dict[str, Any]:
    """Turn a project's autopilot on or off. Returns the new state.

    Turning it on starts nothing by itself — the next freed slot or the
    periodic sweep does the first pull — so switching it on is cheap and
    switching it off is immediate.
    """
    path = tracker.normalize_project_path(project_path)
    if not tracker.get_project_by_path(path):
        # A project nobody registered has no row to hold the switch. Registering
        # it is what every other surface does with a path it is handed.
        tracker.ensure_project(path)
    tracker.set_project_autopilot(path, enabled=bool(on))
    log.info("autopilot %s for %s (by %s)", "on" if on else "off", path, actor)
    return state(path, settings)


def set_cap(project_path: str, amount: float, actor: str = "user", *,
            settings: Any = None) -> dict[str, Any]:
    """Change a project's daily spend cap for autopilot builds."""
    path = tracker.normalize_project_path(project_path)
    if not tracker.get_project_by_path(path):
        tracker.ensure_project(path)
    tracker.set_project_autopilot(path, daily_cap_usd=max(0.0, float(amount)))
    log.info("autopilot daily cap for %s set to $%.2f (by %s)",
             path, float(amount), actor)
    return state(path, settings)


# ── Stopping ──────────────────────────────────────────────────────────────────

def stop(project_path: str, cause: str, *, ticket_id: int | None = None,
         settings: Any = None) -> bool:
    """Switch a project's autopilot off and post why. True if it was on.

    Called for every stop condition, so there is one sentence for all of them:
    autopilot is off, this is what stopped it, and a person decides what
    happens next. The cause is also recorded on the ticket that caused it,
    where the rest of that ticket's history already is.
    """
    path = tracker.normalize_project_path(project_path)
    if not enabled(path):
        return False
    cfg = _settings(settings)
    try:
        tracker.set_project_autopilot(path, enabled=False)
    except Exception as exc:                                  # pragma: no cover
        log.warning("autopilot could not be switched off for %s: %s", path, exc)
        return False
    log.warning("autopilot off for %s — %s", path, cause)

    if ticket_id:
        try:
            from . import tickets

            tickets.note(ticket_id, ACTOR, f"{NOTE_PREFIX} off — {cause}")
        except Exception as exc:                              # pragma: no cover
            log.warning("autopilot stop not recorded on ticket %s: %s",
                        ticket_id, exc)
    try:
        from . import notify

        notify.autopilot_off(path, cause, ticket_id=ticket_id, settings=cfg)
    except Exception as exc:                                  # pragma: no cover
        log.warning("autopilot stop not posted for %s: %s", path, exc)
    return True


# ── A usage limit: pause, then continue ──────────────────────────────────────
#
# A Claude usage limit stops every build on the account at once, and goes away
# at a time the message names. Nothing is wrong with any ticket, so nothing is
# switched off: every project's autopilot holds until that time, and the first
# pull after it continues. The continues are counted per day, because a limit
# that keeps coming back is something a person should look at.

def _read_pause() -> tuple[str, dict[str, Any]] | None:
    raw = tracker.get_app_state(PAUSE_KEY)
    if not raw:
        return None
    try:
        pause = json.loads(raw)
        pause["until"] = datetime.fromisoformat(pause["until"])
    except Exception:
        log.warning("unreadable usage-limit pause %r — ignoring it", raw[:200])
        tracker.delete_app_state(PAUSE_KEY, expected=raw)
        return None
    return raw, pause


def _write_pause(until: datetime, message: str, zone: str) -> None:
    tracker.set_app_state(PAUSE_KEY, json.dumps({
        "until": until.astimezone(UTC).isoformat(),
        "message": message,
        "zone": zone,
        "since": _now().astimezone(UTC).isoformat(),
    }))


def paused_until() -> datetime | None:
    """When the usage-limit pause ends, or None when autopilot is not paused."""
    read = _read_pause()
    if not read:
        return None
    until = read[1]["until"]
    return until if until > _now() else None


def usage_limit_pause() -> dict[str, Any] | None:
    """The recorded usage-limit pause — ``until``, ``message``, ``zone`` — or None.

    Unlike :func:`paused_until` this still returns a pause whose reset time
    has passed but that no pull has cleared yet: that is the pause a person
    asks `/resume` to continue past.
    """
    read = _read_pause()
    return dict(read[1]) if read else None


@dataclass
class Resume:
    """What :func:`resume` found and did."""
    project_path: str
    #: "none" (no pause), "waiting" (before the reset) or "continued".
    state: str
    until: datetime | None = None
    until_text: str = ""
    message: str = ""
    switched_on: bool = False
    pull: Pull | None = None


def resume(project_path: str, actor: str = "user", *,
           settings: Any = None) -> Resume:
    """Continue a project's autopilot after a usage-limit pause, if it is over.

    Before the reset time nothing starts: the limit is still there, and a
    build would only meet it again. After it, this is the continue the next
    pull would have made, made now — and a project whose autopilot is off (the
    limit came back too often and switched it off, which asks for a person) is
    switched back on in ``actor``'s name, since asking to resume it is that
    person's answer. With no pause recorded there is nothing to resume.
    """
    path = tracker.normalize_project_path(project_path)
    cfg = _settings(settings)
    pause = usage_limit_pause()
    if not pause:
        return Resume(path, "none")
    until = pause["until"]
    found = Resume(
        path, "waiting", until=until,
        until_text=usage_limit.describe(until, pause.get("zone") or "", cfg),
        message=str(pause.get("message") or ""),
    )
    if _now() < until:
        return found

    found.state = "continued"
    if not enabled(path):
        set_enabled(path, True, actor, settings=cfg)
        found.switched_on = True
    found.pull = pull(path, settings=cfg)
    return found


def _today(now: datetime) -> str:
    return now.astimezone(UTC).strftime("%Y-%m-%d")


def continues_today(now: datetime | None = None) -> int:
    """How many times autopilot has continued after a usage limit today."""
    now = now or _now()
    try:
        record = json.loads(tracker.get_app_state(CONTINUES_KEY) or "{}")
    except ValueError:
        return 0
    return int(record.get("count") or 0) if record.get("day") == _today(now) else 0


def _count_continue(now: datetime) -> int:
    count = continues_today(now) + 1
    tracker.set_app_state(CONTINUES_KEY, json.dumps({"day": _today(now), "count": count}))
    return count


def pause_for_usage_limit(message: str, *, ticket_id: int | None = None,
                          settings: Any = None) -> dict[str, Any]:
    """A build met a Claude usage limit. Pause every project's autopilot.

    The pause lasts until the reset time read from ``message`` (one hour when
    none can be read) and is posted once, however many builds meet the same
    limit. After :data:`MAX_LIMIT_CONTINUES_PER_DAY` automatic continues today,
    a further limit switches autopilot off for every project and asks a person
    instead — the one case where the limit is a person's problem.

    Never raises: the build that met the limit must still put its ticket back.
    """
    try:
        return _pause_for_usage_limit(message, ticket_id, _settings(settings))
    except Exception as exc:                                  # pragma: no cover
        log.warning("autopilot could not pause for a usage limit: %s", exc)
        return {"paused": False, "stopped": [], "posted": False}


def _pause_for_usage_limit(message: str, ticket_id: int | None,
                           cfg: Any) -> dict[str, Any]:
    from . import notify

    now = _now()
    until = usage_limit.reset_at(message, now=now, settings=cfg)
    zone = usage_limit.zone_named_in(message)
    current = _read_pause()
    active = current is not None and current[1]["until"] > now
    if active and current is not None and current[1]["until"] >= until:
        until = current[1]["until"]
    _write_pause(until, message, zone)

    if continues_today(now) >= MAX_LIMIT_CONTINUES_PER_DAY:
        stopped: list[str] = []
        for project in tracker.list_autopilot_projects():
            path = project.get("project_path") or ""
            if path and tracker.set_project_autopilot(path, enabled=False):
                stopped.append(path)
        cause = (
            f"the Claude usage limit came back after {MAX_LIMIT_CONTINUES_PER_DAY} "
            f"automatic continues today — {message}"
        )
        if stopped:
            log.warning("autopilot off for %d project(s) — %s", len(stopped), cause)
            if ticket_id:
                try:
                    from . import tickets

                    tickets.note(ticket_id, ACTOR, f"{NOTE_PREFIX} off — {cause}")
                except Exception as exc:                      # pragma: no cover
                    log.warning("autopilot stop not recorded on ticket %s: %s",
                                ticket_id, exc)
        posted = bool(stopped) and notify.autopilot_limit_stopped(
            stopped, until, zone, message, settings=cfg)
        return {"paused": True, "until": until, "stopped": stopped, "posted": posted}

    if active:
        # The same limit, met by another build in flight: already posted.
        return {"paused": True, "until": until, "stopped": [], "posted": False}
    log.warning("autopilot paused by a Claude usage limit until %s", until.isoformat())
    posted = notify.autopilot_paused(until, zone, message, settings=cfg)
    return {"paused": True, "until": until, "stopped": [], "posted": posted}


def _usage_limit_hold(cfg: Any) -> str:
    """Why a pull must wait for a usage limit, or "" when it may go ahead.

    The first pull after the reset time is the automatic continue: it clears
    the pause (exactly once, even with two processes pulling) and counts it.
    """
    read = _read_pause()
    if not read:
        return ""
    raw, pause = read
    now = _now()
    if now < pause["until"]:
        when = usage_limit.describe(pause["until"], pause.get("zone") or "", cfg)
        return f"paused by a Claude usage limit until {when}"
    if tracker.delete_app_state(PAUSE_KEY, expected=raw):
        count = _count_continue(now)
        log.info("autopilot continues after a usage limit (%d of %d today)",
                 count, MAX_LIMIT_CONTINUES_PER_DAY)
    return ""


# ── The pull ──────────────────────────────────────────────────────────────────

@dataclass
class Pull:
    """What one pull did. ``started`` is the only thing a caller usually wants."""
    project_path: str
    started: bool = False
    ticket_id: int | None = None
    detail: str = ""


#: Projects with a pull in flight. A pull can move tickets, and a move calls
#: :func:`on_transition`, so without this one broken launcher would walk the
#: whole ready queue: launch fails, the claim comes back off, the freed slot
#: triggers the next pull. One pull per project at a time instead.
_pulling: set[str] = set()
_pulling_lock = threading.Lock()

#: The same guard across processes. The dashboard's poller, the Discord bot's
#: and a manual ``autopilot --sweep`` each run in a process of their own, and
#: two of them pulling at once used to start two builds — or have the loser
#: switch autopilot off. The claim is a row in ``app_state``, keyed per project.
PULL_LEASE_PREFIX = "autopilot.pull:"

#: A pull holds its lease for seconds; one older than this was held by a
#: process that died mid-pull, and is taken over rather than waited on.
PULL_LEASE_STALE_SECONDS = 600.0


def _take_lease(path: str) -> str:
    """Claim this project's pull for this process. The token, or "" if held."""
    token = f"{os.getpid()}:{uuid.uuid4().hex}"
    try:
        if tracker.claim_app_state(PULL_LEASE_PREFIX + path, token,
                                   stale_after=PULL_LEASE_STALE_SECONDS):
            return token
    except Exception as exc:
        log.warning("autopilot pull lease for %s could not be taken: %s", path, exc)
    return ""


def _drop_lease(path: str, token: str) -> None:
    try:
        tracker.delete_app_state(PULL_LEASE_PREFIX + path, expected=token)
    except Exception as exc:                                  # pragma: no cover
        log.warning("autopilot pull lease for %s could not be released: %s", path, exc)


def pull(project_path: str, *, settings: Any = None) -> Pull:
    """Start the first unblocked ticket in this project's ready queue.

    Everything that could refuse it is checked in the order that makes the
    refusal cheapest and the history cleanest: the switch, the daily cap (which
    switches the switch off), the WIP limit, then the queue itself. The build is
    :func:`eng_crew.dispatch.build_ticket` — the path ``/build`` takes.
    """
    path = tracker.normalize_project_path(project_path)
    cfg = _settings(settings)
    with _pulling_lock:
        if path in _pulling:
            return Pull(path, detail="a pull is already in flight for this project")
        _pulling.add(path)
    try:
        token = _take_lease(path)
        if not token:
            return Pull(path, detail="another process is already pulling for this project")
        try:
            return _pull(path, cfg)
        finally:
            _drop_lease(path, token)
    finally:
        with _pulling_lock:
            _pulling.discard(path)


def _pull(path: str, cfg: Any) -> Pull:
    try:
        if not enabled(path):
            return Pull(path, detail="autopilot is off for this project")

        held = _usage_limit_hold(cfg)
        if held:
            return Pull(path, detail=held)

        spent = spend_today(path)
        cap = cap_for(path, cfg)
        if spent >= cap:
            stop(path,
                 f"the daily spend cap is reached — ${spent:.2f} of ${cap:.2f} "
                 f"spent on autopilot builds today",
                 settings=cfg)
            return Pull(path, detail=f"daily cap reached (${spent:.2f} of ${cap:.2f})")

        from . import tickets

        wip = tickets.wip(path, cfg)
        if wip["slots"] <= 0:
            return Pull(path, detail=(
                f"WIP limit reached ({wip['in_flight']}/{wip['limit']} in flight) — "
                f"nothing was started"
            ))

        # `queue` passes over a ticket whose prerequisites are unfinished, so
        # the head of this list is the first ticket that can actually start.
        waiting = tickets.queue(path, check_shipped=False)
        if not waiting:
            return Pull(path, detail="no unblocked ticket is ready")
        ticket_id = _first_startable(waiting)
        if ticket_id is None:
            return Pull(path, detail="every ready ticket is held or blocked by its "
                                     "GitHub issue")

        from . import dispatch

        result = dispatch.build_ticket(ticket_id, actor=ACTOR, settings=cfg)
        if not result.ok and _taken_elsewhere(ticket_id):
            # Somebody else claimed the ticket between the queue read and the
            # build — a person's /build, or a pull that did not see this one.
            # That is the queue working: the ticket is being built, once.
            return Pull(path, ticket_id=ticket_id,
                        detail=f"#{ticket_id} was already claimed — {result.detail}")
        if not result.ok and tickets.unmet_prerequisites(ticket_id):
            # Blocked since the queue was read. It waits; nothing failed.
            return Pull(path, ticket_id=ticket_id, detail=result.detail)
        if not result.ok:
            # The build could not even be launched — a missing interpreter, an
            # unwritable log directory. That is the machine's problem, not this
            # ticket's, and trying the rest of the queue would only repeat it.
            stop(path, f"a build of #{ticket_id} could not be started — {result.detail}",
                 ticket_id=ticket_id, settings=cfg)
        return Pull(path, started=bool(result.started), ticket_id=ticket_id,
                    detail=result.detail)
    except Exception as exc:
        # A pull is a background convenience. It must not break the transition,
        # the sweep or the process that triggered it.
        log.warning("autopilot pull for %s failed: %s", path, exc)
        return Pull(path, detail=f"pull failed: {exc}")


def _first_startable(waiting: list[dict[str, Any]]) -> int | None:
    """The first ready ticket its GitHub issue allows to start.

    An imported ticket's issue is read again first: one that was closed or
    reassigned a minute ago must not be built. Other tickets are not touched.
    """
    from . import github_sync, tickets

    for ticket in waiting:
        ticket_id = int(ticket["id"])
        github_sync.refresh_ticket(ticket_id)
        if not github_sync.held(ticket_id) and not tickets.unmet_prerequisites(ticket_id):
            return ticket_id
    return None


def _taken_elsewhere(ticket_id: int) -> bool:
    """Whether a ticket this pull chose is now held, or finished, by someone else.

    A launch that failed puts its claim back to ``backlog``, so a ticket found
    in flight (or past it) after a refused build was claimed by another caller.
    """
    from . import tickets

    status = str((tracker.get_backlog_item(ticket_id) or {}).get("status") or "")
    return status in tickets.IN_FLIGHT or status in (tickets.DONE, tickets.SHIPPED)


# ── The hooks ─────────────────────────────────────────────────────────────────
#
# Two, and both in places every surface already passes through: the lifecycle
# itself, and the classification of "this ticket needs a person".

def on_transition(ticket_id: int, from_status: str, to_status: str, *,
                  settings: Any = None) -> Pull | None:
    """A ticket moved. Pull the next one when this freed a WIP slot.

    "Reached done" is the usual case; a claim coming back off (in_progress →
    backlog) frees a slot too, and so does a rejection — which has already
    switched autopilot off by the time this runs, so the pull finds it off.
    """
    try:
        from . import tickets

        if from_status not in tickets.IN_FLIGHT or to_status in tickets.IN_FLIGHT:
            return None
        row = tracker.get_backlog_item(ticket_id) or {}
        path = row.get("project_path") or ""
        if not path or not enabled(path):
            return None
        return pull(path, settings=settings)
    except Exception as exc:                                  # pragma: no cover
        log.warning("autopilot transition hook failed for ticket %s: %s",
                    ticket_id, exc)
        return None


def on_ticket_event(ticket_id: int, kind: str, reason: str = "", *,
                    settings: Any = None) -> bool:
    """A ticket needs a person. Switch this project's autopilot off if so.

    Called from :func:`eng_crew.notify.ticket_event`, which is where that fact
    is recognised once for every surface. Only the four failures stop
    autopilot; a ticket reaching ``done`` is the lifecycle working.
    """
    try:
        from . import notify

        if kind not in notify.AUTOPILOT_STOP_KINDS:
            return False
        row = tracker.get_backlog_item(ticket_id) or {}
        path = row.get("project_path") or ""
        if not path:
            return False
        headline = notify.HEADLINES.get(kind, kind)
        cause = f"#{ticket_id} {headline}"
        if reason:
            cause += f" — {reason}"
        return stop(path, cause, ticket_id=ticket_id, settings=settings)
    except Exception as exc:                                  # pragma: no cover
        log.warning("autopilot failure hook failed for ticket %s: %s",
                    ticket_id, exc)
        return False


# ── The periodic check ────────────────────────────────────────────────────────
#
# A signal can be lost: a run killed with its process, a transition made by a
# hand-written UPDATE, a slot freed while nothing was listening. The sweep is
# the cheap insurance — it reads the same switch and does the same pull.

def sweep(settings: Any = None) -> list[Pull]:
    """Pull once for every project whose autopilot is on.

    Each project's hand-merged tickets are shipped first, so one of them cannot
    hold the WIP slot the pull is looking for. It is done here and not in
    :func:`pull`, which runs no git command.
    """
    from . import github_sync, pull_requests, shipping

    results: list[Pull] = []
    # The GitHub import first, so holds and blockers are current for the pulls.
    try:
        for synced in github_sync.sweep(settings):
            if synced.ok:                    # just fetched
                pull_requests.keep_mergeable(synced.project_path)
    except Exception as exc:                                  # pragma: no cover
        log.warning("the GitHub sync could not run: %s", exc)
    try:
        projects = tracker.list_autopilot_projects()
    except Exception as exc:                                  # pragma: no cover
        log.warning("autopilot sweep could not read its projects: %s", exc)
        return results
    for project in projects:
        path = project.get("project_path") or ""
        if not path:
            continue
        shipping.sweep(path, settings=settings)
        results.append(pull(path, settings=settings))
    return results


_poller: threading.Thread | None = None
_poller_stop = threading.Event()


def poll_seconds(settings: Any = None) -> float:
    return max(5.0, float(getattr(_settings(settings), "autopilot_poll_seconds",
                                  DEFAULT_POLL_SECONDS)))


def start_poller(settings: Any = None, interval: float | None = None) -> threading.Thread:
    """Sweep on a daemon thread until :func:`stop_poller`. Idempotent.

    Started by the long-lived processes — the dashboard and the Discord bot —
    so a machine with either running keeps its queues moving. A CLI process is
    too short-lived to be worth a thread; ``eng-crew autopilot --sweep`` is the
    one-shot equivalent.
    """
    global _poller
    if _poller is not None and _poller.is_alive():
        return _poller
    cfg = _settings(settings)
    wait = float(interval) if interval else poll_seconds(cfg)
    _poller_stop.clear()

    def loop() -> None:
        try:
            while not _poller_stop.is_set():
                try:
                    sweep(cfg)
                except Exception as exc:                      # pragma: no cover
                    log.warning("autopilot sweep failed: %s", exc)
                _poller_stop.wait(wait)
        finally:
            # The tracker keeps one connection per thread; this one is done.
            tracker.close_connection()

    _poller = threading.Thread(target=loop, name="eng-crew-autopilot", daemon=True)
    _poller.start()
    log.info("autopilot sweeps every %.0fs", wait)
    return _poller


def stop_poller() -> None:
    """Ask the periodic check to finish. Returns without waiting for it."""
    _poller_stop.set()
