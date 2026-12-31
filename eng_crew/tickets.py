"""The ticket lifecycle — eng-crew's unit of work.

A ticket is a row in ``backlog_items`` that is not a subtask. It carries a title,
a description, acceptance criteria, and a status that moves along a fixed
lifecycle:

    backlog -> ready -> in_progress -> in_review -> in_qa -> done -> shipped
                                                        \\-> rejected -/

Three rules make the lifecycle worth having rather than decorative:

  - **Acceptance criteria gate.** A ticket cannot reach ``ready`` without
    acceptance criteria. "Ready" means an agent could pick it up and know when
    it is finished; a ticket with no definition of done is not that.
  - **WIP limit.** There is no sprint. Work is a continuous queue, and the only
    thing bounding how much is in flight at once is the limit checked here
    (``ENG_CREW_WIP_LIMIT``). Nothing enters ``in_progress`` past the limit.
  - **Retro on ship.** Reaching ``shipped`` writes the ticket's history into the
    lessons store (:mod:`eng_crew.retro`), where the next ticket's builder will
    read it. A lifecycle whose end produces nothing is a queue, not a process.

Every accepted move is written to ``ticket_events`` with the actor who made it,
so a ticket's history is auditable — who moved it, when, and why. The rules live
here; the SQL lives in :mod:`eng_crew.tracker`.
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable

# tracker imports the status constants below during its schema migration, so the
# dependency has to run one way at import time: the SQL is fetched per call.

BACKLOG = "backlog"
READY = "ready"
IN_PROGRESS = "in_progress"
IN_REVIEW = "in_review"
IN_QA = "in_qa"
DONE = "done"
REJECTED = "rejected"
SHIPPED = "shipped"

STATUSES: tuple[str, ...] = (
    BACKLOG, READY, IN_PROGRESS, IN_REVIEW, IN_QA, DONE, REJECTED, SHIPPED,
)

#: Statuses that consume a WIP slot — a ticket someone (or some run) is holding.
IN_FLIGHT: tuple[str, ...] = (IN_PROGRESS, IN_REVIEW, IN_QA)

TRANSITIONS: dict[str, frozenset[str]] = {
    BACKLOG:     frozenset({READY}),
    READY:       frozenset({IN_PROGRESS, BACKLOG}),
    # Back to ready only for a build a Claude usage limit paused
    # (eng_crew/usage_limit.py): nothing was wrong with the ticket.
    IN_PROGRESS: frozenset({IN_REVIEW, REJECTED, BACKLOG, READY}),
    IN_REVIEW:   frozenset({IN_QA, IN_PROGRESS, REJECTED}),
    IN_QA:       frozenset({DONE, REJECTED}),
    DONE:        frozenset({SHIPPED}),
    REJECTED:    frozenset({BACKLOG, READY}),
    SHIPPED:     frozenset(),
}

#: How pre-lifecycle rows map onto the lifecycle, used by the schema migration
#: and by anything still handing eng-crew a legacy status string.
LEGACY_STATUS = {
    "pending": BACKLOG,
    "running": IN_PROGRESS,
    "failed": REJECTED,
    "completed": DONE,
    "done": DONE,
    # Shelved work: nobody is building it, but it can be picked back up.
    "archived": REJECTED,
}


#: The statuses a person may set by hand (:func:`change_status`). ``in_progress``
#: is a build's claim and ``in_qa`` a step of the review.
MANUAL_STATUSES: tuple[str, ...] = (BACKLOG, READY, IN_REVIEW, DONE, REJECTED, SHIPPED)

#: How each status reads to a person.
STATUS_LABELS: dict[str, str] = {
    BACKLOG: "Backlog", READY: "Ready", IN_PROGRESS: "In progress",
    IN_REVIEW: "In review", IN_QA: "In QA", DONE: "Done",
    REJECTED: "Rejected", SHIPPED: "Shipped",
}

#: Actors that are eng-crew itself rather than a person. They may move a ticket
#: anywhere the lifecycle allows except into `shipped`: shipping is the one step
#: that says "this is live for users", and no agent gets to decide that.
ROBOTS: frozenset[str] = frozenset({
    "queue", "cleanup", "system", "migration", "planner", "manager",
    "architect", "builder", "reviewer", "qa", "budget", "retro",
    "basing", "resolver", "triage", "autopilot", "github", "lesson",
})


#: The group a ticket with no area of its own appears under. A label nobody has
#: set is not a reason to drop a ticket off the roadmap.
UNASSIGNED = "Unassigned"

#: How long an area label may be. It is a column heading, not a description.
AREA_MAX_CHARS = 40

#: A ticket's name is a handle a person can say; its summary, one sentence.
NAME_MAX_WORDS = 6

# Sentence punctuation with more text after it. A lower-case word after the stop
# and the usual abbreviations do not start a new sentence.
_SENTENCE_BREAK = re.compile(
    r"(?<!\be\.g)(?<!\bi\.e)(?<!\bvs)[.!?][\"')\]]*\s+(?=[^a-z\s])"
)

#: What a roadmap card says about a ticket, which is all five things worth
#: knowing at a glance: it is finished, it can be picked up now, somebody (or
#: some run) is holding it, it was rejected, or it waits on work that is
#: unfinished.
ROADMAP_DONE = "done"
ROADMAP_READY = "ready_to_start"
ROADMAP_IN_FLIGHT = "in_flight"
ROADMAP_BLOCKED = "blocked"
ROADMAP_REJECTED = "rejected"

ROADMAP_STATES: tuple[str, ...] = (
    ROADMAP_DONE, ROADMAP_READY, ROADMAP_IN_FLIGHT, ROADMAP_BLOCKED,
    ROADMAP_REJECTED,
)

#: How each state reads in a sentence — the tally in Discord's `/roadmap` and
#: the dashboard's column headings both want the same words.
ROADMAP_LABELS: dict[str, str] = {
    ROADMAP_DONE: "done",
    ROADMAP_READY: "ready to start",
    ROADMAP_IN_FLIGHT: "in flight",
    ROADMAP_BLOCKED: "blocked",
    ROADMAP_REJECTED: "rejected",
}


class TransitionRefused(ValueError):
    """A status change the lifecycle does not allow."""


class Blocked(TransitionRefused):
    """A build refused because the ticket's prerequisites are not finished.

    A subclass of :class:`TransitionRefused` so every surface that already
    reports a refused move — the CLI, the dashboard, Discord — reports this one
    the same way, with the unfinished prerequisites named in the message.
    """

    def __init__(self, ticket_id: int, unmet: list[dict]):
        self.ticket_id = ticket_id
        self.unmet = unmet
        super().__init__(
            f"ticket {ticket_id} is blocked by {describe_prerequisites(unmet)} — "
            f"finish them first"
        )


class AlreadyBuilding(TransitionRefused):
    """A build refused because a run of the same ticket is still ``running``.

    Two builds of one ticket race in their own worktrees and both charge its
    budget (tickets #100794: runs 100349 and 100350). A subclass of
    :class:`TransitionRefused`, so every surface reports it like any refused move.
    """

    def __init__(self, ticket_id: int, run: dict[str, Any]):
        self.ticket_id = ticket_id
        self.run = run
        super().__init__(
            f"ticket {ticket_id} is already being built by run {run['id']} — "
            f"wait for that run to finish, or cancel it on the dashboard if it "
            f"is stuck; nothing was started"
        )


def running_run(ticket_id: int) -> dict[str, Any] | None:
    """The ticket's run that is still ``running``, or None."""
    from . import tracker

    return tracker.get_running_ticket_run(ticket_id)


def refuse_second_build(ticket_id: int) -> None:
    """Raise :class:`AlreadyBuilding` when a run of this ticket is still running.

    Every way into a build calls this before it claims, launches or creates a
    run. A run that finished — completed, failed, paused — does not count.
    """
    run = running_run(ticket_id)
    if run:
        raise AlreadyBuilding(ticket_id, run)


class DependencyRefused(TransitionRefused):
    """A dependency that cannot be stored: unknown, self-referential, a cycle."""


#: A prerequisite counts as met once it has reached one of these. "Done" is the
#: point at which the work exists and has been reviewed; shipping is later, and
#: a ticket that waited for a shipped one has waited for a done one too.
MET: tuple[str, ...] = (DONE, SHIPPED)


def parse_dependencies(raw: Any) -> list[int]:
    """The ticket ids in a stored ``depends_on``, in order, de-duplicated.

    Stored as JSON, but this accepts a list, a comma-separated string, or the
    empty value every pre-dependency ticket carries, so nothing has to care
    which way the ids arrived.
    """
    if raw is None or raw == "":
        return []
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return [int(raw)]
    items: Any = raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            items = json.loads(text)
        except json.JSONDecodeError:
            items = text.replace("#", "").split(",")
        if not isinstance(items, list):
            items = [items]
    ids: list[int] = []
    for item in items:
        try:
            value = int(str(item).strip().lstrip("#"))
        except (TypeError, ValueError):
            continue
        if value > 0 and value not in ids:
            ids.append(value)
    return ids


def encode_dependencies(depends_on: Any) -> str:
    """How a dependency list is stored: JSON, and "" for nothing."""
    ids = parse_dependencies(depends_on)
    return json.dumps(ids) if ids else ""


def dependencies(ticket: dict | int) -> list[int]:
    """The ticket ids a ticket waits on. Empty when it waits on nothing."""
    if isinstance(ticket, int):
        ticket = _tracker().get_backlog_item(ticket) or {}
    return parse_dependencies((ticket or {}).get("depends_on"))


def prerequisites(ticket: dict | int) -> list[dict]:
    """The prerequisite tickets themselves — id, title, status — in order."""
    ids = dependencies(ticket)
    if not ids:
        return []
    known = _tracker().get_ticket_summaries(ids)
    return [known[i] for i in ids if i in known]


def unmet_prerequisites(ticket: dict | int) -> list[dict]:
    """The prerequisites that are not done or shipped yet, and the GitHub issues
    that block an imported ticket."""
    from . import github_sync

    if isinstance(ticket, int):
        ticket = _tracker().get_backlog_item(ticket) or {}
    local = [p for p in prerequisites(ticket) if p.get("status") not in MET]
    return local + github_sync.unmet_blockers(ticket or {})


def is_blocked(ticket: dict | int) -> bool:
    """True when something this ticket waits on is still unfinished."""
    return bool(unmet_prerequisites(ticket))


def describe_prerequisites(unmet: Iterable[dict]) -> str:
    """How a refusal names what is unfinished: "#3 (ready), #4 (in_progress)"."""
    return ", ".join(
        (f"GitHub issue {p['issue']}" if p.get("issue") else f"#{p['id']}")
        + f" ({p.get('status') or BACKLOG})"
        for p in unmet
    ) or "nothing"


def with_dependencies(ticket: dict) -> dict:
    """A ticket dict carrying its prerequisites and whether they block it.

    For a display surface: the dashboard and the Discord views all want the
    same three fields, and none of them should be working the graph out itself.
    ``github`` is the issue an imported ticket came from, else None.
    """
    from . import github_sync, pull_requests

    unmet = unmet_prerequisites(ticket)
    return {
        **ticket,
        "display_name": display_name(ticket),
        "depends_on": dependencies(ticket),
        "prerequisites": prerequisites(ticket),
        "unmet_prerequisites": unmet,
        "blocked": bool(unmet),
        "github": github_sync.issue_info(ticket),
        "pull_request": pull_requests.info(ticket),
    }


def normalize_name(raw: Any) -> str:
    """How a ticket's name is stored: one line, "" for none.

    Refused rather than cut when it is too long: a clipped name says something
    its author did not.
    """
    words = str(raw or "").split()
    if len(words) > NAME_MAX_WORDS:
        raise ValueError(
            f"a ticket name is {NAME_MAX_WORDS} words at most, not {len(words)}"
        )
    return " ".join(words)


def normalize_summary(raw: Any) -> str:
    """How a ticket's summary is stored: one sentence on one line, "" for none."""
    text = " ".join(str(raw or "").split())
    if _SENTENCE_BREAK.search(text):
        raise ValueError("a ticket summary is one sentence")
    return text


#: A cut name does not end on one of these.
_DANGLING = frozenset({
    "a", "an", "the", "to", "of", "and", "or", "in", "on", "for", "with", "when",
    "at", "by", "from", "that",
})

UNTITLED = "Untitled ticket"


def _first_line(*texts: Any) -> str:
    """The first line with words in it, from the first text that has one."""
    for text in texts:
        for line in str(text or "").splitlines():
            words = " ".join(line.split()).lstrip("#*>- ")
            if words:
                return words
    return ""


def fallback_name(title: Any, description: Any = "") -> str:
    """A name for a ticket nobody named: the first-line title, cut to size.

    Never empty, so a ticket is never saved without a name.
    """
    words = _first_line(title, description).split()
    if len(words) > NAME_MAX_WORDS:
        words = words[:NAME_MAX_WORDS]
        while len(words) > 1 and words[-1].lower().strip(",;:") in _DANGLING:
            words.pop()
    return " ".join(words).rstrip(",;:—- ") or UNTITLED


def fallback_summary(title: Any, description: Any = "") -> str:
    """A summary for a ticket nobody summarised: the title's first sentence."""
    line = _first_line(title, description)
    stop = _SENTENCE_BREAK.search(line)
    if stop:
        line = line[:stop.start()] + stop.group().rstrip()
    return line or UNTITLED


def model_name(raw: Any, title: Any, description: Any = "") -> str:
    """The name a model wrote, or the fallback when it is empty or too long.

    A person's over-long name is refused. A model's must not lose the ticket.
    """
    try:
        name = normalize_name(raw)
    except ValueError:
        name = ""
    return name or fallback_name(title, description)


def model_summary(raw: Any, title: Any, description: Any = "") -> str:
    """The summary a model wrote, or the fallback when it is not one sentence."""
    try:
        summary = normalize_summary(raw)
    except ValueError:
        summary = ""
    return summary or fallback_summary(title, description)


def display_name(ticket: dict[str, Any]) -> str:
    """What a person is shown: the name, else the first-line title."""
    return (str(ticket.get("name") or "").strip()
            or str(ticket.get("title") or "").strip())


def display_summary(ticket: dict[str, Any]) -> str:
    """The summary a person is shown under the name.

    "" when there is none, or when it only repeats the name.
    """
    summary = str(ticket.get("summary") or "").strip()
    if summary.rstrip(".!?").casefold() == display_name(ticket).rstrip(".!?").casefold():
        return ""
    return summary


def criteria_of(ticket: dict[str, Any]) -> str:
    """The ticket's definition of done, as the builder and reviewer read it."""
    return str(ticket.get("acceptance_criteria") or "").strip()


def details_open(ticket: dict[str, Any]) -> bool:
    """Whether a ticket's technical details start open.

    True when its last build failed, or the review of its last build asked for
    changes. Not once it is finished, and not while a new build is under way.
    """
    from . import review

    if ticket.get("status") in (IN_PROGRESS, DONE, SHIPPED):
        return False
    run = _tracker().get_ticket_run(ticket["id"]) or {}
    if run.get("status") == "failed":
        return True
    for event in reversed(events(ticket["id"])):
        # A later claim means a newer build, which has its own review.
        if (event.get("to_status") == IN_PROGRESS
                and event.get("from_status") != IN_PROGRESS):
            break
        note_text = str(event.get("note") or "")
        if (event.get("actor") == review.REVIEWER_ACTOR
                and note_text.startswith(review.NOTE_PREFIX)):
            return review.CHANGES_REQUESTED in note_text.split("—", 1)[0]
    return False


def normalize_area(raw: Any) -> str:
    """How an area label is stored: whitespace collapsed, bounded, "" for none.

    Areas are matched by name, so "  engine " and "Engine" must not become two
    columns on the roadmap. Casing is the author's: the planner is asked for a
    small consistent set and :func:`canonical_area` folds what it returns.
    """
    return " ".join(str(raw or "").split())[:AREA_MAX_CHARS]


def canonical_area(raw: Any, known: Iterable[str] = ()) -> str:
    """``raw``, spelled the way ``known`` already spells it if it is in there.

    The planner writes the labels itself, one ticket at a time, and "Engine"
    and "engine" are the same part of the product. Reusing the spelling
    already in play is what keeps a project's set of areas small.
    """
    area = normalize_area(raw)
    if not area:
        return ""
    for name in known:
        if normalize_area(name).casefold() == area.casefold():
            return normalize_area(name)
    return area


def area_of(ticket: dict | int) -> str:
    """Which part of the product a ticket belongs to, or ``UNASSIGNED``."""
    if isinstance(ticket, int):
        ticket = _tracker().get_backlog_item(ticket) or {}
    return normalize_area((ticket or {}).get("area")) or UNASSIGNED


def set_area(ticket_id: int, area: Any, actor: str = "user") -> str:
    """Put a ticket in an area (or, with ""), take it out of one.

    Recorded in ``ticket_events`` with the actor, like every other change to a
    ticket: "why is this on the Website column?" is a question with an answer.
    Returns the stored label.
    """
    tracker = _tracker()
    ticket = tracker.get_backlog_item(ticket_id)
    if not ticket:
        raise TransitionRefused(f"no ticket {ticket_id}")

    was = area_of(ticket)
    now = normalize_area(area)
    tracker.set_ticket_area(ticket_id, now)
    note(ticket_id, actor, f"area: {was} → {now or UNASSIGNED}")
    return now


def set_dependencies(ticket_id: int, depends_on: Any, actor: str = "user") -> list[int]:
    """Record what a ticket waits on, refusing anything unusable.

    Refused: a ticket that does not exist, a ticket depending on itself, and an
    edge that would close a cycle — a cycle is a set of tickets none of which
    can ever start, which is worse than the ordering mistake it came from.
    """
    tracker = _tracker()
    ticket = tracker.get_backlog_item(ticket_id)
    if not ticket:
        raise DependencyRefused(f"no ticket {ticket_id}")

    ids = parse_dependencies(depends_on)
    if ticket_id in ids:
        raise DependencyRefused(f"ticket {ticket_id} cannot depend on itself")

    known = tracker.get_ticket_summaries(ids)
    missing = [i for i in ids if i not in known]
    if missing:
        raise DependencyRefused("no ticket " + ", ".join(str(i) for i in missing))

    graph = tracker.get_ticket_dependency_map()
    graph[ticket_id] = ids
    cycle = _find_cycle(graph, ticket_id)
    if cycle:
        raise DependencyRefused(
            f"ticket {ticket_id} cannot depend on "
            + ", ".join(f"#{i}" for i in ids)
            + ": that would make a cycle ("
            + " -> ".join(f"#{i}" for i in cycle) + ")"
        )

    tracker.set_ticket_dependencies(ticket_id, ids)
    note(ticket_id, actor, "depends on " + (
        ", ".join(f"#{i}" for i in ids) if ids else "nothing"
    ))
    return ids


def _find_cycle(graph: dict[int, list[int]], start: int) -> list[int]:
    """The path from ``start`` back to itself through ``graph``, or []."""
    path: list[int] = []
    seen: set[int] = set()

    def walk(node: int) -> list[int]:
        path.append(node)
        for nxt in graph.get(node, []):
            if nxt == start:
                return [*path, start]
            if nxt not in seen:
                seen.add(nxt)
                found = walk(nxt)
                if found:
                    return found
        path.pop()
        return []

    return walk(start)


def chain(ticket_id: int) -> list[int]:
    """A ticket, everything it waits on and everything that waits on it.

    Transitive both ways and bounded to the ticket's own project: approving
    "this and its chain" means the whole run of work it sits in, not only its
    immediate neighbours. Returns [] for a ticket that does not exist.
    """
    tracker = _tracker()
    ticket = tracker.get_backlog_item(ticket_id)
    if not ticket:
        return []
    rows = tracker.list_project_tickets(ticket.get("project_path") or "")
    graph = {int(t["id"]): dependencies(t) for t in rows}
    graph.setdefault(ticket_id, dependencies(ticket))
    waiting_on_me: dict[int, list[int]] = {}
    for node, parents in graph.items():
        for parent in parents:
            waiting_on_me.setdefault(parent, []).append(node)

    def reach(start: int, edges: dict[int, list[int]]) -> set[int]:
        seen: set[int] = set()
        todo = [start]
        while todo:
            for nxt in edges.get(todo.pop(), []):
                if nxt in graph and nxt not in seen:
                    seen.add(nxt)
                    todo.append(nxt)
        return seen

    found = {ticket_id} | reach(ticket_id, graph) | reach(ticket_id, waiting_on_me)
    return sorted(found)


# A ticket another ticket makes redundant is marked with a note, not a status:
# it is still in the backlog, still visible, and the mark says why nobody should
# build it. "superseded by #7" — the newer ticket replaces it; "duplicate of
# #7" — it asks for the same thing.
SUPERSEDED_BY = "superseded by"
DUPLICATE_OF = "duplicate of"
_REPLACED = re.compile(r"^\s*(superseded by|duplicate of)\s+#?(\d+)", re.IGNORECASE)


def mark_replaced(ticket_id: int, by_id: int, actor: str = "user", *,
                  duplicate: bool = False) -> bool:
    """Record that ``by_id`` supersedes ``ticket_id`` (or that it duplicates it)."""
    if int(ticket_id) == int(by_id):
        raise TransitionRefused(f"ticket {ticket_id} cannot replace itself")
    if not _tracker().get_backlog_item(int(by_id)):
        raise TransitionRefused(f"no ticket {by_id}")
    kind = DUPLICATE_OF if duplicate else SUPERSEDED_BY
    return note(int(ticket_id), actor, f"{kind} #{int(by_id)}")


def replaced_by(ticket: dict[str, Any] | int) -> tuple[str, dict[str, Any]] | None:
    """(kind, the replacing ticket) when a ticket is superseded or a duplicate.

    Only a replacement that still stands counts: one that was rejected replaces
    nothing, so a duplicate of a dropped ticket is worth building after all.
    The latest mark wins.
    """
    ticket_id = ticket if isinstance(ticket, int) else int((ticket or {}).get("id") or 0)
    for event in reversed(events(ticket_id) if ticket_id else []):
        match = _REPLACED.match(event.get("note") or "")
        if not match:
            continue
        other = _tracker().get_ticket_summaries([int(match.group(2))]).get(
            int(match.group(2))
        )
        if other and (other.get("status") or BACKLOG) != REJECTED:
            return match.group(1).lower(), other
        return None
    return None


def rejected_prerequisites(ticket: dict[str, Any] | int) -> list[dict[str, Any]]:
    """Rejected tickets anywhere up this ticket's dependency chain.

    A ticket that waits — directly or through another — on rejected work can
    never start, so approving it would put a ticket in ``ready`` that the queue
    passes over for ever.
    """
    tracker = _tracker()
    seen: set[int] = set()
    rejected: list[dict[str, Any]] = []
    todo = list(dependencies(ticket))
    while todo:
        ticket_id = todo.pop(0)
        if ticket_id in seen:
            continue
        seen.add(ticket_id)
        row = tracker.get_backlog_item(ticket_id)
        if not row:
            continue
        if (row.get("status") or BACKLOG) == REJECTED:
            rejected.append(row)
            continue
        todo.extend(dependencies(row))
    return rejected


def approval_skip(ticket: dict[str, Any]) -> str:
    """Why a ticket should not be approved to ``ready`` now, or "".

    The checks a bulk approval makes before it asks anybody to confirm: the
    ones the lifecycle itself enforces (criteria, status), and the ones it
    cannot see — a ticket something else replaces, or one that waits on work
    nobody will ever finish.
    """
    status = ticket.get("status") or BACKLOG
    if status != BACKLOG:
        return f"already {status}"
    if not (ticket.get("acceptance_criteria") or "").strip():
        return "no acceptance criteria"
    replaced = replaced_by(ticket)
    if replaced:
        kind, other = replaced
        return f"{kind} #{other['id']} ({other.get('status') or BACKLOG})"
    rejected = rejected_prerequisites(ticket)
    if rejected:
        return "waits on rejected " + ", ".join(f"#{r['id']}" for r in rejected)
    return ""


def allowed_transitions(status: str) -> frozenset[str]:
    return TRANSITIONS.get(status, frozenset())


def wip_limit(settings: Any = None) -> int:
    if settings is None:
        from .config import settings as _default_settings
        settings = _default_settings
    return max(1, int(getattr(settings, "wip_limit", 3)))


def _tracker() -> Any:
    from . import tracker
    return tracker


def wip(project_path: str, settings: Any = None) -> dict:
    """WIP accounting for one project: the limit, what is in flight, free slots.

    Counting only. The tickets whose work somebody merged by hand are shipped
    where a project's tickets are *listed* (:func:`board`, :func:`queue`,
    :func:`roadmap`, and the dashboard's queue endpoint), not here: this is
    also read while a build is being launched, which must not wait on git.
    """
    project = _tracker().get_project_by_path(project_path) if project_path else None
    limit = int((project or {}).get("wip_limit") or wip_limit(settings))
    in_flight = _tracker().count_tickets_in_flight(project_path)
    return {
        "limit": limit,
        "in_flight": in_flight,
        "slots": max(0, limit - in_flight),
        "statuses": list(IN_FLIGHT),
    }


def set_wip_limit(project_path: str, limit: int | None) -> bool:
    """Give a project a WIP limit of its own; None goes back to
    ``ENG_CREW_WIP_LIMIT``. False when the folder cannot be registered."""
    if limit is not None and limit < 1:
        raise ValueError("a WIP limit is 1 or more")
    tracker = _tracker()
    project = tracker.get_project_by_path(tracker.normalize_project_path(project_path))
    project_id = project["id"] if project else tracker.ensure_project(project_path)
    if project_id is None:
        return False
    tracker.update_project(int(project_id), wip_limit=limit)
    return True


def queue(project_path: str, limit: int | None = None,
          *, include_blocked: bool = False, check_shipped: bool = True) -> list[dict]:
    """The continuous queue: tickets in ``ready``, highest priority first.

    A ticket whose prerequisites are unfinished is passed over rather than left
    at the head of the queue blocking everything behind it — pulling it would
    be refused every time, and the tickets below it would never be reached.
    ``include_blocked`` is for a surface that is *showing* the queue rather
    than pulling from it. ``check_shipped=False`` is for a caller that must
    not run git, which the shipped check does.
    """
    from . import shipping
    if check_shipped:
        shipping.sweep(project_path)    # hand-merged tickets hold no slot

    rows = _tracker().list_ready_tickets(project_path)
    if not include_blocked:
        rows = [t for t in rows if not is_blocked(t)]
    return rows[:limit] if limit is not None else rows


def move(ticket_id: int, to_status: str, actor: str, note: str = "",
         *, settings: Any = None, human_act: bool = False) -> dict:
    """Move a ticket, recording who did it. Raises TransitionRefused if illegal.

    ``human_act`` says this move only *records* something a person already
    did outside eng-crew — merging a run's work into the project's default
    branch (:mod:`eng_crew.shipping`). Shipping is still a human action; the
    robot refusal below exists so no agent can decide a ticket is live, not to
    stop eng-crew from noticing that somebody made it live. Nobody is pushed
    about such a move either: the person it would reach is the person who did
    it.

    Returns the updated ticket.
    """
    tracker = _tracker()
    ticket = tracker.get_backlog_item(ticket_id)
    if not ticket:
        raise TransitionRefused(f"no ticket {ticket_id}")
    if to_status not in STATUSES:
        raise TransitionRefused(f"{to_status!r} is not a ticket status")

    from_status = ticket.get("status") or BACKLOG
    if to_status == from_status:
        raise TransitionRefused(f"ticket {ticket_id} is already {to_status}")
    if to_status not in allowed_transitions(from_status):
        allowed = ", ".join(sorted(allowed_transitions(from_status))) or "nothing"
        raise TransitionRefused(
            f"a ticket in {from_status} can only move to {allowed}, not {to_status}"
        )

    if (to_status == SHIPPED and not human_act
            and (actor or "system").strip().lower() in ROBOTS):
        raise TransitionRefused(
            f"only a person can ship ticket {ticket_id} — {actor!r} is eng-crew itself"
        )

    if to_status == READY and not (ticket.get("acceptance_criteria") or "").strip():
        raise TransitionRefused(
            f"ticket {ticket_id} has no acceptance criteria — it cannot be ready"
        )

    if to_status == IN_PROGRESS:
        # Prerequisites first, before the budget: a ticket that cannot start
        # yet should not get a budget stop written into its history for a
        # build nobody could have run.
        unmet = unmet_prerequisites(ticket)
        if unmet:
            raise Blocked(ticket_id, unmet)

    if to_status == IN_PROGRESS:
        # Entering in_progress is a build about to start, which is the first
        # place a ticket spends money. Spend authority is checked here so every
        # surface that can launch one — the queue, the dashboard, the CLI —
        # is bound by it without each having to remember.
        from . import budget
        budget.check(ticket_id, "a build", settings=settings)

    if to_status == IN_PROGRESS and from_status not in IN_FLIGHT:
        state = wip(ticket.get("project_path") or "", settings)
        if state["slots"] <= 0:
            raise TransitionRefused(
                f"WIP limit reached ({state['in_flight']}/{state['limit']} in flight) — "
                f"finish something before starting ticket {ticket_id}"
            )

    if not tracker.set_ticket_status(ticket_id, from_status, to_status, actor, note):
        raise TransitionRefused(
            f"ticket {ticket_id} changed status underneath us; it is no longer {from_status}"
        )

    if to_status == SHIPPED:
        # Shipping is the last thing that happens to a ticket, which makes it
        # the only moment its history is complete. The retro is written here,
        # next to the budget check and for the same reason: every surface that
        # can ship one goes through this function. It never raises — the ticket
        # has already shipped.
        from . import retro
        retro.on_shipped(ticket_id, settings)

    # An imported ticket's GitHub issue shows that its build is under way, or
    # stops showing it. Off this thread, and it never raises.
    from . import github_sync
    github_sync.status_changed(ticket_id)

    # And the push to whoever is waiting, for the same reason again: a ticket
    # that is done, failed or rejected is a ticket needing a person, and this
    # is the one place every surface that moves one passes through. It never
    # raises (:func:`eng_crew.notify.ticket_event`) — the move already landed.
    if not human_act:
        from . import notify as notify_mod
        notify_mod.on_transition(ticket_id, from_status, to_status, note,
                                 settings=settings)

    # A done ticket gets its pull request, where a project has that switched on
    # (:mod:`eng_crew.pull_requests`). It never raises here either.
    if to_status == DONE and not human_act:
        from . import pull_requests
        pull_requests.on_done(ticket_id, settings=settings)

    # And, last, the queue: a move that freed a WIP slot is the moment the next
    # ticket could start. Autopilot is off for every project by default, and it
    # reads the failure above before it reads the freed slot, so a project
    # whose ticket just failed finds its own switch already off
    # (:mod:`eng_crew.autopilot`). It never raises here either.
    from . import autopilot as autopilot_mod
    autopilot_mod.on_transition(ticket_id, from_status, to_status,
                                settings=settings)

    return tracker.get_backlog_item(ticket_id) or ticket


def status_label(status: str) -> str:
    return STATUS_LABELS.get(status, status)


def build_refusal(ticket_id: int) -> str:
    """Why a build of this ticket stops a change by hand now, or ""."""
    tracker = _tracker()
    run = tracker.get_live_ticket_run(ticket_id)
    if run:
        return (f"a build of ticket {ticket_id} is running (run {run['id']}) — "
                f"change its status when the build is over")
    if tracker.ticket_build_starting(ticket_id):
        return (f"a build of ticket {ticket_id} is starting — "
                f"change its status when the build is over")
    return ""


def set_by_hand(ticket_id: int) -> bool:
    """True when a person set the ticket's present status by hand."""
    for event in reversed(events(ticket_id)):
        if event.get("from_status") != event.get("to_status"):
            return bool(event.get("manual"))
    return False


def manual_choices(ticket_id: int) -> dict[str, Any]:
    """What a Change status control offers for one ticket."""
    from . import autopilot

    ticket = _tracker().get_backlog_item(ticket_id)
    if not ticket:
        raise TransitionRefused(f"no ticket {ticket_id}")
    current = ticket.get("status") or BACKLOG
    return {
        "current": {"status": current, "label": status_label(current)},
        "options": [
            {"status": s, "label": status_label(s),
             "needs_reason": s not in allowed_transitions(current)}
            for s in MANUAL_STATUSES if s != current
        ],
        "autopilot": autopilot.enabled(ticket.get("project_path") or ""),
        "refusal": build_refusal(ticket_id),
    }


def change_status(ticket_id: int, to_status: str, actor: str, reason: str = "",
                  *, settings: Any = None) -> dict[str, Any]:
    """A person correcting a ticket's status by hand. Returns the ticket.

    The one function behind the dashboard's Change status control, Discord's
    ``/move`` and ``eng-crew move``. Unlike :func:`move` it takes a step the
    lifecycle does not have, given a reason. It is a correction of the record:
    it starts no build, pulls nothing from the queue and pushes no message.
    Raises TransitionRefused with the reason when it cannot be made.
    """
    tracker = _tracker()
    ticket = tracker.get_backlog_item(ticket_id)
    if not ticket:
        raise TransitionRefused(f"no ticket {ticket_id}")

    who = (actor or "").strip()
    if not who or who.lower() in ROBOTS:
        raise TransitionRefused(
            f"only a person can change a status by hand — {actor!r} is not a person"
        )

    wanted = "_".join(str(to_status or "").lower().replace("-", " ").split())
    if wanted not in STATUSES:
        raise TransitionRefused(f"{to_status!r} is not a ticket status")
    if wanted == IN_PROGRESS:
        raise TransitionRefused("only a build sets a ticket to In progress")
    if wanted not in MANUAL_STATUSES:
        raise TransitionRefused(f"{status_label(wanted)} cannot be selected by hand")

    from_status = ticket.get("status") or BACKLOG
    if wanted == from_status:
        raise TransitionRefused(
            f"ticket {ticket_id} is already {status_label(wanted)}"
        )
    running = build_refusal(ticket_id)
    if running:
        raise TransitionRefused(running)
    if wanted == READY and not criteria_of(ticket):
        raise TransitionRefused(
            f"ticket {ticket_id} has no acceptance criteria — it cannot be ready"
        )

    why = (reason or "").strip()
    if not why and wanted not in allowed_transitions(from_status):
        raise TransitionRefused(
            f"give a reason — the normal lifecycle has no step from "
            f"{status_label(from_status)} to {status_label(wanted)}"
        )

    if not tracker.set_ticket_status(ticket_id, from_status, wanted, who, why,
                                     manual=True):
        raise TransitionRefused(
            f"ticket {ticket_id} changed status underneath us; "
            f"it is no longer {status_label(from_status)}"
        )

    if wanted == SHIPPED:
        from . import retro
        retro.on_shipped(ticket_id, settings)
    from . import github_sync
    github_sync.status_changed(ticket_id)

    changed: dict[str, Any] = tracker.get_backlog_item(ticket_id) or ticket
    return changed


def note(ticket_id: int, actor: str, text: str) -> bool:
    """Record something about a ticket without moving it.

    A review verdict belongs in the same history as the status changes — it is
    the reason the next move happened, or the reason none did — but a
    changes-requested verdict moves the ticket nowhere. This writes the event
    with the ticket's current status on both sides.
    """
    ticket = _tracker().get_backlog_item(ticket_id)
    if not ticket:
        return False
    status = ticket.get("status") or BACKLOG
    recorded = _tracker().add_ticket_event(ticket_id, status, status, actor, text)
    if recorded:
        # A changes-requested verdict, an unavailable review and a budget stop
        # move the ticket nowhere, which is exactly why somebody has to be told.
        from . import notify as notify_mod
        notify_mod.on_note(ticket_id, actor, text)
    return recorded


def events(ticket_id: int) -> list[dict]:
    return _tracker().get_ticket_events(ticket_id)


# The heading task_text writes above a ticket's criteria, and the marker
# acceptance_criteria_of() reads them back out of a task string. An execution
# tier only ever sees the flat task, so this is the one channel by which it can
# learn that the work has a definition of done.
CRITERIA_HEADING = "Acceptance criteria:"


def task_text(ticket: dict) -> str:
    """The build instruction for a ticket — what a run is actually asked to do.

    This is what replaced "Execute sprint N": the agent gets the ticket's own
    name (or first-line title), summary, agent prompt (``description``) and
    acceptance criteria, so it can tell when it is done.
    """
    heading = display_name(ticket)
    title = str(ticket.get("title") or "").strip()
    # A name cut from the title must not cost the builder the words left off.
    if title and heading == fallback_name(title):
        heading = title
    parts = [heading]
    for field in ("summary", "description"):
        text = str(ticket.get(field) or "").strip()
        if text and text not in parts:
            parts.append(text)
    criteria = criteria_of(ticket)
    if criteria:
        parts.append(f"{CRITERIA_HEADING}\n" + criteria)
    return "\n\n".join(p for p in parts if p)


def acceptance_criteria_of(task: str) -> str:
    """The acceptance criteria carried by a task string, or "".

    The inverse of :func:`task_text`, for the execution tiers: they are handed a
    flat task with no ticket to consult, and "does this work have a definition of
    done?" changes how they should go about it.
    """
    text = str(task or "")
    index = text.lower().rfind(CRITERIA_HEADING.lower())
    if index == -1:
        return ""
    return text[index + len(CRITERIA_HEADING):].strip()


def summarize(tickets: Iterable[dict]) -> dict[str, int]:
    """Count tickets per status, every status present even at zero."""
    counts = {status: 0 for status in STATUSES}
    for ticket in tickets:
        status = ticket.get("status") or BACKLOG
        counts[status] = counts.get(status, 0) + 1
    return counts


def _lifecycle_key(ticket: dict) -> tuple:
    status = ticket.get("status") or BACKLOG
    order = STATUSES.index(status) if status in STATUSES else len(STATUSES)
    return (order, ticket.get("priority") or 0, ticket.get("id") or 0)


def board(project_path: str, status: str | None = None, limit: int = 20) -> dict:
    """One read of a project's tracker, for any surface that shows it.

    Discord's `/backlog` and the discussion agent's prompt both answer "what is
    going on with this project?", and they must answer it the same way: this is
    the single place that reads it. Tickets come back grouped in lifecycle
    order, each annotated with its spend against budget, and the ones in review
    with their latest verdict.
    """
    from . import budget as budget_mod
    from . import review as review_mod
    from . import shipping

    # Listing a project's tickets is where eng-crew notices that somebody
    # merged a run by hand: rate-limited, so showing the board costs at most
    # one git check a minute.
    shipping.sweep(project_path)

    rows = _tracker().list_project_tickets(project_path)
    counts = summarize(rows)
    state = wip(project_path)

    if status:
        rows = [t for t in rows if (t.get("status") or BACKLOG) == status]
    rows.sort(key=_lifecycle_key)
    shown = [budget_mod.annotate(t) for t in rows[:limit]]
    for ticket in shown:
        if (ticket.get("status") or BACKLOG) == IN_REVIEW:
            ticket["review"] = review_mod.latest_verdict(ticket["id"])

    groups: list[tuple[str, list[dict]]] = []
    for ticket in shown:
        ticket_status = ticket.get("status") or BACKLOG
        if not groups or groups[-1][0] != ticket_status:
            groups.append((ticket_status, []))
        groups[-1][1].append(ticket)

    return {
        "project_path": project_path,
        "wip": state,
        "counts": counts,
        "tickets": shown,
        "groups": groups,
        "total": len(rows),
        "overflow": max(0, len(rows) - len(shown)),
    }


# ── The roadmap ───────────────────────────────────────────────────────────────
#
# The board above answers "what is in flight?" — the lifecycle, status by
# status. The roadmap answers the other question a queue cannot: "what is the
# shape of this product, and what can be worked on next?" Same tickets, grouped
# by area and ordered by dependency rather than by status and priority.
#
# Both the dashboard tab and Discord's /roadmap read this one function, so the
# two surfaces cannot drift on what "blocked" means.


def roadmap_state(ticket: dict) -> str:
    """Which of the five roadmap states a ticket is in."""
    status = ticket.get("status") or BACKLOG
    if status in MET:
        return ROADMAP_DONE
    if status in IN_FLIGHT:
        return ROADMAP_IN_FLIGHT
    # Before the prerequisites: finishing them would not make it startable.
    if status == REJECTED:
        return ROADMAP_REJECTED
    if unmet_prerequisites(ticket):
        return ROADMAP_BLOCKED
    return ROADMAP_READY


def _dependency_depth(tickets_by_id: dict[int, dict]) -> dict[int, int]:
    """How many prerequisites deep each ticket is, as a topological rank.

    A ticket's depth is one past the deepest thing it waits on, so sorting by
    it puts every prerequisite above the tickets that wait on it. Edges that
    point outside this project are ignored (they cannot be ordered against
    tickets that are not on this roadmap), and the ``visiting`` guard means a
    cycle that got into the data some other way orders arbitrarily rather than
    recursing forever.
    """
    depth: dict[int, int] = {}
    visiting: set[int] = set()

    def walk(ticket_id: int) -> int:
        if ticket_id in depth:
            return depth[ticket_id]
        if ticket_id in visiting:
            return 0
        visiting.add(ticket_id)
        parents = [
            i for i in dependencies(tickets_by_id[ticket_id])
            if i in tickets_by_id
        ]
        depth[ticket_id] = 1 + max((walk(i) for i in parents), default=-1)
        visiting.discard(ticket_id)
        return depth[ticket_id]

    for ticket_id in tickets_by_id:
        walk(ticket_id)
    return depth


def roadmap_card(ticket: dict) -> dict:
    """One roadmap card: what it is, where it is, and whether it can start."""
    unmet = unmet_prerequisites(ticket)
    return {
        "id": ticket.get("id"),
        "title": str(ticket.get("title") or ""),
        "name": str(ticket.get("name") or ""),
        "summary": str(ticket.get("summary") or ""),
        "display_name": display_name(ticket),
        "status": ticket.get("status") or BACKLOG,
        "priority": ticket.get("priority"),
        "area": area_of(ticket),
        "state": roadmap_state(ticket),
        "depends_on": dependencies(ticket),
        "unmet_prerequisites": unmet,
        "blocked": bool(unmet),
    }


def _in_build_order(rows: list[dict]) -> list[dict]:
    """Tickets with every prerequisite ahead of what waits on it, then by
    priority — the order the work would actually be built in."""
    depth = _dependency_depth({int(t["id"]): t for t in rows})
    return sorted(rows, key=lambda t: (
        depth.get(int(t["id"]), 0), t.get("priority") or 0, t.get("id") or 0,
    ))


def sort_areas(rows: Iterable[dict[str, Any]]) -> list[str]:
    """The areas these tickets fall in, in the order every surface shows them.

    Build order, not alphabetical: an area sits where its earliest ticket would
    be built, so a roadmap reads Foundation → Engine → … → Admin rather than
    starting at whatever sorts first. Unassigned goes last — it is a leftovers
    pile, not a part of the product, and it should not head the roadmap.
    """
    order: list[str] = []
    for ticket in _in_build_order(list(rows)):
        area = area_of(ticket)
        if area not in order:
            order.append(area)
    return sorted(order, key=lambda a: (a == UNASSIGNED, order.index(a)))


def roadmap(project_path: str, limit: int | None = None) -> dict[str, Any]:
    """A project's tickets grouped by area, in dependency order.

    ``limit`` bounds the total number of cards for a surface that has to fit in
    a message (Discord's /roadmap does); the overflow count says how many were
    left out, since a truncation nobody can see is a lie about the roadmap.
    """
    from . import shipping
    shipping.sweep(project_path)        # same check the board runs

    rows = _tracker().list_project_tickets(project_path)
    cards = [roadmap_card(t) for t in _in_build_order(rows)]

    areas = sort_areas(rows)
    shown = cards
    if limit is not None:
        # Trim from the back of the roadmap — the deepest, lowest-priority work
        # — so what is left is what someone would act on first.
        shown = cards[:limit]
    kept = {c["id"] for c in shown}

    groups = [
        (area, [c for c in shown if c["area"] == area])
        for area in areas if area in {c["area"] for c in shown}
    ]
    counts = {state: 0 for state in ROADMAP_STATES}
    for card in cards:
        counts[card["state"]] = counts.get(card["state"], 0) + 1

    return {
        "project_path": project_path,
        "areas": areas,
        "groups": groups,
        "cards": shown,
        "counts": counts,
        "statuses": summarize(rows),
        "wip": wip(project_path),
        "total": len(cards),
        "overflow": len([c for c in cards if c["id"] not in kept]),
    }
