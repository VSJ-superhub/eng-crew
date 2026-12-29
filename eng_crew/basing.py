"""What a ticket's run forks from — its prerequisites' work, not the code behind it.

A prerequisite counts as met once it is ``done``, but a done ticket's work lives
on its run's branch, and nothing merges that branch for you. So a dependent
ticket forking from the project checkout's HEAD started from code where its
prerequisite had never happened: the agent read a codebase missing the schema it
was told to build an API on, and built it again.

The rule, in order:

  * The caller asked for a base (``eng-crew ticket --base``, ``base_branch`` to
    ``run_task``) — that wins, untouched. An explicit base is a decision.
  * Every prerequisite's branch is already in HEAD — nothing to do, fork from
    HEAD exactly as before. This is the normal state once work is merged.
  * A prerequisite's branch that another unmerged prerequisite's branch already
    contains (one run stacked on the other) is carried by that branch and is
    not merged a second time.
  * Exactly one prerequisite branch is left and it already contains HEAD —
    fork from that branch.
  * Otherwise — several branches, or one that HEAD has moved on from — merge
    them onto HEAD on a branch of their own and fork from that, so the run sees
    the prerequisites' work *and* whatever landed on HEAD meanwhile. If they
    cannot be combined, the build is refused *before* it starts, naming the
    prerequisites that conflict — with each other, or with HEAD — and nothing
    is left behind: a half-merged base is worse than no build.
  * A conflict is resolved by an agent, not by hand (:mod:`eng_crew.resolve`):
    it merges the branches onto HEAD on :func:`resolved_branch` and fixes the
    conflicts there. That branch then stands in for every prerequisite branch
    it contains, by the same rules — fork from it while it contains HEAD, merge
    it onto HEAD once HEAD has moved on.

:func:`resolve_base` is called by the one command every surface launches
(``eng-crew ticket <id>``), so the CLI, the dashboard, Discord's ``/build`` and
a queue pull cannot disagree about it. A surface that claims the ticket before
launching calls :func:`ensure_buildable` first, so a refusal reaches the person
who asked instead of a log, and the ticket stays where it was.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

#: Branch prefix for the branch that merges several prerequisites onto HEAD.
#: Distinct from a run's own prefix: this one carries no new work, only the
#: combination a run is about to be built on.
BASE_PREFIX = "eng-crew/base"

#: Branch prefix for a base whose conflicts an agent resolved. Kept apart from
#: BASE_PREFIX because a trial base is deleted as soon as it is made, and this
#: one is the work a person paid for.
RESOLVED_PREFIX = "eng-crew/resolved"

#: What every conflict refusal says, so a surface can recognise one and offer
#: to resolve it.
REFUSED = "cannot be built on its prerequisites"

#: Who the ticket's history credits with noticing the conflict. Not a person:
#: nobody decided this, the branches did.
ACTOR = "basing"

#: The note a recorded conflict starts with. :mod:`eng_crew.notify` keys off
#: it, so every refusal recorded through :func:`record_conflict` reaches the
#: phone by one path rather than one per surface.
CONFLICT_NOTE_PREFIX = "conflict:"


def resolved_branch(ticket_id: int) -> str:
    """Where an agent's resolution of a ticket's prerequisite conflicts lives."""
    return f"{RESOLVED_PREFIX}/ticket-{ticket_id}"


@dataclass
class Base:
    """Where a run starts, and why — recorded on the run.

    ``ref`` is None for "the project checkout's HEAD", which is what every run
    with nothing to stack on gets, and what the pipeline already did.
    """
    ref: str | None = None
    reason: str = "the project checkout's HEAD"
    #: The prerequisite ids whose work this base carries, in dependency order.
    prerequisites: list[int] = field(default_factory=list)


class ConflictingPrerequisites(Exception):
    """Prerequisite branches that cannot be merged onto HEAD.

    Either they conflict with each other, or — ``with_head`` — one of them
    conflicts with HEAD itself, which has moved on since it was branched.

    Not a transition refusal: the lifecycle is happy — the prerequisites *are*
    done. It is the code that does not combine, and a person has to merge it.
    """

    def __init__(
        self, ticket_id: int, conflicting: list[int], detail: str = "",
        *, with_head: bool = False,
    ):
        self.ticket_id = ticket_id
        self.conflicting = conflicting
        self.with_head = with_head
        self.detail = detail
        named = ", ".join(f"#{i}" for i in conflicting)
        if with_head:
            what = f"{named}'s branch conflicts with HEAD"
        else:
            what = f"{named} conflict with each other"
        #: The facts without the advice: which prerequisites, and what they
        #: conflict with. What a notification repeats back.
        self.summary = what + (f" ({detail})" if detail else "")
        what += f" — resolve the conflicts first (eng-crew resolve {ticket_id})"
        super().__init__(
            f"ticket {ticket_id} {REFUSED}: {what}"
            + (f" ({detail})" if detail else "")
        )


def record_conflict(exc: ConflictingPrerequisites) -> bool:
    """Write a refused-for-conflicts build into the ticket's history.

    The one place a merge conflict becomes a recorded fact, so the push that
    tells somebody about it (:mod:`eng_crew.notify`) hangs off the lifecycle
    like every other notification — the CLI, the dashboard, MCP ``run_task``,
    Discord's ``/build`` and a queue pull all reach it through
    :func:`ensure_buildable`, and a future action that refuses for the same
    reason calls it directly rather than growing a push of its own.

    Best-effort, like the push itself: a tracker that cannot record this must
    not turn a refusal into a crash.
    """
    from . import tickets

    try:
        return tickets.note(
            exc.ticket_id, ACTOR,
            f"{CONFLICT_NOTE_PREFIX} {exc.summary} — the build was refused",
        )
    except Exception as error:                                # pragma: no cover
        log.warning("could not record #%s's conflict: %s", exc.ticket_id, error)
        return False


def _as_ticket(ticket: dict | int) -> dict:
    from . import tracker

    if isinstance(ticket, int):
        return tracker.get_backlog_item(ticket) or {}
    return ticket or {}


def head_ref(project_path: str, *, fetch: bool = True) -> str:
    """What "HEAD" means for this project's new work.

    The checkout's HEAD — except for a project that syncs with GitHub, where it
    is the newest default branch on ``origin``, fetched first
    (:func:`eng_crew.github_sync.base_ref`).
    """
    from . import github_sync

    return github_sync.base_ref(project_path, refresh=fetch)


def _unmerged_branch(project_path: str, prerequisite_id: int,
                     head: str = "HEAD") -> str | None:
    """The branch holding a prerequisite's work, if HEAD does not have it yet.

    The last run of the ticket that left a branch is the one that counts: an
    earlier attempt was superseded by the one the reviewer approved.
    """
    from . import git_skill, tracker

    for run in reversed(tracker.get_ticket_runs(prerequisite_id)):
        branch = (run.get("git_branch") or "").strip()
        if not branch or not git_skill.branch_exists(project_path, branch):
            continue
        if git_skill.is_contained_in(project_path, branch, head):
            return None                 # already in HEAD: nothing to stack on
        return branch
    return None


def resolve_base(ticket: dict | int, *, explicit_base: str = "") -> Base:
    """Where this ticket's run should fork from. Never touches the checkout.

    Raises :class:`ConflictingPrerequisites` when the unmerged prerequisite
    branches do not combine with each other or with HEAD.
    """
    from . import git_skill, tickets

    explicit = (explicit_base or "").strip()
    if explicit:
        return Base(explicit, f"the caller asked to base this run on {explicit}")

    row = _as_ticket(ticket)
    ticket_id = int(row.get("id") or 0)
    project_path = row.get("project_path") or ""
    prereqs = tickets.dependencies(row)
    if not project_path:
        return Base()
    head = head_ref(project_path)
    if head == "HEAD":
        start, described = None, "the project checkout's HEAD"
    else:
        start, described = head, f"{head} — the newest default branch on GitHub"
    if not prereqs or not git_skill.is_git_repo(project_path):
        return Base(start, described)

    unmerged, refs = unmerged_prerequisites(row, head=head)

    if not unmerged:
        return Base(
            start, f"{described} — every prerequisite's work is already in it", prereqs,
        )

    ids = [i for i, _ in unmerged]
    resolved = resolved_branch(ticket_id)
    stands_in = (git_skill.branch_exists(project_path, resolved)
                 and all(git_skill.is_contained_in(project_path, r, resolved) for r in refs))
    if stands_in:
        refs = [resolved]

    if len(refs) == 1 and git_skill.is_contained_in(project_path, head, refs[0]):
        named = ", ".join(f"#{i}" for i in ids)
        if stands_in:
            return Base(resolved, f"{resolved} — the conflicts merging {named} "
                                  f"onto HEAD were resolved there", ids)
        return Base(
            refs[0],
            f"{named}'s branch {refs[0]} — the work is done but not in {head} yet"
            if len(ids) == 1 else
            f"{refs[0]} — it carries {named}, done but not in {head} yet",
            ids,
        )

    branch = git_skill.make_branch_name(BASE_PREFIX, f"ticket-{ticket_id}")
    failed, merged = git_skill.merge_branches(project_path, branch, refs, base=head)
    if failed:
        if stands_in:
            # HEAD moved on and no longer agrees with the resolution.
            raise ConflictingPrerequisites(ticket_id, ids, failed, with_head=True)
        failed_ids = [i for i, b in unmerged if b == failed]
        # The first branch merged onto HEAD alone, so a failure there can only
        # be with HEAD; a later one may still be, if it fails against HEAD too.
        if not merged or git_skill.merges_cleanly(project_path, head, failed) is False:
            raise ConflictingPrerequisites(ticket_id, failed_ids, failed, with_head=True)
        # Otherwise whoever merged cleanly before the failure is who it
        # conflicts with.
        conflicting = [i for i, b in unmerged if b == failed or b in merged]
        raise ConflictingPrerequisites(ticket_id, conflicting or ids, failed)

    named = ", ".join(f"#{i}" for i in ids)
    if stands_in:
        reason = (f"{branch} — the conflicts merging {named} were resolved on "
                  f"{resolved}, and {head} has moved on since, so it was merged onto it")
    elif len(refs) == 1:
        reason = (f"{branch} — {named} {'is' if len(ids) == 1 else 'are'} done "
                  f"but not in {head} yet, and {head} has moved on since, so "
                  f"{refs[0]} was merged onto it")
    else:
        reason = (f"{branch} — {named} are done but not in {head} yet, so their "
                  f"branches were merged onto it")
    return Base(branch, reason, ids)


def unmerged_prerequisites(
    ticket: dict | int, *, head: str = "HEAD",
) -> tuple[list[tuple[int, str]], list[str]]:
    """A ticket's prerequisites whose work HEAD lacks, and the branches to merge.

    ``(unmerged, refs)``: each unmerged prerequisite with the branch holding its
    work, and the distinct branches that carry all of it — a branch another of
    them already contains is left out.
    """
    from . import git_skill, tickets

    row = _as_ticket(ticket)
    project_path = row.get("project_path") or ""
    if not project_path or not git_skill.is_git_repo(project_path):
        return [], []
    unmerged: list[tuple[int, str]] = []
    for prerequisite_id in tickets.dependencies(row):
        try:
            branch = _unmerged_branch(project_path, prerequisite_id, head)
        except Exception as exc:
            # Basing is an improvement on forking from HEAD, not a precondition
            # for building. An unreadable repo must not block the work.
            log.warning("could not read #%s's branch: %s", prerequisite_id, exc)
            continue
        if branch:
            unmerged.append((prerequisite_id, branch))
    # A branch another prerequisite's branch already contains (its run was
    # stacked on this one) is carried by that branch; merging it again adds
    # nothing, and would only muddy who a conflict is with.
    refs = list(dict.fromkeys(
        b for _, b in unmerged
        if not any(other != b and git_skill.is_contained_in(project_path, b, other)
                   for _, other in unmerged)
    ))
    return unmerged, refs


def ensure_buildable(ticket: dict | int, *, explicit_base: str = "",
                     record: bool = True) -> None:
    """Raise if this ticket cannot be based on its prerequisites. Creates nothing.

    The pre-flight for a surface that claims a ticket before launching the
    build: the refusal has to arrive before the claim, or the ticket holds a WIP
    slot for a build that was never going to start.

    A refusal is recorded on the ticket on its way past, which is what reaches
    the person's phone. ``record=False`` is for a caller only *asking* whether
    there is a conflict — :mod:`eng_crew.resolve`, which is the answer to one.
    """
    from . import git_skill

    try:
        base = resolve_base(ticket, explicit_base=explicit_base)
    except ConflictingPrerequisites as exc:
        if record:
            record_conflict(exc)
        raise
    if base.ref and base.ref.startswith(BASE_PREFIX + "/"):
        # This check made a merge branch to prove the merge works; the build
        # will make its own. Leaving this one would litter the repo.
        row = _as_ticket(ticket)
        try:
            git_skill.delete_branch(row.get("project_path") or "", base.ref)
        except Exception as exc:
            log.warning("could not clean up the trial base %s: %s", base.ref, exc)
