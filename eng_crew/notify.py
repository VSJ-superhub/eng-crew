"""Reaching the person when a ticket needs them — a Discord webhook push.

A ticket's whole point is that nobody has to watch it. The gap that left was at
the other end: when a ticket *did* need a person — it finished, the reviewer
asked for changes, no reviewer could be reached, the run failed, somebody
rejected it, it spent its budget, or its prerequisites' branches would not
combine — it waited silently in the tracker until
whoever dispatched it thought to look. This module closes that gap with the
cheapest push that reaches a phone: a POST to a Discord channel webhook,
optionally @mentioning one configured user so the mobile notification fires.

Four properties make it safe to wire into the lifecycle:

  - **It fires from the lifecycle, not from a surface.** The hooks are in
    :func:`eng_crew.tickets.move` and :func:`eng_crew.tickets.note`, beside the
    budget check and the retro and for the same reason: the CLI, the dashboard,
    MCP ``run_task``, Discord and a queue pull all go through them, so all five
    notify identically — and none of it needs the Discord bot to be running.
  - **It is best-effort.** A network error, a timeout or a non-2xx reply is
    logged and dropped. A build must not fail, and a status change must not be
    refused, because a chat service was unreachable.
  - **It pings only who it was told to.** ``allowed_mentions`` names the single
    configured user and parses nothing else, and the ticket's own text has its
    mention syntax defanged, so an ``@everyone`` in a title cannot wake a
    server even on a client that ignores ``allowed_mentions``.
  - **The URL is a secret.** A webhook URL is a bearer credential: anyone
    holding it can post to the channel. It is never written to a log, to
    ``ticket_events`` or to the dashboard — :func:`redact` scrubs it out of
    anything this module reports, including an exception message that
    helpfully quoted it back.

With no webhook configured, nothing here does anything at all — except the one
thing that hangs off the same recognition rather than off the push:
:mod:`eng_crew.triage`. "Which recorded fact means a ticket is waiting on a
person" is worked out once, here, for every surface; it is the right place both
to push that fact and to have it read for them, so :func:`ticket_event` asks
triage for a diagnosis before composing the message and carries the category
and suggested next step into it. Triage is on by default and best-effort in
exactly the way a push is: it cannot delay a transition past its own timeout,
and it cannot fail one at all.
"""
from __future__ import annotations

import functools
import logging
import re
import ssl
from collections import OrderedDict
from typing import Any

import certifi
import httpx

from . import failed_tests, tracker

log = logging.getLogger(__name__)

#: How long a push may take. A ticket's status change waits on this, so it is
#: short on purpose: a chat service having a bad day costs seconds, not builds.
TIMEOUT_SECONDS = 4.0

#: The things worth a push — every one of them is a ticket waiting on a person.
DONE = "done"
CHANGES_REQUESTED = "changes_requested"
REVIEW_UNAVAILABLE = "review_unavailable"
RUN_FAILED = "run_failed"
REJECTED = "rejected"
BUDGET_STOPPED = "budget_stopped"
CONFLICT = "conflict"
RESOLVED = "resolved"
RESOLVE_FAILED = "resolve_failed"
PULL_REQUEST = "pull_request"

#: The facts that switch a project's autopilot off (:mod:`eng_crew.autopilot`).
#: Each one is a ticket nobody should rebuild unattended, so the queue stops
#: pulling until a person has looked. A ticket reaching `done` is not one of
#: them — that is the lifecycle working, and it is what frees the next slot.
AUTOPILOT_STOP_KINDS: tuple[str, ...] = (
    RUN_FAILED, REJECTED, CONFLICT, BUDGET_STOPPED,
)

#: How each reads in the message's first line.
HEADLINES: dict[str, str] = {
    DONE: "is done",
    CHANGES_REQUESTED: "has changes requested",
    REVIEW_UNAVAILABLE: "has a review unavailable",
    RUN_FAILED: "had its run fail",
    REJECTED: "was rejected",
    BUDGET_STOPPED: "was stopped by its budget",
    CONFLICT: "cannot be built — its prerequisites conflict",
    RESOLVED: "has its conflicts resolved",
    RESOLVE_FAILED: "still has its conflicts",
    PULL_REQUEST: "has a pull request",
}

