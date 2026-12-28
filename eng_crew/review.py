"""The independent review step — what happens after a ticket's run lands.

A ticket used to stop dead at ``in_review``. The run that built it was the last
thing that ever looked at it, and nothing said whether the acceptance criteria
were actually met, so ``in_qa``, ``done`` and ``shipped`` were decorations.

This module is the reviewer: one cheap model call, given the ticket's acceptance
criteria and the run's diff, that answers a single question — are the criteria
met? — and records an approve or changes-requested verdict with reasons in the
ticket's history.

Three properties make it a review rather than a rubber stamp:

  - **It is not the builder.** A different role (``ticket_reviewer``), a
    different, cheaper model, and a credited actor of its own. A CLI provider is
    an agentic session that can edit files, and a reviewer that can edit the
    code it is judging is not a reviewer — so a CLI-only setup reviews through
    the Claude CLI with every file and shell tool disabled, the one agentic
    provider that can be run with no tools at all.
  - **It cannot substitute for the gate.** Approval only walks a ticket onward
    when the run also passed the deterministic verification gate. An approved
    ticket whose run came back ``unverified`` stays in review.
  - **It cannot ship.** ``done -> shipped`` is a human move, enforced in
    :mod:`eng_crew.tickets`.
  - **It only vouches for what it saw.** The diff is measured against the
    branch the run was built on, and an approval of a truncated diff does not
    move the ticket on: it names the files the reviewer was not shown, and a
    person checks them.

A review that could not run is not a verdict. No API key for the configured
provider, a provider that errors, an empty reply — none of that is evidence
about the work, and recording it as ``changes_requested`` blames the build for
the reviewer's outage. The ticket stays in ``in_review`` with a history event
saying the review was unavailable and why, and waits on a review
(:func:`awaiting_review`) until one runs — when its budget is raised, or a
person asks (:func:`review_if_waiting`).

A changes-requested verdict stops there deliberately: it leaves the ticket in
``in_review`` with the reasons attached and starts no new build. Deciding to
build again is a person's call (move the ticket back to ``in_progress``), because
an auto-retry loop on an LLM verdict is how a ticket burns a budget overnight.
"""
from __future__ import annotations

import logging
import os
import re
import threading
from datetime import datetime, timezone
from typing import Any

from . import models, prompts, tracing, tracker

log = logging.getLogger(__name__)

#: The agent role whose provider/model the review uses. Configure with
#: ENG_CREW_TICKET_REVIEWER_PROVIDER / _MODEL, or per stack in stacks.py.
REVIEWER_ROLE = "ticket_reviewer"

#: Who the ticket's history credits. Neither is a person — see tickets.ROBOTS.
REVIEWER_ACTOR = "reviewer"
QA_ACTOR = "qa"

APPROVE = "approve"
CHANGES_REQUESTED = "changes_requested"
#: Not a verdict: what the ticket's history records when no review could run.
UNAVAILABLE = "unavailable"

#: The word the reviewer answers with when a criterion's judgement turns
#: entirely on a file the truncated diff did not show it. It is not a third
#: verdict — it is the reviewer reporting it was not given enough to review,
#: and it lands on the same "no review happened" path as an outage.
UNABLE_TO_JUDGE_TOKEN = "UNABLE_TO_JUDGE"

#: Run statuses that mean the work is on a branch. Only "completed" also means
#: the verification gate vouched for it; "unverified" is the work without the
#: evidence.
LANDED = ("completed", "unverified")
VERIFIED = "completed"

#: How the note starts when the reviewer approved a run the gate did not pass.
_APPROVED_UNPROVEN = "approved, but the run finished as "

#: Providers that drive an agentic session with file tools.
_EDITING_PROVIDERS = frozenset({"claude_cli", "gemini_cli"})

#: The Claude CLI can be launched with every tool denied, so it is the provider
#: a CLI-only setup reviews through — including when the configured CLI is a
#: different one, which has no equivalent switch.
_SANDBOX_PROVIDER = "claude_cli"
_SANDBOX_MODEL = models.HAIKU

#: Every tool that could read or change the tree, or spawn something that can.
#: The reviewer judges the diff it was handed and nothing else.
NO_TOOLS = (
    "Read", "Write", "Edit", "MultiEdit", "NotebookEdit", "Bash", "BashOutput",
    "KillShell", "Glob", "Grep", "Task", "Agent", "Skill", "SlashCommand",
    "ToolSearch", "WebFetch", "WebSearch", "TodoWrite",
)

#: What the sandboxed CLI call is given: no built-in tools, no MCP servers (the
#: diff is untrusted text, and the user's servers can dispatch, mail or trade),
#: and one turn — it answers.
#: ``effort`` is named because a wrong verdict here moves a ticket to done or
#: sends a correct build back, and the reviewer gets one turn to decide.
SANDBOX_KWARGS = {
    "disallowed_tools": ",".join(NO_TOOLS), "no_mcp": True, "max_turns": 1,
    "effort": models.CAREFUL_EFFORT,
}

