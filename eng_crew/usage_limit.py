"""A Claude usage limit is a pause, not a failure.

The Claude CLI ends a session on an account's usage limit with an error result
(:class:`eng_crew.providers.claude_cli.CLIErrorResult`) whose text reads like
"You've hit your 5-hour limit · resets 12:50am (America/Chicago)". Nothing is
wrong with the ticket that was being built when that arrives: the limit is
account-wide and it goes away by itself. So a run that stops on one is recorded
as paused (:data:`RUN_STATUS`), its ticket goes back to ``ready`` rather than
``rejected``, its worktree is kept for the next build to continue in, and
autopilot waits for the reset time instead of switching off
(:func:`eng_crew.autopilot.pause_for_usage_limit`).

This module only recognises the limit and reads its reset time. What happens
because of it lives where it happens: the pipeline, :mod:`eng_crew.run` and
:mod:`eng_crew.autopilot`.
"""
from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

log = logging.getLogger(__name__)

#: The status of a run a usage limit stopped. Terminal for that run, and not a
#: failure: it is left out of a ticket's failure history and its build count.
RUN_STATUS = "usage_limit"
#: A paused run whose work a later run continued. It is not paused any more, and
#: like the pause itself it is neither a failure nor a build.
RESUMED_STATUS = "resumed"
#: The statuses of a run the limit stopped, continued since or not.
NOT_A_BUILD = (RUN_STATUS, RESUMED_STATUS)

#: Every ticket note about a usage limit starts here, so a history is greppable.
NOTE_PREFIX = "usage limit:"

#: How long to wait when the message names no reset time eng-crew can read.
FALLBACK = timedelta(hours=1)

#: The shapes a usage-limit message comes in. Matched on the CLI's own error
#: result only, so a model that merely *mentions* a limit is never taken for one.
_LIMIT_TEXT = re.compile(
    r"\b(?:hit|reached)\s+your\b[^.\n]*\blimit\b"
    r"|\busage\s+limit\b"
    r"|\blimit\b[^\n]*\bresets?\b",
    re.IGNORECASE,
)

_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun",
     "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}

#: "resets 12:50am", "resets 5 pm", "resets Dec 14, 9am", "resets 12:50am (America/Chicago)".
_RESET = re.compile(
    r"\bresets?\b(?:\s+(?:at|on))?\s+"
    r"(?:(?P<month>[A-Za-z]{3})[a-z]*\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s+(?:at\s+)?)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>[ap])\.?m\.?"
    r"(?:\s*\((?P<zone>[A-Za-z_]+(?:/[A-Za-z0-9_+\-]+)*)\))?",
    re.IGNORECASE,
)


class UsageLimitReached(RuntimeError):
    """A run stopped on a Claude usage limit. Raised out of the pipeline.

    Carries what the next step needs: the message (for the reset time), the run
    it paused, and the branch and worktree that run left for the next build.
    """

    def __init__(self, message: str, *, run_id: int | None = None,
                 branch: str | None = None, worktree_path: str | None = None):
        super().__init__(message)
        self.message = message
        self.run_id = run_id
        self.branch = branch
        self.worktree_path = worktree_path


def is_limit_text(text: Any) -> bool:
    return bool(_LIMIT_TEXT.search(str(text or "")))


def find(exc: BaseException | None) -> str | None:
    """The usage-limit message in ``exc`` or anything it was raised from, else None.

    Only the CLI's error result counts (or this module's own exception, which
    is raised from one): an ordinary exception that happens to say "limit" —
    a turn limit, a budget cap — is a different thing entirely.
    """
    from .providers.claude_cli import CLIErrorResult

    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, UsageLimitReached):
            return exc.message
        if isinstance(exc, CLIErrorResult) and is_limit_text(exc):
            return str(exc)
        exc = exc.__cause__ or exc.__context__
    return None


# ── Time zones ────────────────────────────────────────────────────────────────

def _zone(name: str | None) -> tzinfo | None:
    """The IANA zone ``name``, or None when this machine cannot load it.

    Windows ships no zone database; without the ``tzdata`` package every zone
    lookup fails, and the caller falls back to the user's own zone.
    """
    if not name:
        return None
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:
        return None


def _local_zone() -> tzinfo:
    """The zone this machine's clock is in."""
    return datetime.now().astimezone().tzinfo or UTC


def user_zone(settings: Any = None) -> tuple[tzinfo, str]:
    """The user's time zone and its name: ``ENG_CREW_TIMEZONE``, else the machine's."""
    if settings is None:
        try:
            from .config import settings as settings
        except Exception:                                     # pragma: no cover
            settings = None
    name = str(getattr(settings, "timezone", "") or "").strip()
    zone = _zone(name)
    if zone is not None:
        return zone, name
    local = _local_zone()
    return local, str(datetime.now(local).tzname() or "")


def zone_named_in(text: Any) -> str:
    """The IANA zone a limit message names, e.g. ``America/Chicago``, else ""."""
    match = _RESET.search(str(text or ""))
    return (match.group("zone") or "") if match else ""


# ── The reset time ────────────────────────────────────────────────────────────

def parse_reset(text: Any, now: datetime | None = None,
                settings: Any = None) -> datetime | None:
    """When the limit in ``text`` resets, or None if no time can be read.

    The time is read in the zone the message names (Claude reports the
    account's own) and otherwise in the user's zone. A time with no date that
    is already past today is tomorrow's; a date already past is next year's.
    The result is timezone-aware, in that zone.
    """
    match = _RESET.search(str(text or ""))
    if not match:
        return None
    zone = _zone(match.group("zone"))
    if zone is None:
        zone, _ = user_zone(settings)
    now = (now or datetime.now(UTC)).astimezone(zone)

    hour = int(match.group("hour"))
    minute = int(match.group("minute") or 0)
    if not (1 <= hour <= 12 and 0 <= minute <= 59):
        return None
    hour = hour % 12 + (12 if match.group("ampm").lower() == "p" else 0)

    month_name = (match.group("month") or "").lower()[:3]
    if month_name:
        month = _MONTHS.get(month_name)
        if not month:
            return None
        try:
            when = now.replace(month=month, day=int(match.group("day")), hour=hour,
                               minute=minute, second=0, microsecond=0)
            if when <= now - timedelta(days=1):
                when = when.replace(year=when.year + 1)
        except ValueError:
            return None
        return when

    when = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if when <= now:
        when += timedelta(days=1)
    return when


def reset_at(text: Any, now: datetime | None = None, settings: Any = None) -> datetime:
    """When the limit in ``text`` resets — or one hour from ``now`` if unreadable."""
    now = now or datetime.now(UTC)
    when = parse_reset(text, now, settings)
    if when is None:
        log.info("no reset time in %r; waiting %s", str(text)[:120], FALLBACK)
        return now + FALLBACK
    return when


def describe(when: datetime, zone_name: str = "", settings: Any = None) -> str:
    """A reset time as a person reads it, in their zone.

    For example ``12:50 AM, Sat 12 Dec (America/Chicago)``.
    """
    zone = _zone(zone_name) if zone_name else None
    if zone is None:
        zone, own = user_zone(settings)
        zone_name = zone_name or own
    local = when.astimezone(zone)
    clock = local.strftime("%I:%M %p").lstrip("0")
    day = f"{local.strftime('%a')} {local.day} {local.strftime('%b')}"
    label = zone_name or str(local.tzname() or "")
    return f"{clock}, {day}" + (f" ({label})" if label else "")