#: The last line of the message for the kinds where there is something to do
#: about it from the same chat the message arrived in. ``{id}`` is the ticket's.
#: A conflict is the one refusal a phone can actually clear, so it says how.
TRAILERS: dict[str, str] = {
    CONFLICT: "Resolve it here: `/resolve {id}`",
    RESOLVED: "The next build forks from it — `/build {id}`.",
    RESOLVE_FAILED: "Try again with `/resolve {id}`, or merge it by hand.",
}

#: The bracketed line the verification gate leaves in a run's final summary.
#: For a failed run that one line is the reason, and it beats "finished as
#: failed" by exactly the amount a person needs to decide what to do next.
_GATE_MARKERS = (
    "[VERIFICATION FAILED]", "[RED]", "[TEST LOCK]", "[UNTESTED]",
    "[NOT VERIFIED]", "[UNVERIFIED]",
)

#: What a run-settling note looks like (eng_crew.run._settle_ticket), so a
#: rejection that is really a failed run is reported as one.
_RUN_NOTE = re.compile(r"\brun (\d+) (?:finished as (\w+)|raised)")


#: A mention, as Discord writes one: a user, a nickname, or a role.
_MENTION = re.compile(r"<@[!&]?(\d+)>")

#: Inserted after the @ so the text still reads as what it was without being a
#: mention any client would resolve.
_ZWSP = "​"

#: One line of reason is a notification; a reviewer's full argument is a wall.
MAX_REASON_CHARS = 400

#: Discord refuses a longer message.
MAX_MESSAGE_CHARS = 2000

#: Facts already handled, so one fact is one push and one triage even if the
#: surface asks twice (a double-clicked Run review, a retried settle).
_POSTED: OrderedDict[tuple, bool] = OrderedDict()
_POSTED_MAX = 512


def forget_posted() -> None:
    """Drop the de-duplication memory. For tests, and for a long-lived process
    that has no reason to remember last week's tickets."""
    _POSTED.clear()


def _settings(settings: Any = None) -> Any:
    if settings is not None:
        return settings
    from .config import settings as _default
    return _default


def webhook_url(settings: Any = None) -> str:
    return str(getattr(_settings(settings), "discord_webhook_url", "") or "").strip()


def notify_user_id(settings: Any = None) -> str:
    return str(getattr(_settings(settings), "discord_notify_user_id", "") or "").strip()


def enabled(settings: Any = None) -> bool:
    """True when there is somewhere to post. Everything here is a no-op if not."""
    return bool(webhook_url(settings))


def redact(text: Any, settings: Any = None) -> str:
    """``text`` with the webhook URL taken out of it.

    Everything this module logs goes through here. httpx is helpful enough to
    quote the URL it could not reach into its exception message, which is
    exactly how a bearer credential ends up in a log file.
    """
    out = str(text)
    url = webhook_url(settings)
    if url:
        out = out.replace(url, "<discord webhook>")
        # Also the token on its own: a redirect or a proxy may report only the
        # tail of the path, which is the half of the URL that is the secret.
        token = url.rsplit("/", 1)[-1]
        if len(token) > 8:
            out = out.replace(token, "<redacted>")
    return out


def defang(text: Any) -> str:
    """``text`` with its mention syntax made inert.

    ``allowed_mentions`` is the real guard; this is the one behind it, for a
    client that ignores it and for the plain unpleasantness of a ticket title
    rendering as a highlighted ping.
    """
    out = _MENTION.sub(lambda m: f"@{_ZWSP}{m.group(1)}", str(text))
    for word in ("everyone", "here"):
        out = out.replace(f"@{word}", f"@{_ZWSP}{word}")
    return out


def dashboard_base(settings: Any = None) -> str:
    """Where the dashboard is, for a link somebody will tap on a phone."""
    cfg = _settings(settings)
    explicit = str(getattr(cfg, "dashboard_url", "") or "").strip()
    if explicit:
        return explicit.rstrip("/")
    host = str(getattr(cfg, "dashboard_host", "") or "127.0.0.1")
    if host in ("0.0.0.0", "::", "*", ""):
        # Bound to every interface; "0.0.0.0" is not an address you can tap.
        host = "127.0.0.1"
    return f"http://{host}:{int(getattr(cfg, 'dashboard_port', 9000))}"


def ticket_link(ticket: dict, settings: Any = None) -> str:
    """The dashboard URL for one ticket — its project page, which is where its
    status moves, budget, review, area and history are."""
    base = dashboard_base(settings)
    project_id = ticket.get("project_id")
    if project_id:
        return f"{base}/projects/{project_id}/tasks?ticket={ticket.get('id')}"
    return f"{base}/backlog"