#: The key each API provider needs. A provider with no key cannot be reached,
#: and that is an outage, not a rejection.
_API_KEYS = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
}

#: The review is one call on a bounded prompt; a huge diff is truncated rather
#: than sent whole. Override with ENG_CREW_TICKET_REVIEW_MAX_DIFF_CHARS. Sized so
#: an ordinary feature fits — an approval that did not see every file does not
#: move the ticket on (see :func:`review_ticket`), so a small limit only means
#: more tickets wait for a person.
MAX_DIFF_CHARS = 120000

#: Headings for the note that says what the truncated diff left out. The
#: reviewer is told the whole shape of the change even when it cannot be shown
#: the whole change — otherwise code past the cut reads as code never written.
FILES_CHANGED_HEADING = "## Files changed on this branch"
NOT_SHOWN_HEADING = "## Files not shown to you"

#: Heading for the files left out of the diff because a build wrote them.
GENERATED_HEADING = "## Generated files not reviewed"

#: Build output a person never edits by hand: the dashboard's committed bundle,
#: minified assets, source maps and package lockfiles. A UI ticket's diff is
#: mostly the bundle, and a reviewer handed it sees the minified code instead
#: of the change — then the cut leaves the real files unseen. Its source is
#: what is reviewed; the output is named, not shown.
_GENERATED_DIRS = ("dashboard/static/assets/",)
_GENERATED_SUFFIXES = (".min.js", ".min.css", ".map")
_LOCKFILES = frozenset({
    "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml",
    "bun.lock", "bun.lockb", "poetry.lock", "pipfile.lock", "uv.lock",
    "cargo.lock", "composer.lock", "gemfile.lock",
})


def is_generated(path: str) -> bool:
    """Whether a changed file is build output rather than written code."""
    norm = (path or "").replace("\\", "/").strip().lower()
    if not norm:
        return False
    name = norm.rsplit("/", 1)[-1]
    if name in _LOCKFILES or norm.endswith(_GENERATED_SUFFIXES):
        return True
    return any(norm.startswith(d) or f"/{d}" in norm for d in _GENERATED_DIRS)


#: ``diff --git a/<old> b/<new>``. The destination path is the one that matches
#: what ``git_skill.branch_files`` lists.
_DIFF_HEADER = re.compile(r"^diff --git a/(?P<old>.+?) b/(?P<new>.+)$", re.MULTILINE)

#: Reviews are logged against the run at this subtask index. Negative, so the
#: dashboard's "subtasks done" count (which counts idx >= 0) is unaffected.
REVIEW_EVENT_IDX = -1

_FIRST_WORD = {
    "APPROVE": APPROVE,
    "APPROVED": APPROVE,
    "LGTM": APPROVE,
    "CHANGES_REQUESTED": CHANGES_REQUESTED,
    "CHANGES": CHANGES_REQUESTED,
    "REQUEST_CHANGES": CHANGES_REQUESTED,
    "REJECT": CHANGES_REQUESTED,
    "REJECTED": CHANGES_REQUESTED,
    # Only the token the prompt asks for, and the one obvious rephrasing of
    # it. Nothing looser: "unable to approve" is a rejection, not an outage.
    UNABLE_TO_JUDGE_TOKEN: UNAVAILABLE,
    "CANNOT_JUDGE": UNAVAILABLE,
}


class ReviewUnavailable(RuntimeError):
    """The review could not be run — no reviewer that is safe to use."""


def _settings(settings: Any = None) -> Any:
    if settings is not None:
        return settings
    from .config import settings as _default
    return _default


def _missing_key(provider: str, settings: Any) -> str | None:
    """The name of the credential this provider needs and does not have."""
    var = _API_KEYS.get(provider)
    if not var:
        return None          # a CLI session or a local model: nothing to hold
    if os.environ.get(var):
        return None
    return None if getattr(settings, var.lower(), "") else var


def reviewer_config(settings: Any = None) -> dict:
    """The provider/model the review will use, and whether to sandbox the call.

    A CLI provider is rerouted to the Claude CLI with no tools rather than
    refused: a user whose only provider is the CLI should still get a review,
    and a CLI that cannot read or write anything cannot edit what it judges.
    Raises :class:`ReviewUnavailable` when the provider has no credentials.
    """
    cfg = _settings(settings)
    agent = cfg.get_agent_config(REVIEWER_ROLE)
    if agent["provider"] in _EDITING_PROVIDERS:
        model = agent["model"] if agent["provider"] == _SANDBOX_PROVIDER else _SANDBOX_MODEL
        return {"provider": _SANDBOX_PROVIDER, "model": model, "sandbox": True}
    missing = _missing_key(agent["provider"], cfg)
    if missing:
        raise ReviewUnavailable(
            f"{REVIEWER_ROLE} is configured with {agent['provider']!r} but "
            f"{missing} is not set"
        )
    return {**agent, "sandbox": False}