def compose(ticket: dict, kind: str, reason: str = "",
            settings: Any = None, *, diagnosis: dict | None = None,
            run_id: int | None = None) -> dict[str, Any]:
    """The webhook payload: what happened, what it cost, why, and where to look.

    ``diagnosis`` is the failure triage of this ticket when one was made
    (:mod:`eng_crew.triage`): its category and suggested next step are the two
    things that turn "a thing went wrong" into something actionable from a
    phone. Omitted or None, the message is exactly what it was before triage.

    A failed run's message also names its failed tests (``run_id``, else the
    ticket's latest run), in the room the other lines leave.
    """
    from . import tickets

    cfg = _settings(settings)
    user_id = notify_user_id(cfg)
    spend = _spend_line(ticket, cfg)

    lines = []
    if user_id:
        lines.append(f"<@{user_id}>")
    lines.append(
        f"**#{ticket.get('id')} {HEADLINES.get(kind, kind)}** — "
        f"{defang(tickets.display_name(ticket) or 'untitled')}"
    )
    summary = tickets.display_summary(ticket)
    if summary:
        lines.append(defang(_one_line(summary)))
    detail = f"`{defang(str(ticket.get('project_path') or '?'))}`"
    if spend:
        detail += f" · {spend}"
    lines.append(detail)
    if reason:
        lines.append(defang(_one_line(reason)))
    if diagnosis:
        from . import triage as triage_mod

        lines.append(defang(_one_line(triage_mod.push_line(diagnosis))))
    last = []
    trailer = TRAILERS.get(kind)
    if trailer:
        last.append(trailer.format(id=ticket.get("id")))
    last.append(f"<{ticket_link(ticket, cfg)}>")
    if kind == RUN_FAILED:
        room = MAX_MESSAGE_CHARS - len("\n".join([*lines, *last])) - 1
        block = _failed_block(ticket, run_id, room)
        if block:
            lines.append(block)
    lines += last

    return {
        "content": "\n".join(lines),
        "allowed_mentions": {"parse": [], "users": [user_id] if user_id else []},
    }


def _failed_block(ticket: dict[str, Any], run_id: int | None, room: int) -> str:
    """The run's failed tests as a code block of at most ``room`` characters."""
    try:
        run = (tracker.get_run_detail(run_id) if run_id
               else tracker.get_ticket_run(ticket["id"])) or {}

        def inert(text: str) -> str:
            # A backtick would close the block.
            return defang(text.replace("`", "'"))

        entries = [{**e, "check": inert(e["check"]), "end": inert(e["end"]),
                    "names": [inert(n) for n in e["names"]]}
                   for e in failed_tests.load(run.get("failed_tests"))]
        room -= len("```\n\n```")
        # Too little room to say anything useful.
        if not entries or room < 80:
            return ""
        return f"```\n{failed_tests.as_text(entries, room)}\n```"
    except Exception as exc:
        log.warning("failed tests not added to the message: %s", redact(exc))
        return ""


@functools.lru_cache(maxsize=1)
def tls_context() -> ssl.SSLContext:
    """The CAs a push trusts: certifi's bundle *and* the operating system's store.

    httpx on its own trusts only certifi, so a machine whose HTTPS is re-signed
    by a root the OS trusts — antivirus web shields, corporate proxies — fails
    every push with CERTIFICATE_VERIFY_FAILED while the browser works fine.
    """
    context = ssl.create_default_context(cafile=certifi.where())
    context.load_default_certs()
    return context


def post(payload: dict, settings: Any = None) -> bool:
    """POST the payload. Never raises; True only when Discord accepted it."""
    url = webhook_url(settings)
    if not url:
        return False
    try:
        reply = httpx.post(url, json=payload, timeout=TIMEOUT_SECONDS,
                           verify=tls_context())
    except Exception as exc:
        log.warning(
            "discord notification not delivered: %s", redact(exc, settings)
        )
        return False
    status = getattr(reply, "status_code", 0)
    if not 200 <= int(status) < 300:
        log.warning(
            "discord notification refused with HTTP %s: %s",
            status, redact(getattr(reply, "text", ""), settings)[:200],
        )
        return False
    return True


def ticket_event(ticket_id: int, kind: str, reason: str = "",
                 *, run_id: int | None = None, settings: Any = None) -> bool:
    """Push one ticket event. The single entry point; never raises.

    Called from the lifecycle, where a raised exception would refuse a status
    change or fail a build — so nothing in here is allowed to escape.

    True when Discord accepted the push. When the event is triaged, the
    diagnosis and the push both happen on a triage thread and this returns
    False at once: nothing was posted *yet*.
    """
    try:
        cfg = _settings(settings)
        if kind not in HEADLINES:
            return False
        ticket = tracker.get_backlog_item(ticket_id)
        if not ticket:
            return False
        # The de-duplication is ahead of the webhook check because triage hangs
        # off the same recognition: one fact about a ticket is one diagnosis and
        # one push, whether or not a webhook is configured.
        key = (int(ticket_id), kind, _one_line(reason), run_id or _run_id(ticket_id))
        if key in _POSTED:
            return False
        _POSTED[key] = True
        while len(_POSTED) > _POSTED_MAX:
            _POSTED.popitem(last=False)
        # The same recognition the push and the triage hang off also answers
        # "should the queue keep pulling work by itself?". It must run whether
        # or not a webhook is configured, and before the triage branch returns.
        _autopilot(ticket_id, kind, reason, cfg)
        if _triage_wanted(kind, cfg):
            # The diagnosis is a model call that can take a minute, so it and
            # the push that carries it happen off this thread: the transition
            # returns now, and the message arrives when the diagnosis does.
            from . import triage as triage_mod

            triage_mod.in_background(_triage_then_post, ticket_id, kind, reason, cfg,
                                     run_id)
            return False
        if not enabled(cfg):
            return False
        return post(compose(ticket, kind, reason, cfg, run_id=run_id), cfg)
    except Exception as exc:                                  # pragma: no cover
        log.warning("discord notification failed: %s", redact(exc, settings))
        return False


def _autopilot(ticket_id: int, kind: str, reason: str, settings: Any) -> bool:
    """Let autopilot read this fact. Never raises into a transition."""
    try:
        from . import autopilot as autopilot_mod

        return autopilot_mod.on_ticket_event(ticket_id, kind, reason,
                                             settings=settings)
    except Exception as exc:                                  # pragma: no cover
        log.warning("autopilot not notified of ticket %s: %s", ticket_id,
                    redact(exc, settings))
        return False


def autopilot_off(project_path: str, cause: str, *, ticket_id: int | None = None,
                  settings: Any = None) -> bool:
    """Post that a project's autopilot switched itself off, and why.

    The one push that is about a project rather than a ticket: autopilot is a
    per-project switch, and the thing a person needs to know is that the queue
    has stopped pulling. Best-effort and de-duplicated like every other push.
    """
    try:
        cfg = _settings(settings)
        key = ("autopilot_off", str(project_path), _one_line(cause))
        if key in _POSTED:
            return False
        _POSTED[key] = True
        while len(_POSTED) > _POSTED_MAX:
            _POSTED.popitem(last=False)
        if not enabled(cfg):
            return False
        return post(compose_autopilot_off(project_path, cause, cfg,
                                          ticket_id=ticket_id), cfg)
    except Exception as exc:                                  # pragma: no cover
        log.warning("autopilot notification failed: %s", redact(exc, settings))
        return False


def compose_autopilot_off(project_path: str, cause: str, settings: Any = None, *,
                          ticket_id: int | None = None) -> dict[str, Any]:
    """The payload for an autopilot that switched itself off."""
    cfg = _settings(settings)
    user_id = notify_user_id(cfg)
    project = tracker.get_project_by_path(str(project_path)) or {}
    name = str(project.get("name") or project_path)

    lines = []
    if user_id:
        lines.append(f"<@{user_id}>")
    lines.append(f"**Autopilot is off — {defang(name)}**")
    lines.append(f"`{defang(str(project_path))}`")
    if cause:
        lines.append(defang(_one_line(cause)))
    lines.append(
        "The queue pulls nothing until you switch it back on: "
        "`/autopilot project:<alias> state:on`."
    )
    base = dashboard_base(cfg)
    if ticket_id and project.get("id"):
        lines.append(f"<{base}/projects/{project['id']}/tasks?ticket={ticket_id}>")
    elif project.get("id"):
        lines.append(f"<{base}/projects/{project['id']}/tasks>")
    else:
        lines.append(f"<{base}/projects>")

    return {
        "content": "\n".join(lines),
        "allowed_mentions": {"parse": [], "users": [user_id] if user_id else []},
    }