def max_diff_chars(settings: Any = None) -> int:
    """How much diff one review is shown before it is truncated."""
    return int(getattr(_settings(settings), "ticket_review_max_diff_chars", MAX_DIFF_CHARS)
               or MAX_DIFF_CHARS)


def review_base(state: dict | None) -> str:
    """What the run's work is measured against: the branch it was built on.

    A run stacked on an unmerged prerequisite's branch (eng_crew/basing.py)
    carries that prerequisite's work too; measured against HEAD, the reviewer
    would judge the prerequisite's code as this ticket's. HEAD when the run
    forked from HEAD, or when its base has since gone — a base merged into HEAD
    and deleted gives the same answer through the merge base.
    """
    from . import git_skill

    state = state or {}
    base = state.get("base_branch")
    if base is None:
        run_id = state.get("run_id") or state.get("id")
        base = (tracker.get_run_detail(run_id) or {}).get("base_branch") if run_id else ""
    base = (base or "").strip()
    project = state.get("main_project_path") or state.get("project_path")
    if not base or base == "HEAD" or not project:
        return "HEAD"
    try:
        return base if git_skill.branch_exists(project, base) else "HEAD"
    except Exception:
        return "HEAD"


def run_diff(state: dict | None, *, max_chars: int = MAX_DIFF_CHARS) -> str:
    """The diff a run produced, read from the branch it committed to.

    Best effort: no git, no branch, or a worktree already swept away all mean
    the reviewer judges on what it has. It says so rather than guessing.
    """
    from . import git_skill

    branch = (state or {}).get("git_branch")
    project = (state or {}).get("main_project_path") or (state or {}).get("project_path")
    if not branch or not project:
        return ""
    try:
        # Read whole, then strip the generated files, then cut: cut first, and
        # a bundle ahead of the real files in git's order would push them out.
        text = git_skill.branch_diff(project, branch, base=review_base(state))
    except Exception as exc:
        log.warning("could not read the diff for branch %s: %s", branch, exc)
        return ""
    text, _ = strip_generated(text)
    if max_chars and len(text) > max_chars:
        return text[:max_chars] + git_skill.TRUNCATION_NOTE
    return text


def strip_generated(diff: str) -> tuple[str, list[str]]:
    """The diff without its generated files' sections, and those files' paths.

    A diff that was already cut keeps saying so: when the section the cut fell
    in is a generated one, removing it must not make the rest look complete.
    """
    from . import git_skill

    text = diff or ""
    headers = list(_DIFF_HEADER.finditer(text))
    if not headers:
        return text, []
    note = git_skill.TRUNCATION_NOTE
    truncated = text.endswith(note)
    kept = [text[:headers[0].start()]]
    removed: list[str] = []
    for i, match in enumerate(headers):
        end = headers[i + 1].start() if i + 1 < len(headers) else len(text)
        path = match.group("new")
        if is_generated(path):
            removed.append(path)
        else:
            kept.append(text[match.start():end])
    if not removed:
        return text, []
    out = "".join(kept)
    if truncated and not out.endswith(note):
        out = out.rstrip("\n") + note
    return out, removed


def changed_files(state: dict | None) -> list[str]:
    """Every file the run's branch changed — the untruncated companion to the
    diff. Best effort, for the same reasons :func:`run_diff` is."""
    from . import git_skill

    branch = (state or {}).get("git_branch")
    project = (state or {}).get("main_project_path") or (state or {}).get("project_path")
    if not branch or not project:
        return []
    try:
        return git_skill.branch_files(project, branch, base=review_base(state))
    except Exception as exc:
        log.warning("could not list the files changed on branch %s: %s", branch, exc)
        return []


def _shown_files(diff: str) -> set[str]:
    """The files whose changes the diff text carries in full.

    Truncation cuts mid-file, so the last file a truncated diff mentions has
    been shown only partly — it counts as not shown. A file the cut removed
    entirely never gets a header at all.
    """
    from . import git_skill

    headers = list(_DIFF_HEADER.finditer(diff or ""))
    if git_skill.TRUNCATION_NOTE.strip() in (diff or "") and headers:
        headers = headers[:-1]
    shown = set()
    for match in headers:
        shown.add(match.group("new"))
        shown.add(match.group("old"))
    return shown


def files_not_shown(diff: str, files: list[str] | None) -> list[str]:
    """Which of the branch's changed files the diff text does not fully carry.

    Empty when nothing was truncated: a complete diff shows everything, and a
    notice saying otherwise would be a lie the reviewer has to reason around.
    """
    from . import git_skill

    if not files or git_skill.TRUNCATION_NOTE.strip() not in (diff or ""):
        return []
    shown = _shown_files(diff)
    return [path for path in files if path not in shown]


def _file_context(diff: str, files: list[str] | None,
                  generated: list[str] | None = None) -> str:
    """The 'here is what you were not shown' sections of the review prompt:
    the generated files left out on purpose, then the real files a cut left
    out."""
    generated = sorted({*(generated or []), *(f for f in files or [] if is_generated(f))})
    real = [f for f in files or [] if not is_generated(f)]
    parts = []
    if generated:
        listed = "\n".join(f"- {path}" for path in generated)
        parts.append(
            f"\n{GENERATED_HEADING}\n"
            "These files are generated build output (bundles, minified assets, "
            "source maps, lockfiles). They are left out of the diff on purpose "
            "and are not reviewed — judge the source that produces them. Do not "
            "request changes because their contents are not shown:\n\n"
            f"{listed}\n"
        )
    missing = files_not_shown(diff, real)
    if missing:
        listed = "\n".join(f"- {path}" for path in real)
        unshown = "\n".join(f"- {path}" for path in missing)
        parts.append(
            f"\n{FILES_CHANGED_HEADING}\n"
            "The diff above was truncated to fit. These are all the files the "
            "branch changed:\n\n"
            f"{listed}\n"
            f"\n{NOT_SHOWN_HEADING}\n"
            "The diff text above does not contain the changes to these files, or "
            "cuts off partway through them:\n\n"
            f"{unshown}\n"
        )
    return "".join(parts)


def parse_verdict(text: str) -> tuple[str, str]:
    """(verdict, reasons) from the reviewer's reply.

    Anything unrecognised is changes-requested: a reply nobody can read is not
    an approval, and the expensive direction of this mistake is approving.

    :data:`UNABLE_TO_JUDGE_TOKEN` is the one reply that is neither: it comes
    back as :data:`UNAVAILABLE`, which the caller turns into a review that
    could not run rather than a judgement on the build.
    """
    body = (text or "").strip()
    if not body:
        return CHANGES_REQUESTED, "the reviewer returned nothing"
    head, _, rest = body.partition("\n")
    # The verdict is the first word or two of the first line, however the line
    # goes on: "APPROVE", "**Changes requested**", "APPROVE — every criterion…".
    words = re.findall(r"[A-Za-z]+", head)
    verdict = None
    for count in (3, 2, 1):
        if len(words) >= count:
            verdict = _FIRST_WORD.get("_".join(words[:count]).upper())
            if verdict is not None:
                break
    trailing = re.split(r"\s[—–:-]\s|:\s", head.strip(), maxsplit=1)
    inline = trailing[1].strip() if len(trailing) > 1 else ""
    reasons = "\n".join(p for p in (inline, rest.strip()) if p) or head.strip()
    if verdict is None:
        return CHANGES_REQUESTED, f"the reviewer's verdict was unreadable: {body[:400]}"
    return verdict, reasons or "(no reasons given)"


def latest_verdict(ticket_id: int) -> dict | None:
    """The most recent recorded review of a ticket, or None."""
    from . import tickets

    for event in reversed(tickets.events(ticket_id)):
        note = event.get("note") or ""
        if event.get("actor") != REVIEWER_ACTOR:
            continue
        if note.startswith(PARTIAL_PREFIX):
            return {
                "verdict": APPROVE,
                "partial": True,
                "reasons": note[len(PARTIAL_PREFIX):].strip(),
                "at": event.get("created_at"),
                "actor": event.get("actor"),
            }
        if note.startswith(_UNAVAILABLE_PREFIX):
            verdict = UNAVAILABLE
        elif note.startswith(_NOTE_PREFIX):
            verdict = CHANGES_REQUESTED if CHANGES_REQUESTED in note else APPROVE
        else:
            continue
        return {
            "verdict": verdict,
            "reasons": note.split(_UNAVAILABLE_PREFIX)[-1].split("—", 1)[-1].strip(),
            "at": event.get("created_at"),
            "actor": event.get("actor"),
        }
    return None


#: How every verdict note starts, and how a review that could not run is noted.
#: Public because eng_crew.notify recognises these notes by them.
NOTE_PREFIX = "review:"
UNAVAILABLE_PREFIX = "review unavailable:"
_NOTE_PREFIX = NOTE_PREFIX
_UNAVAILABLE_PREFIX = UNAVAILABLE_PREFIX
#: The note on an approval that did not see every changed file.
PARTIAL_PREFIX = "review partial:"


def awaiting_review(ticket_id: int) -> int | None:
    """The run a ticket is still waiting to have reviewed, or None.

    A ticket is waiting when it sits in ``in_review``, its latest run landed,
    and nothing has given a verdict on it since it got there — the review was
    stopped for budget, could not reach a reviewer, or never ran. A verdict of
    either kind ends the wait: changes requested is a person's call to act on,
    not a reason to ask again.
    """
    from . import tickets

    ticket = tracker.get_backlog_item(ticket_id)
    if not ticket or ticket.get("status") != tickets.IN_REVIEW:
        return None
    for event in _since_review_began(ticket_id)[1]:
        if event.get("actor") == REVIEWER_ACTOR and (event.get("note") or "").startswith(_NOTE_PREFIX):
            return None
    run = tracker.get_ticket_run(ticket_id)
    if not run or run.get("status") not in LANDED:
        return None
    return run.get("id")