def _post_once(key: tuple[Any, ...], payload_fn: Any, settings: Any) -> bool:
    """Post ``payload_fn()`` unless ``key`` was posted already. Never raises."""
    try:
        cfg = _settings(settings)
        if key in _POSTED:
            return False
        _POSTED[key] = True
        while len(_POSTED) > _POSTED_MAX:
            _POSTED.popitem(last=False)
        if not enabled(cfg):
            return False
        return post(payload_fn(), cfg)
    except Exception as exc:                                  # pragma: no cover
        log.warning("autopilot notification failed: %s", redact(exc, settings))
        return False


def _payload(lines: list[str], settings: Any) -> dict[str, Any]:
    user_id = notify_user_id(settings)
    if user_id:
        lines = [f"<@{user_id}>", *lines]
    return {
        "content": "\n".join(lines),
        "allowed_mentions": {"parse": [], "users": [user_id] if user_id else []},
    }


def autopilot_paused(until: Any, zone: str, message: str, *,
                     settings: Any = None) -> bool:
    """Post that a Claude usage limit paused autopilot, and until when.

    Once per pause, however many builds met the limit. The reset time is shown
    in the user's own zone — the one the limit message names, else theirs.
    """
    from . import usage_limit

    cfg = _settings(settings)

    def payload() -> dict[str, Any]:
        return _payload([
            "**Autopilot is paused — Claude usage limit**",
            defang(_one_line(message)),
            f"It continues by itself at {usage_limit.describe(until, zone, cfg)}. "
            "Nothing failed: the build that met the limit went back to ready, "
            "and its next build continues the work it left.",
            f"<{dashboard_base(cfg)}/projects>",
        ], cfg)

    return _post_once(("autopilot_paused", str(until)), payload, cfg)


def autopilot_limit_stopped(project_paths: list[str], until: Any, zone: str,
                            message: str, *, settings: Any = None) -> bool:
    """Post that the usage limit came back too often and autopilot stopped.

    One message for every project it switched off: the cause is the account's,
    not a project's.
    """
    from . import autopilot as autopilot_mod
    from . import usage_limit

    cfg = _settings(settings)
    names = []
    for path in project_paths:
        row = tracker.get_project_by_path(str(path)) or {}
        names.append(defang(str(row.get("name") or path)))

    def payload() -> dict[str, Any]:
        return _payload([
            "**Autopilot is off — Claude usage limit**",
            defang(_one_line(message)),
            f"The limit came back after {autopilot_mod.MAX_LIMIT_CONTINUES_PER_DAY} "
            "automatic continues today, so autopilot stopped and a person decides "
            f"what happens next. The limit resets at "
            f"{usage_limit.describe(until, zone, cfg)}.",
            "Switched off for: " + ", ".join(names),
            "Switch it back on when you want it to continue: "
            "`/autopilot project:<alias> state:on`.",
            f"<{dashboard_base(cfg)}/projects>",
        ], cfg)

    return _post_once(("autopilot_limit_stopped", str(until), tuple(project_paths)),
                      payload, cfg)


def _triage_wanted(kind: str, settings: Any) -> bool:
    try:
        from . import triage as triage_mod

        return triage_mod.wanted(kind, settings)
    except Exception as exc:                                  # pragma: no cover
        log.warning("triage unavailable: %s", redact(exc, settings))
        return False


def _triage_then_post(ticket_id: int, kind: str, reason: str,
                      settings: Any, run_id: int | None = None) -> bool:
    """On the triage thread: diagnose the ticket, then push with the diagnosis.

    A diagnosis that fails still lets the push go out without one.
    """
    diagnosis = _triage(ticket_id, kind, reason, settings)
    if not enabled(settings):
        return False
    ticket = tracker.get_backlog_item(ticket_id)
    if not ticket:
        return False
    return post(compose(ticket, kind, reason, settings, diagnosis=diagnosis,
                        run_id=run_id), settings)


def _triage(ticket_id: int, kind: str, reason: str,
            settings: Any) -> dict[str, str] | None:
    """The advisory failure diagnosis of a ticket that needs a person.

    Hung off this function rather than off the lifecycle directly because this
    is where "a ticket is waiting on you" is already recognised, once, for
    every surface. It is wrapped because triage is advisory: a diagnosis that
    could refuse a status change or swallow a notification would be a worse
    feature than no diagnosis at all.
    """
    try:
        from . import triage as triage_mod

        return triage_mod.on_ticket_event(ticket_id, kind, reason, settings=settings)
    except Exception as exc:
        log.warning("triage of ticket %s failed: %s", ticket_id,
                    redact(exc, settings))
        return None