def _since_review_began(ticket_id: int) -> tuple[dict | None, list[dict]]:
    """The event that last brought a ticket into ``in_review``, and what followed."""
    from . import tickets

    history = tickets.events(ticket_id)
    arrived = max(
        (i for i, e in enumerate(history)
         if e.get("to_status") == tickets.IN_REVIEW
         and e.get("from_status") != tickets.IN_REVIEW),
        default=-1,
    )
    return (history[arrived] if arrived >= 0 else None), history[arrived + 1:]


#: How long after a run lands its review may take before a surface stops
#: calling it "running". The review is one cheap call; a build process that
#: died before making it would otherwise leave the ticket looking busy forever.
REVIEW_START_GRACE_S = 300

#: Why a review is missing when nothing recorded a stop and the grace is up.
NEVER_RAN = "no review has run since the build landed"

#: Why, for a ticket a person put in review: nothing starts one by itself.
MOVED_BY_HAND = "a person set this ticket to In review by hand, so no review started"


def why_unreviewed(ticket_id: int, now: datetime | None = None) -> str | None:
    """Why the review a ticket is waiting on has not happened, or None.

    None while nothing has stopped it — the review a landed run starts is still
    on its way — so a surface can say "running" instead of "stopped", and not
    offer to start a second one. Otherwise the note that stopped it (the
    reviewer could not run, or the budget refused it), or :data:`NEVER_RAN`
    once :data:`REVIEW_START_GRACE_S` has passed with no word at all.
    """
    from . import budget

    if awaiting_review(ticket_id) is None:
        return None
    arrival, since = _since_review_began(ticket_id)
    reason = None
    for event in since:
        note = event.get("note") or ""
        if (event.get("actor") == REVIEWER_ACTOR and note.startswith(_UNAVAILABLE_PREFIX)) or (
                event.get("actor") == budget.ACTOR and note.startswith(budget.NOTE_PREFIX)):
            reason = note
    if reason:
        return reason
    if (arrival or {}).get("manual"):
        return MOVED_BY_HAND
    try:
        landed = datetime.fromisoformat((arrival or {}).get("created_at", "").replace("Z", "+00:00"))
    except ValueError:
        return NEVER_RAN
    now = now or datetime.now(timezone.utc)
    return NEVER_RAN if (now - landed).total_seconds() > REVIEW_START_GRACE_S else None


_PARTIAL_COUNTS = re.compile(r"having seen (\d+) of (\d+)")


def _short(text: str, limit: int = 140) -> str:
    line = " ".join((text or "").split())
    return line if len(line) <= limit else line[:limit - 1].rstrip() + "…"


def waiting_on_person(ticket_id: int) -> str | None:
    """Why a ticket in review is waiting on a person, in a few words, or None.

    A review gave its answer and that answer stops short of done: an approval
    that did not see every file ("reviewer saw 10 of 16 files"), one for a run
    the gate did not pass, a review that could not run, or changes requested. None when the ticket is not in
    review, or the review it waits on is still to come.
    """
    from . import tickets

    ticket = tracker.get_backlog_item(ticket_id)
    if not ticket or ticket.get("status") != tickets.IN_REVIEW:
        return None
    for event in reversed(_since_review_began(ticket_id)[1]):
        if event.get("actor") != REVIEWER_ACTOR:
            continue
        note = event.get("note") or ""
        if note.startswith(_APPROVED_UNPROVEN):
            return "reviewer approved the code, but its build did not pass the checks"
        if note.startswith(PARTIAL_PREFIX):
            counts = _PARTIAL_COUNTS.search(note)
            if counts:
                return f"reviewer saw {counts.group(1)} of {counts.group(2)} files"
            return "reviewer did not see every file"
        if note.startswith(_UNAVAILABLE_PREFIX):
            return _short("review unavailable — " + note[len(_UNAVAILABLE_PREFIX):].strip())
        if note.startswith(_NOTE_PREFIX):
            if CHANGES_REQUESTED in note.split("—", 1)[0]:
                reasons = note.split("—", 1)[-1].strip()
                return _short("changes requested — " + reasons)
            return None
    return None


def approval_blocked(ticket_id: int) -> str | None:
    """Why :func:`approve_to_done` would refuse this ticket's run, in plain
    words, or None when a person may approve it."""
    status = (tracker.get_ticket_run(ticket_id) or {}).get("status")
    if status == VERIFIED:
        return None
    if status == "unverified":
        return ("You cannot approve this build, because no tests ran for it. "
                "Build it again to run them.")
    return ("You cannot approve this build, because it did not pass its checks. "
            "Build it again.")


def approve_to_done(ticket_id: int, actor: str, note: str = "") -> dict[str, Any]:
    """A person's approval: in_review -> in_qa -> done in one action.

    For a ticket the reviewer could not carry all the way — it saw part of the
    diff, could not run, or asked for changes the person overrules. Refused
    (:class:`~eng_crew.tickets.TransitionRefused`) for a ticket not in review,
    for an eng-crew robot, and for a run that did not pass the verification
    gate: QA is that gate, and a person's word does not stand in for it.
    """
    from . import tickets

    ticket = tracker.get_backlog_item(ticket_id)
    if not ticket:
        raise tickets.TransitionRefused(f"no ticket {ticket_id}")
    if ticket.get("status") != tickets.IN_REVIEW:
        raise tickets.TransitionRefused(
            f"ticket {ticket_id} is {ticket.get('status')}, not in review — "
            f"only a ticket in review can be approved to done"
        )
    who = (actor or "").strip() or "user"
    if who.lower() in tickets.ROBOTS:
        raise tickets.TransitionRefused(
            f"only a person can approve ticket {ticket_id} by hand — "
            f"{who!r} is eng-crew itself"
        )
    run = tracker.get_ticket_run(ticket_id) or {}
    run_status = run.get("status") or "unknown"
    if run_status != VERIFIED:
        raise tickets.TransitionRefused(
            f"ticket {ticket_id}'s run finished as {run_status} — it did not pass "
            f"the verification gate, so it cannot be approved to done. Build it again."
        )
    why = (note or "").strip() or "approved by hand from the dashboard"
    tickets.move(ticket_id, tickets.IN_QA, who, f"approved by {who} — {why}")
    tickets.move(ticket_id, tickets.DONE, who,
                 f"verification gate passed on the run's branch; approved by {who} — {why}")
    return tracker.get_backlog_item(ticket_id) or ticket


def review_if_waiting(ticket_id: int, settings: Any = None) -> dict | None:
    """Run the review a ticket is waiting on, if it is waiting on one.

    What raising a budget calls, so a review the budget stopped happens once
    there is money for it instead of the ticket sitting in review for good; and
    what a person asking for a review calls. None when there is nothing to
    review, or the budget still does not allow it — that stop is already in
    the ticket's history. Raises :class:`ReviewUnavailable` like
    :func:`review_ticket`.
    """
    from . import budget

    run_id = awaiting_review(ticket_id)
    if not run_id:
        return None
    state = budget.status(ticket_id, settings)
    if state and state["exhausted"]:
        return None
    return review_ticket(ticket_id, run_id, settings=settings)


def _unavailable(ticket_id: int, reason: str) -> ReviewUnavailable:
    """Record that no review happened, and why; hand back what to raise.

    The ticket stays where it is. Nothing about the build was judged, so there
    is no verdict to record — only the fact that nobody looked.
    """
    from . import tickets

    try:
        tickets.note(ticket_id, REVIEWER_ACTOR, f"{_UNAVAILABLE_PREFIX} {reason}".strip())
    except Exception:
        log.exception("could not record the unavailable review of ticket %s", ticket_id)
    return ReviewUnavailable(reason)


def _note(verdict: str, reasons: str) -> str:
    return f"{_NOTE_PREFIX} {verdict} — {reasons}".strip()


#: Why a review stopped when the run's branch yielded nothing to read: no
#: branch recorded, a worktree already swept away, or a diff that came back
#: empty. Nothing was judged, so no verdict is recorded.
EMPTY_DIFF = (
    "the run's diff is empty — there is nothing to review, so no reviewer was "
    "asked. Check that the run's branch still exists and carries its commits."
)


#: Tickets with a review running in this process. A second request for the
#: same ticket — a double click on Run review, a budget raise landing while a
#: review runs — would see the ticket still waiting and pay for a second
#: verdict on it.
_reviewing: set[int] = set()
_reviewing_lock = threading.Lock()


def reviewing(ticket_id: int) -> bool:
    """Whether a review of this ticket is running in this process right now."""
    with _reviewing_lock:
        return ticket_id in _reviewing


def review_ticket(
    ticket_id: int,
    run_id: int | None = None,
    *,
    diff: str = "",
    files: list[str] | None = None,
    settings: Any = None,
) -> dict | None:
    """Review a ticket's landed run and move the ticket accordingly.

    Returns the verdict as ``{verdict, reasons, status}``, or None when there is
    nothing to review (no ticket, a ticket that is not awaiting review, or one
    whose review is already running). Raises :class:`ReviewUnavailable` if no
    reviewer can safely be used.
    """
    with _reviewing_lock:
        if ticket_id in _reviewing:
            log.info("review_ticket: ticket %s is already being reviewed", ticket_id)
            return None
        _reviewing.add(ticket_id)
    try:
        return _review_ticket(ticket_id, run_id, diff=diff, files=files, settings=settings)
    finally:
        with _reviewing_lock:
            _reviewing.discard(ticket_id)