# -- the lifecycle hooks -------------------------------------------------------
#
# These two are what eng_crew.tickets calls. Everything above is reusable; the
# classification of "which recorded fact is worth a phone buzzing" lives here.


def on_transition(ticket_id: int, from_status: str, to_status: str,
                  note: str = "", *, settings: Any = None) -> bool:
    """A status change just landed. Push it if it is one a person waits on."""
    from . import tickets

    if to_status == tickets.DONE:
        return ticket_event(ticket_id, DONE, note, settings=settings)
    if to_status == tickets.REJECTED:
        match = _RUN_NOTE.search(note or "")
        if match:
            run_id = int(match.group(1))
            return ticket_event(
                ticket_id, RUN_FAILED, _gate_reason(run_id) or note,
                run_id=run_id, settings=settings,
            )
        return ticket_event(ticket_id, REJECTED, note, settings=settings)
    return False


def on_note(ticket_id: int, actor: str, text: str,
            *, settings: Any = None) -> bool:
    """Something was recorded about a ticket without moving it.

    Two of those are a person's problem — a changes-requested verdict and a
    review that could not run — and so is a budget stop, which is recorded the
    same way. So is a build refused because its prerequisites' branches do not
    combine, and the outcome of resolving that, either way. The rest (an
    approval, an area change, a budget raise, a dependency edit) are not, and
    are left alone.

    A conflict and a resolution are matched on the note itself rather than on
    who wrote it: a resolution is credited to whoever asked for it, which may
    be a person's Discord name.
    """
    from . import basing as basing_mod
    from . import budget as budget_mod
    from . import resolve as resolve_mod
    from . import review as review_mod

    note = (text or "").strip()
    if note.startswith(basing_mod.CONFLICT_NOTE_PREFIX):
        return ticket_event(
            ticket_id, CONFLICT,
            note[len(basing_mod.CONFLICT_NOTE_PREFIX):].strip(), settings=settings,
        )
    if note.startswith(resolve_mod.NOTE_PREFIX):
        outcome = note[len(resolve_mod.NOTE_PREFIX):].strip()
        kind = RESOLVE_FAILED if outcome.startswith(resolve_mod.FAILED_OUTCOME) else RESOLVED
        return ticket_event(ticket_id, kind, outcome, settings=settings)
    if actor == review_mod.REVIEWER_ACTOR:
        changes = f"{review_mod.NOTE_PREFIX} {review_mod.CHANGES_REQUESTED}"
        if note.startswith(changes):
            return ticket_event(
                ticket_id, CHANGES_REQUESTED,
                note[len(changes):].lstrip(" —-:"), settings=settings,
            )
        if note.startswith(review_mod.UNAVAILABLE_PREFIX):
            return ticket_event(
                ticket_id, REVIEW_UNAVAILABLE,
                note[len(review_mod.UNAVAILABLE_PREFIX):].strip(), settings=settings,
            )
    if actor == budget_mod.ACTOR and note.startswith(budget_mod.STOP_NOTE_PREFIX):
        return ticket_event(
            ticket_id, BUDGET_STOPPED,
            note[len(f"{budget_mod.NOTE_PREFIX}"):].strip(), settings=settings,
        )
    return False


# -- details -------------------------------------------------------------------

def _one_line(text: Any) -> str:
    """A reason as one line: a notification, not a transcript."""
    flat = " ".join(str(text or "").split())
    return flat[:MAX_REASON_CHARS - 1] + "…" if len(flat) > MAX_REASON_CHARS else flat


def _spend_line(ticket: dict, settings: Any = None) -> str:
    from . import budget as budget_mod

    try:
        limit = budget_mod.budget_for(ticket, settings)
        spent = tracker.ticket_spend(ticket["id"])
    except Exception:
        return ""
    return f"${spent:.2f} of ${limit:.2f}"


def _run_id(ticket_id: int) -> int:
    run = tracker.get_ticket_run(ticket_id) or {}
    return int(run.get("id") or 0)


def _gate_reason(run_id: int) -> str:
    """The verification gate's own line about a run, out of its final summary."""
    run = tracker.get_run_detail(run_id) or {}
    for line in str(run.get("final_summary") or "").splitlines():
        line = line.strip()
        if any(line.startswith(marker) for marker in _GATE_MARKERS):
            return line
    return ""