def _review_ticket(
    ticket_id: int,
    run_id: int | None,
    *,
    diff: str,
    files: list[str] | None,
    settings: Any,
) -> dict | None:
    from . import tickets

    cfg = _settings(settings)
    ticket = tracker.get_backlog_item(ticket_id)
    if not ticket:
        log.warning("review_ticket: no ticket %s", ticket_id)
        return None
    if ticket.get("status") != tickets.IN_REVIEW:
        log.info(
            "review_ticket: ticket %s is %s, not awaiting review",
            ticket_id, ticket.get("status"),
        )
        return None
    if not getattr(cfg, "ticket_review_enabled", True):
        raise ReviewUnavailable("ticket review is disabled (ENG_CREW_TICKET_REVIEW_ENABLED)")

    # The review is cheap, but it is still a paid step, and a ticket that has
    # already spent its authority does not get to spend more on its own say-so.
    # The build it would have judged is safe on its branch either way.
    from . import budget

    try:
        budget.check(ticket_id, "the review", settings=cfg)
    except budget.BudgetExhausted as exc:
        raise ReviewUnavailable(str(exc)) from exc

    run = tracker.get_run_detail(run_id) if run_id else tracker.get_ticket_run(ticket_id)
    run_status = (run or {}).get("status") or "unknown"
    run_id = run_id or (run or {}).get("id") or 0
    # A caller that has the diff to hand passes it; any other (a review resumed
    # after a budget raise, a person asking from the dashboard) gets it read
    # from the run's branch here, rather than a reviewer handed nothing.
    if not diff:
        diff = run_diff(run, max_chars=max_diff_chars(cfg))
    if files is None:
        files = changed_files(run)
    # Generated build output is named to the reviewer, never shown, and never
    # counts as a file it missed: leaving it out is not truncation.
    diff, _ = strip_generated(diff)
    real_files = [f for f in files or [] if not is_generated(f)]

    # No diff is nothing to judge. A reviewer handed an empty diff answers on
    # the criteria and the prose alone, and that answer reads as a verdict on
    # the build — so the review stops here instead, and the ticket waits for
    # one that can see the code.
    if not (diff or "").strip():
        raise _unavailable(ticket_id, EMPTY_DIFF)

    # Resolving a reviewer and reaching it are the two ways a review simply does
    # not happen. Either way the ticket's history says so, and nothing is judged.
    try:
        reviewer = reviewer_config(cfg)
        verdict, reasons = _ask(
            ticket, run, diff, run_id=run_id, settings=cfg, reviewer=reviewer,
            files=files,
        )
    except ReviewUnavailable as exc:
        raise _unavailable(ticket_id, str(exc)) from exc
    if run_id:
        tracker.recalculate_run_cost(run_id)

    # Another process (the CLI beside the dashboard) may have reviewed the
    # ticket while this call waited on the model. Its verdict stands; a second
    # one recorded on a ticket that has already moved on would only muddy the
    # history. The call is paid for either way, and its cost is on the run.
    current = tracker.get_backlog_item(ticket_id) or {}
    if current.get("status") != tickets.IN_REVIEW:
        log.info(
            "review_ticket: ticket %s moved to %s during the review; verdict not recorded",
            ticket_id, current.get("status"),
        )
        return None

    tickets.note(ticket_id, REVIEWER_ACTOR, _note(verdict, reasons))

    status = tickets.IN_REVIEW
    unseen = files_not_shown(diff, real_files)
    if verdict == APPROVE and unseen:
        # An approval only vouches for what the reviewer was shown. Code past
        # the cut is not approved code, so a person looks at the rest.
        seen = len(real_files) - len(unseen)
        tickets.note(
            ticket_id, REVIEWER_ACTOR,
            f"{PARTIAL_PREFIX} approved having seen {seen} of {len(real_files)} "
            f"changed files — the diff was truncated, so the ticket stays in review "
            f"for a person to check the rest. Not shown: " + ", ".join(unseen),
        )
    elif verdict == APPROVE and run_status == VERIFIED:
        status = _advance(ticket_id, reasons)
    elif verdict == APPROVE:
        tickets.note(
            ticket_id, REVIEWER_ACTOR,
            f"{_APPROVED_UNPROVEN}{run_status} — it did not pass the "
            f"verification gate, so the ticket stays in review",
        )

    return {"verdict": verdict, "reasons": reasons, "status": status}


def _ask(ticket: dict, run: dict | None, diff: str, *, run_id: int,
         settings: Any, reviewer: dict,
         files: list[str] | None = None) -> tuple[str, str]:
    """The one model call. A reviewer that cannot be reached returns no verdict."""
    verdict, reasons, _cost = judge(
        ticket, diff, verification=_verification_note(run), files=files,
        settings=settings, reviewer=reviewer, run_id=run_id,
    )
    return verdict, reasons


def judge(ticket: dict[str, Any], diff: str, *, verification: str, files: list[str] | None = None,
          settings: Any = None, reviewer: dict[str, Any] | None = None,
          run_id: int = 0) -> tuple[str, str, float]:
    """(verdict, reasons, cost in USD) for a diff against a ticket's criteria.

    The reviewer's judgement and nothing else: it records nothing on the ticket
    and moves nothing, so a caller that is only measuring — calibration
    replaying a shipped ticket (eng_crew/calibrate.py) — can ask it too.
    Raises :class:`ReviewUnavailable` when no verdict came back.
    """
    from . import tickets
    from .agents.base import BaseAgent

    if reviewer is None:
        reviewer = reviewer_config(settings)
    diff, generated = strip_generated(diff)
    prompt = prompts.render(
        "review-ticket",
        title=tickets.display_name(ticket),
        description=str(ticket.get("description") or "").strip(),
        criteria=tickets.criteria_of(ticket)
        or "(none recorded — say so and request changes)",
        verification=verification,
        diff=(diff or "").strip() or "(the diff could not be read)",
        file_context=_file_context(diff, files, generated),
    )
    # The review is a CLI call like any other, so its tool calls are traced
    # against the run it judges — a sandboxed reviewer that somehow reached a
    # tool is exactly the thing worth being able to see afterwards. A judgement
    # with no run (a calibration replay) has nothing to trace against.
    extra = dict(SANDBOX_KWARGS) if reviewer.get("sandbox") else {}
    if run_id:
        extra["on_event"] = tracing.run_event_handler(run_id, subtask_idx=REVIEW_EVENT_IDX)
    try:
        result = BaseAgent(settings).call(
            prompt, role=REVIEWER_ROLE, run_id=run_id, subtask_idx=REVIEW_EVENT_IDX,
            override={"provider": reviewer["provider"], "model": reviewer["model"]},
            extra=extra,
        )
    except Exception as exc:
        log.warning("the reviewer could not be reached: %s", exc)
        raise ReviewUnavailable(f"the reviewer could not be reached: {exc}") from exc
    if not (result.text or "").strip():
        raise ReviewUnavailable("the reviewer returned nothing")
    verdict, reasons = parse_verdict(result.text)
    if verdict == UNAVAILABLE:
        # The reviewer read the criteria and said it was not shown the code one
        # of them turns on. That is the same fact as an outage — nobody judged
        # the work — so it takes the same path and leaves no verdict behind.
        raise ReviewUnavailable(
            f"the reviewer could not judge the criteria from the diff it was "
            f"shown: {reasons}"
        )
    return verdict, reasons, float(result.cost_usd or 0.0)


def _verification_note(run: dict | None) -> str:
    status = (run or {}).get("status") or "unknown"
    if status == VERIFIED:
        note = "The run passed the project's tests and build."
    elif status == "unverified":
        note = "The run produced no verifiable evidence — treat its tests as unproven."
    else:
        note = f"The run finished as {status}."
    return note + _test_changes_note((run or {}).get("id"))


def _test_changes_note(run_id: int | None) -> str:
    """Tests the gate let a later pass change, for the reviewer to check.

    The gate does not lock the pass that finishes a truncated build, nor any
    repair in warn mode. The tests those passes changed were changed after the
    gate had seen them fail, so the reviewer is the one left to judge them.
    """
    if not run_id:
        return ""
    from .agents.verifier import CONTINUATION_TESTS_EVENT, TEST_LOCK_EVENT

    reasons = {
        CONTINUATION_TESTS_EVENT: "The builder hit its turn limit and a second "
        "pass finished the work. That pass changed these test files",
        TEST_LOCK_EVENT: "A repair pass changed these test files, which the "
        "failures it was fixing never named",
    }
    parts = []
    for event in tracker.get_run_events(run_id):
        reason = reasons.get(event.get("agent_name"))
        files = [f for f in (event.get("result_text") or "").splitlines() if f.strip()]
        if reason and files:
            parts.append(f"{reason}:\n" + "\n".join(f"- {f}" for f in files))
    if not parts:
        return ""
    return (
        "\n\n" + "\n\n".join(parts) + "\n\nThey were changed after the gate had "
        "already run, so nothing checked them but you. For each, check that it "
        "still tests what its criterion asks: no assertion loosened or removed, "
        "nothing skipped, no expected value changed to match the code rather "
        "than the criterion. A criterion whose only test was weakened is not met."
    )


def _advance(ticket_id: int, reasons: str) -> str:
    """in_review -> in_qa -> done, each move credited to who made it.

    QA here is the verification gate that already ran: the tests and build
    passed on this branch, which is the check a QA pass consists of. Crediting
    it separately keeps the history honest about which step said what.
    """
    from . import tickets

    for to_status, actor, note in (
        (tickets.IN_QA, REVIEWER_ACTOR, f"{_NOTE_PREFIX} approved — {reasons}"),
        (tickets.DONE, QA_ACTOR, "verification gate passed on the run's branch"),
    ):
        try:
            tickets.move(ticket_id, to_status, actor, note)
        except tickets.TransitionRefused as exc:
            log.warning("ticket %s stopped before %s: %s", ticket_id, to_status, exc)
            break
    return (tracker.get_backlog_item(ticket_id) or {}).get("status") or tickets.IN_REVIEW
