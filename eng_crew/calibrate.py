"""Calibrate the model stack: what the provider offers, and what it is worth.

Three parts, in this order.

**New models.** ``eng-crew calibrate models`` lists the models Anthropic's Models API offers,
marks the ones the active stack routes to, and reports any that is newer than
the stack's own — so a new generation is noticed instead of discovered months
later. It is read-only: it never changes the stack, the overrides or a .env.

The stack's model ids come from :mod:`eng_crew.stacks` and per-role settings,
which take them from :mod:`eng_crew.models`; a model's version is read by
:func:`eng_crew.models.version_of`. There is no second list of ids here.

**Replays.** Which model, at which effort, is worth its price on this codebase is a question
the shipped tickets can answer: each one has acceptance criteria, a known base
and a known good outcome. The **golden set** names a handful of them by ticket
id and the commit its build started from (:func:`golden_set`, configured by
``ENG_CREW_CALIBRATION_GOLDEN_SET``). :func:`replay` rebuilds one of them from
that commit with a given ``(model, effort)`` and reports what came of it — did
the project's own gate pass, what did the independent reviewer say, what did
it cost and how many turns did it take. ``eng-crew calibrate replay --pair
<model>:<effort>`` replays the whole set for each pair (:func:`compare`) and
prints them side by side.

A replay is a measurement, not a build of the ticket:

- It runs in a fresh worktree on a throwaway branch forked from the base
  commit. The project checkout never changes branch, and no branch it already
  has — ``main`` least of all — is moved. The worktree and branch are removed
  afterwards, also when the build raises.
- It records nothing on the ticket: no status change, no ``ticket_events``, no
  charge against the ticket's budget. A shipped ticket stays shipped.
- It gets the repair passes a real build gets, and no more: when the gate
  fails, a repair pass on the replay's own model and effort is handed the same
  failure report and prompt a real build's repair is (``VerifierAgent``), in
  the replay's worktree, and the gate runs again — until it passes or
  :func:`repair_bound` passes have run (``ENG_CREW_CALIBRATION_MAX_REPAIR_PASSES``,
  else ``verification_max_fix_attempts``; 0 is one shot). The result names the
  checks that failed before any repair and after the last, so a model that
  only needed a lint fix is told apart from one that broke the tests.
- Past retros are not carried into the prompt — the ticket's own retro would
  hand the builder the answer it is being measured on.

**Runs.** :func:`run_calibration` replays the whole golden set with each candidate
``(model, effort)``. It shows the caller an estimate first and runs only when
the caller approves it; a spend cap stops it before the next replay that would
pass the cap; and its report — one row per candidate: gate pass rate, reviewer
verdicts, cost and mean turns — is saved under ``<data dir>/calibration`` for
``eng-crew calibrate run`` to print and the dashboard to show. It changes no
stack, override or .env: the person picks the setup from the report.

The builder and the repairer are parameters, so a test can stand them in and
nothing here makes a paid call it did not ask for. The defaults are
:func:`claude_builder`, the single-agent builder's prompt, and
:func:`claude_repairer`, the repair prompt, both run on the given model and
effort.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from dataclasses import replace as dc_replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from . import git_skill, hooks, models, prompts, review, stacks, tickets, tracker
from . import verify as verify_mod
from .config import Settings, load_settings

__all__ = [
    "CalibrateError", "OfferedModel", "ModelReport",
    "calibrate_models", "load_settings", "stack_models",
    "GoldenSetError", "CalibrationError", "GoldenTicket", "BuildRequest",
    "BuildOutcome", "ReplayResult", "golden_set", "replay", "claude_builder",
    "RepairRequest", "claude_repairer", "repair_bound", "parse_pair",
    "TicketOutcome", "PairSummary", "compare",
    "Candidate", "Estimate", "EstimateRow", "CandidateSummary", "CalibrationReport",
    "parse_candidate", "default_candidates", "estimate", "per_replay_estimate",
    "run_calibration", "reports_dir", "save_report", "list_reports", "format_table",
]

#: The provider whose model list is read, and the stack providers that run its
#: models — the Claude CLI routes to the same Anthropic model ids.
PROVIDER = "anthropic"
_PROVIDER_FAMILY = frozenset({"anthropic", "claude_cli"})


class CalibrateError(RuntimeError):
    """The provider's model list could not be read. The message says why."""


@dataclass
class OfferedModel:
    id: str
    display_name: str = ""
    created_at: datetime | None = None
    #: The active stack's roles that route to this model; empty if none does.
    roles: list[str] = field(default_factory=list)
    #: Newer than the models the active stack uses.
    is_newer: bool = False

    @property
    def in_use(self) -> bool:
        return bool(self.roles)


@dataclass
class ModelReport:
    provider: str
    stack: str
    offered: list[OfferedModel]
    #: Model ids the stack uses that the provider did not list.
    not_offered: list[str]

    @property
    def newer(self) -> list[OfferedModel]:
        return [m for m in self.offered if m.is_newer]


def stack_models(settings: Settings) -> dict[str, list[str]]:
    """The provider's models the active stack uses, each with its roles.

    Each role is resolved the way a run resolves it (``get_agent_config``), so
    a per-role override in the environment counts as what the stack uses.
    """
    used: dict[str, list[str]] = {}
    for role, cfg in stacks.get_stack_config(settings.stack).items():
        if not isinstance(cfg, dict):
            continue
        resolved = settings.get_agent_config(role)
        if resolved.get("provider") in _PROVIDER_FAMILY:
            used.setdefault(str(resolved["model"]), []).append(role)
    return used


def _anthropic_client(api_key: str) -> Any:
    try:
        import anthropic
    except ImportError as exc:  # pragma: no cover - a declared dependency
        raise CalibrateError(f"the anthropic package is not installed ({exc})") from exc
    return anthropic.Anthropic(api_key=api_key)


def _list_offered(settings: Settings) -> list[OfferedModel]:
    api_key = settings.anthropic_api_key or os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key:
        raise CalibrateError(
            "Could not list models from Anthropic: ANTHROPIC_API_KEY is not set. "
            "Set it in your .env or environment and try again."
        )
    try:
        page = _anthropic_client(api_key).models.list(limit=1000)
        return [
            OfferedModel(
                id=str(item.id),
                display_name=str(getattr(item, "display_name", "") or ""),
                created_at=getattr(item, "created_at", None),
            )
            for item in page
        ]
    except CalibrateError:
        raise
    except Exception as exc:  # noqa: BLE001 — every provider failure is reported
        detail = str(exc).strip() or type(exc).__name__
        raise CalibrateError(f"Could not list models from Anthropic: {detail}") from exc


def _mark_newer(offered: list[OfferedModel], used: dict[str, list[str]]) -> None:
    """Flag each offered model that is newer than the stack's models.

    A model is compared with the stack's newest model of the same family
    (Opus with Opus), or with the stack's newest model overall when the stack
    uses none of that family. A model with no readable version falls back to
    its release date against the stack models the provider listed.
    """
    family_best: dict[str, tuple[int, int]] = {}
    for model_id in used:
        parsed = models.version_of(model_id)
        if parsed:
            family, version = parsed
            family_best[family] = max(version, family_best.get(family, version))
    overall_best = max(family_best.values(), default=None)
    released = [m.created_at for m in offered if m.in_use and m.created_at]
    latest_release = max(released, default=None)

    for model in offered:
        if model.in_use:
            continue
        parsed = models.version_of(model.id)
        if parsed:
            family, version = parsed
            baseline = family_best.get(family, overall_best)
            model.is_newer = baseline is not None and version > baseline
        elif model.created_at and latest_release:
            try:
                model.is_newer = model.created_at > latest_release
            except TypeError:  # naive vs aware dates: not comparable, not newer
                model.is_newer = False


def calibrate_models(settings: Settings) -> ModelReport:
    """List the provider's models against the active stack. Changes nothing.

    Raises :class:`CalibrateError` with a readable message when the provider's
    list cannot be read.
    """
    used = stack_models(settings)
    offered = _list_offered(settings)
    for model in offered:
        model.roles = list(used.get(model.id, []))
    _mark_newer(offered, used)
    listed = {m.id for m in offered}
    return ModelReport(
        provider=PROVIDER,
        stack=settings.stack,
        offered=offered,
        not_offered=sorted(m for m in used if m not in listed),
    )


# ── Replays ─────────────────────────────────────────────────────────────────────

log = logging.getLogger(__name__)

#: The golden set used when ENG_CREW_CALIBRATION_GOLDEN_SET is empty.
DEFAULT_GOLDEN_SET = Path(__file__).resolve().parent / "golden_tickets.yaml"

#: A base commit is a commit SHA, abbreviated or full. A branch name is not
#: accepted: it moves, and a replay against a moved base measures something else.
_SHA = re.compile(r"^[0-9a-fA-F]{7,40}$")

#: Replay branches live under this prefix, well away from anything a person
#: or a run's own branch would be called.
BRANCH_PREFIX = "eng-crew/calibrate"

#: The builder's tools. No web access: the shipped solution may be one fetch
#: away, and a replay that read it measures nothing.
BUILDER_TOOLS = "Glob,Grep,Read,Edit,Write,Bash,Task,TodoWrite"


class GoldenSetError(ValueError):
    """The configured golden set cannot be read. The message names the entry."""


class CalibrationError(RuntimeError):
    """A replay could not start: an unknown ticket, project or base commit."""


@dataclass(frozen=True)
class GoldenTicket:
    """One shipped ticket and the commit its build started from."""
    ticket_id: int
    base_commit: str


@dataclass(frozen=True)
class BuildRequest:
    """What a builder is asked to do: build ``task`` in ``worktree``."""
    ticket_id: int
    task: str
    worktree: Path
    project_path: str
    base_commit: str
    model: str
    effort: str
    max_turns: int


@dataclass
class BuildOutcome:
    """What a builder reports back."""
    cost_usd: float = 0.0
    turns: int = 0
    text: str = ""


Builder = Callable[[BuildRequest], BuildOutcome]


@dataclass(frozen=True)
class RepairRequest:
    """What a repairer is asked to do: fix ``failures`` in ``worktree``.

    ``prompt`` is the one a real build's repair pass is handed for the same
    failures (:func:`eng_crew.agents.verifier.repair_prompt`).
    """
    ticket_id: int
    task: str
    worktree: Path
    project_path: str
    base_commit: str
    model: str
    effort: str
    attempt: int
    failures: str
    prompt: str
    max_turns: int


Repairer = Callable[[RepairRequest], BuildOutcome]


@dataclass
class ReplayResult:
    """The outcome of one replay.

    ``verdict`` is :data:`review.APPROVE` or :data:`review.CHANGES_REQUESTED`,
    or None when there was no verdict — the gate failed, the build changed
    nothing, or the reviewer could not judge — with ``verdict_reasons`` saying
    which. ``cost_usd`` is the build, its repair passes and the review
    together, and ``turns`` the build's and the repairs'.

    ``failed_before`` names the checks the first gate run failed, before any
    repair; ``failed_after`` those the last gate run failed — the same list
    when no repair ran — and ``repair_passes`` how many repairs ran.
    """
    ticket_id: int
    base_commit: str
    model: str
    effort: str
    gate_passed: bool
    gate_summary: str
    verdict: str | None
    verdict_reasons: str
    cost_usd: float
    turns: int
    build_cost_usd: float = 0.0
    repair_cost_usd: float = 0.0
    review_cost_usd: float = 0.0
    failed_before: list[str] = field(default_factory=list)
    failed_after: list[str] = field(default_factory=list)
    repair_passes: int = 0


# --- the golden set ---------------------------------------------------------

def _settings(settings: Any) -> Any:
    if settings is not None:
        return settings
    from .config import Settings

    return Settings()


def golden_set(settings: Any = None) -> list[GoldenTicket]:
    """The configured golden set, validated. Raises :class:`GoldenSetError`.

    ``ENG_CREW_CALIBRATION_GOLDEN_SET`` is either inline entries —
    ``<ticket id>@<base commit>``, separated by commas or new lines — or a path
    to a YAML or JSON file holding a list of ``{ticket_id, base_commit}``.
    Empty, it is the set shipped with eng-crew (:data:`DEFAULT_GOLDEN_SET`).
    """
    raw = str(getattr(_settings(settings), "calibration_golden_set", "") or "").strip()
    if not raw:
        return _from_file(DEFAULT_GOLDEN_SET)
    path = Path(raw).expanduser()
    if path.suffix.lower() in (".yaml", ".yml", ".json") or path.is_file():
        return _from_file(path)
    return _from_inline(raw)


def _from_inline(raw: str) -> list[GoldenTicket]:
    entries = []
    for token in (t.strip() for t in re.split(r"[,\n]", raw)):
        if not token:
            continue
        ticket_id, sep, commit = token.partition("@")
        where = f"golden set entry {token!r}"
        if not sep:
            raise GoldenSetError(
                f"{where} has no base commit — write it as <ticket id>@<base commit>")
        entries.append(_entry(where, ticket_id.strip(), commit.strip()))
    return _checked(entries, "ENG_CREW_CALIBRATION_GOLDEN_SET")


def _from_file(path: Path) -> list[GoldenTicket]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise GoldenSetError(f"cannot read the golden set file {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise GoldenSetError(f"the golden set file {path} is not valid YAML/JSON: {exc}") from exc
    if isinstance(data, dict) and "tickets" in data:
        data = data["tickets"]
    if not isinstance(data, list):
        raise GoldenSetError(
            f"the golden set file {path} must hold a list of "
            f"{{ticket_id, base_commit}} entries")
    entries = []
    for number, item in enumerate(data, start=1):
        where = f"{path}: entry {number}"
        if not isinstance(item, dict):
            raise GoldenSetError(f"{where} must be a mapping with ticket_id and base_commit")
        for key in ("ticket_id", "base_commit"):
            if item.get(key) in (None, ""):
                raise GoldenSetError(f"{where} has no {key}")
        commit = item["base_commit"]
        if not isinstance(commit, str):
            # An unquoted all-digit SHA reads as a number, and a leading zero
            # is lost on the way: the commit it names is not the one written.
            raise GoldenSetError(
                f"{where}: base_commit {commit!r} must be a quoted string — "
                f"an unquoted SHA can be read as a number")
        entries.append(_entry(where, item["ticket_id"], commit))
    return _checked(entries, str(path))


def _entry(where: str, ticket_id: Any, commit: str) -> GoldenTicket:
    if isinstance(ticket_id, bool):
        ticket_id = str(ticket_id)
    try:
        number = int(str(ticket_id).strip().lstrip("#"))
    except ValueError:
        number = 0
    if number <= 0:
        raise GoldenSetError(f"{where}: ticket id {ticket_id!r} must be a positive whole number")
    if not _SHA.match(commit):
        raise GoldenSetError(
            f"{where}: base commit {commit!r} must be a commit SHA of 7 to 40 hex characters")
    return GoldenTicket(ticket_id=number, base_commit=commit.lower())


def _checked(entries: list[GoldenTicket], source: str) -> list[GoldenTicket]:
    if not entries:
        raise GoldenSetError(f"the golden set in {source} is empty")
    seen: set[int] = set()
    for entry in entries:
        if entry.ticket_id in seen:
            raise GoldenSetError(
                f"golden set in {source}: ticket {entry.ticket_id} appears more than once")
        seen.add(entry.ticket_id)
    return entries


# --- replay -----------------------------------------------------------------

def repair_bound(settings: Any = None) -> int:
    """How many repair passes a replay may take.

    ``calibration_max_repair_passes`` when set, else the bound a real build
    gets (``verification_max_fix_attempts``). Never below 0.
    """
    cfg = _settings(settings)
    bound: Any = getattr(cfg, "calibration_max_repair_passes", None)
    if bound is None:
        bound = getattr(cfg, "verification_max_fix_attempts", 1)
    return max(0, int(bound or 0))


def replay(golden: GoldenTicket, model: str, effort: str, *, settings: Any = None,
           builder: Builder | None = None,
           repairer: Repairer | None = None) -> ReplayResult:
    """Rebuild one golden ticket from its base commit with ``model`` and ``effort``.

    When the gate fails, up to :func:`repair_bound` repair passes run on the
    same model and effort, each followed by the gate again; the reviewer runs
    only when the last gate passes.

    Raises ValueError for an unknown effort or an empty model, and
    :class:`CalibrationError` when the ticket, its project or the base commit
    cannot be found — all before anything is created. An exception from the
    builder or the repairer is passed on, after the worktree and branch are
    removed.
    """
    cfg = _settings(settings)
    model = (model or "").strip()
    if not model:
        raise ValueError("a replay needs a model")
    if effort not in models.EFFORTS:
        raise ValueError(f"unknown effort {effort!r}; use one of {', '.join(models.EFFORTS)}")

    ticket = tracker.get_backlog_item(golden.ticket_id)
    if not ticket:
        raise CalibrationError(f"golden ticket #{golden.ticket_id} is not in the tracker")
    project_path = str(ticket.get("project_path") or "")
    if not project_path or not git_skill.is_git_repo(project_path):
        raise CalibrationError(
            f"golden ticket #{golden.ticket_id}'s project {project_path!r} is not a git repository")
    base = _commit(project_path, golden.base_commit)
    if not base:
        raise CalibrationError(
            f"golden ticket #{golden.ticket_id}: base commit {golden.base_commit} "
            f"is not a commit in {project_path}")

    task = tickets.task_text(ticket)
    test_first = bool(tickets.acceptance_criteria_of(task))
    max_turns = int(cfg.builder_test_first_max_turns if test_first else cfg.builder_max_turns)
    build = builder or (lambda request: claude_builder(request, cfg))
    repair = repairer or (lambda request: claude_repairer(request, cfg))
    max_repairs = repair_bound(cfg)
    branch = f"{BRANCH_PREFIX}/ticket-{golden.ticket_id}-{time.time_ns()}"
    worktree_dir = cfg.worktree_dir or None

    wt: Path | None = None
    try:
        wt = git_skill.create_worktree(project_path, branch, worktree_dir=worktree_dir,
                                       base=base, claim=True)
        names = [n.strip() for n in cfg.worktree_link_dirs.split(",") if n.strip()]
        git_skill.link_into_worktree(git_skill.repo_root(project_path), wt, names)

        outcome = build(BuildRequest(
            ticket_id=golden.ticket_id, task=task, worktree=wt, project_path=project_path,
            base_commit=base, model=model, effort=effort, max_turns=max_turns,
        ))

        gate = verify_mod.verify(
            wt, agent_output=outcome.text, timeout=cfg.verification_timeout,
            base=base, lint=cfg.verification_lint,
            test_workers=cfg.verification_test_workers,
        )
        failed_before = [r.name for r in gate.failures]
        # Truncation is a fact about the build, not the repair's account of
        # it, so it survives the re-verify — exactly as in VerifierAgent.run.
        was_truncated = gate.truncated
        repair_passes, repair_cost, repair_turns = 0, 0.0, 0
        while not gate.passed and not gate.only_slow and repair_passes < max_repairs:
            repair_passes += 1
            fixed = repair(_repair_request(golden, task, wt, project_path, base,
                                           model, effort, repair_passes, gate))
            repair_cost += float(fixed.cost_usd or 0.0)
            repair_turns += int(fixed.turns or 0)
            gate = verify_mod.verify(
                wt, agent_output="", truncated=was_truncated,
                timeout=cfg.verification_timeout, base=base, lint=cfg.verification_lint,
                test_workers=cfg.verification_test_workers,
            )
            if was_truncated and gate.ran_any and not gate.failures:
                gate = dc_replace(gate, truncated=False)
                was_truncated = False
        git_skill.commit_all(wt, f"Calibration replay of #{golden.ticket_id} "
                                 f"({model}, effort {effort})")
        verdict, reasons, review_cost = _review(ticket, project_path, branch, base, gate, cfg)
    finally:
        _clean(project_path, wt, branch, worktree_dir)

    build_cost = float(outcome.cost_usd or 0.0)
    return ReplayResult(
        ticket_id=golden.ticket_id, base_commit=golden.base_commit,
        model=model, effort=effort,
        gate_passed=gate.passed, gate_summary=gate.summary(),
        verdict=verdict, verdict_reasons=reasons,
        cost_usd=build_cost + repair_cost + review_cost,
        turns=int(outcome.turns or 0) + repair_turns,
        build_cost_usd=build_cost, repair_cost_usd=repair_cost,
        review_cost_usd=review_cost,
        failed_before=failed_before, failed_after=[r.name for r in gate.failures],
        repair_passes=repair_passes,
    )


def _repair_request(golden: GoldenTicket, task: str, wt: Path, project_path: str,
                    base: str, model: str, effort: str, attempt: int,
                    gate: verify_mod.VerificationResult) -> RepairRequest:
    """The request for one repair pass, with a real build's report and prompt."""
    from .agents.verifier import VerifierAgent, repair_prompt

    return RepairRequest(
        ticket_id=golden.ticket_id, task=task, worktree=wt, project_path=project_path,
        base_commit=base, model=model, effort=effort, attempt=attempt,
        failures=gate.failure_report(), prompt=repair_prompt(task, gate),
        max_turns=VerifierAgent.REPAIR_MAX_TURNS,
    )


def claude_repairer(request: RepairRequest, settings: Any = None) -> BuildOutcome:
    """A real build's repair pass, on the request's model and effort, in its worktree.

    No budget cap: a replay is charged to no ticket.
    """
    from .agents.verifier import VerifierAgent
    from .providers import call_llm

    cfg = _settings(settings)
    result = call_llm(
        _provider_for(request.model, cfg), request.model, request.prompt,
        allowed_tools=VerifierAgent.REPAIR_TOOLS,
        max_turns=request.max_turns,
        effort=request.effort,
        cwd=str(request.worktree),
        main_project_path=request.project_path,
        ticket_brief=hooks.ticket_brief(request.task, request.base_commit),
    )
    return BuildOutcome(
        cost_usd=float(result.cost_usd or 0.0),
        turns=int(getattr(result, "num_turns", 0) or 0),
        text=result.text or "",
    )


def _provider_for(model: str, cfg: Any) -> str:
    return ("claude_cli" if model.startswith("claude")
            else cfg.get_agent_config("single_agent")["provider"])


def claude_builder(request: BuildRequest, settings: Any = None) -> BuildOutcome:
    """The single-agent builder's prompt, on the request's model and effort."""
    from .agents.single_agent import SingleAgentEngineer
    from .providers import call_llm

    cfg = _settings(settings)
    agent = SingleAgentEngineer(cfg)
    prompt = prompts.render(
        "single-agent-implement",
        task=request.task,
        test_first_block=agent._test_first_block(request.task),
        ui_quality_block=agent._ui_quality_block(str(request.worktree), request.task),
        context_block="",
        lessons_block="",
    )
    result = call_llm(
        _provider_for(request.model, cfg), request.model, prompt,
        allowed_tools=BUILDER_TOOLS,
        max_turns=request.max_turns,
        effort=request.effort,
        cwd=str(request.worktree),
        # The session's guard refuses edits outside the worktree and any git
        # command that would move the checkout's main branch.
        main_project_path=request.project_path,
        ticket_brief=hooks.ticket_brief(request.task, request.base_commit),
    )
    return BuildOutcome(
        cost_usd=float(result.cost_usd or 0.0),
        turns=int(getattr(result, "num_turns", 0) or 0),
        text=result.text or "",
    )


def _commit(project_path: str, ref: str) -> str | None:
    """The full SHA ``ref`` names in this project, or None if it is not a commit."""
    out = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        cwd=git_skill.repo_root(project_path), capture_output=True,
        encoding="utf-8", errors="replace",
    )
    return out.stdout.strip() if out.returncode == 0 and out.stdout.strip() else None


def _review(ticket: dict[str, Any], project_path: str, branch: str, base: str,
            gate: verify_mod.VerificationResult, cfg: Any) -> tuple[str | None, str, float]:
    """(verdict, reasons, cost) for the replay's diff. Records nothing."""
    if not gate.passed:
        return None, f"not reviewed: the gate failed — {gate.summary()}", 0.0
    if not getattr(cfg, "ticket_review_enabled", True):
        return None, "not reviewed: ticket review is disabled", 0.0
    diff = git_skill.branch_diff(project_path, branch, base=base,
                                 max_chars=review.max_diff_chars(cfg))
    if not diff.strip():
        return None, "not reviewed: the build changed nothing", 0.0
    files = git_skill.branch_files(project_path, branch, base=base)
    verification = (
        "The run produced no verifiable evidence — treat its tests as unproven."
        if gate.unverified else "The run passed the project's tests and build."
    )
    try:
        return review.judge(ticket, diff, verification=verification, files=files, settings=cfg)
    except review.ReviewUnavailable as exc:
        return None, f"review unavailable: {exc}", 0.0


def _clean(project_path: str, wt: Path | None, branch: str,
           worktree_dir: str | None) -> None:
    """Remove the replay's worktree and branch. Never raises."""
    if wt is not None:
        try:
            git_skill.remove_worktree(project_path, wt, force=True)
        except Exception as exc:
            log.warning("could not remove the calibration worktree %s: %s", wt, exc)
    try:
        git_skill.discard_stale_worktree_path(project_path, branch, worktree_dir=worktree_dir)
    except Exception as exc:
        log.warning("could not delete the calibration worktree directory for %s: %s",
                    branch, exc)
    try:
        if git_skill.branch_exists(project_path, f"refs/heads/{branch}"):
            git_skill.delete_branch(project_path, branch)
    except Exception as exc:
        log.warning("could not delete the calibration branch %s: %s", branch, exc)


# --- comparing pairs --------------------------------------------------------

def parse_pair(text: str) -> tuple[str, str]:
    """``<model>:<effort>`` as (model, effort). Raises ValueError saying why."""
    model, sep, effort = (text or "").strip().rpartition(":")
    model, effort = model.strip(), effort.strip()
    if not sep or not model or not effort:
        raise ValueError(f"invalid pair {text!r}: write it as <model>:<effort>")
    if effort not in models.EFFORTS:
        raise ValueError(f"invalid pair {text!r}: unknown effort {effort!r}; "
                         f"use one of {', '.join(models.EFFORTS)}")
    return model, effort


@dataclass
class TicketOutcome:
    """One golden ticket under one pair: its replay, or why it could not run."""
    ticket_id: int
    result: ReplayResult | None = None
    error: str = ""


@dataclass
class PairSummary:
    """Every golden ticket replayed with one (model, effort)."""
    model: str
    effort: str
    outcomes: list[TicketOutcome] = field(default_factory=list)

    @property
    def label(self) -> str:
        return f"{self.model}:{self.effort}"

    @property
    def results(self) -> list[ReplayResult]:
        return [o.result for o in self.outcomes if o.result is not None]

    @property
    def passed(self) -> int:
        return sum(1 for r in self.results if r.gate_passed)

    @property
    def approved(self) -> int:
        return sum(1 for r in self.results if r.verdict == review.APPROVE)

    @property
    def errors(self) -> int:
        return sum(1 for o in self.outcomes if o.result is None)

    @property
    def cost_usd(self) -> float:
        return sum(r.cost_usd for r in self.results)

    @property
    def cost_per_pass(self) -> float | None:
        """Total cost over the tickets whose gate passed; None when none did."""
        return self.cost_usd / self.passed if self.passed else None


def compare(pairs: Sequence[tuple[str, str]], golden: Sequence[GoldenTicket], *,
            settings: Any = None, builder: Builder | None = None,
            repairer: Repairer | None = None,
            on_outcome: Callable[[PairSummary, TicketOutcome], None] | None = None,
            ) -> list[PairSummary]:
    """Replay every golden ticket with each pair, in the order given.

    A replay that raises is recorded against its ticket as an error, and the
    rest of the set still runs. ``on_outcome`` hears of each ticket as it
    finishes, so a long comparison can show progress.
    """
    summaries = []
    for model, effort in pairs:
        summary = PairSummary(model=model, effort=effort)
        for entry in golden:
            try:
                outcome = TicketOutcome(entry.ticket_id, result=replay(
                    entry, model, effort, settings=settings,
                    builder=builder, repairer=repairer))
            except Exception as exc:  # noqa: BLE001 — one ticket never stops the set
                log.warning("calibration replay of #%s with %s:%s raised: %s",
                            entry.ticket_id, model, effort, exc)
                outcome = TicketOutcome(entry.ticket_id,
                                        error=str(exc).strip() or type(exc).__name__)
            summary.outcomes.append(outcome)
            if on_outcome is not None:
                on_outcome(summary, outcome)
        summaries.append(summary)
    return summaries


# ── Calibration runs ────────────────────────────────────────────────────────────
#
# A run replays every golden ticket with every candidate setup. It is paid
# work, so it is gated twice: the caller sees an estimate and must approve it
# before the first replay, and a spend cap stops it before the next replay
# that would pass the cap. What it found is saved as a report — one row per
# candidate — under <data dir>/calibration, which the dashboard reads. Nothing
# here changes the stack, its overrides or a .env: the person picks the setup.

#: How much more (or less) a replay costs at each effort than at medium. A
#: rough guide for the estimate, not a price: what was really spent is what the
#: cap counts.
EFFORT_COST_FACTOR: dict[str, float] = {
    "low": 0.6, "medium": 1.0, "high": 1.6, "xhigh": 2.2, "max": 3.0,
}

#: The model whose price ``calibration_replay_estimate_usd`` is quoted at.
REFERENCE_MODEL = models.SONNET

#: Verdict buckets a report counts. ``none`` is a replay with no verdict: the
#: gate failed, the build changed nothing, the reviewer could not judge, or the
#: replay could not run.
VERDICTS = ("approve", "changes_requested", "none")


@dataclass(frozen=True)
class Candidate:
    """One setup a calibration measures: a model at an effort."""
    model: str
    effort: str

    @property
    def label(self) -> str:
        return f"{self.model}@{self.effort}"


def parse_candidate(text: str) -> Candidate:
    """``<model>@<effort>`` as a :class:`Candidate`. Raises ValueError."""
    model, _, effort = str(text or "").strip().rpartition("@")
    model, effort = model.strip(), effort.strip().lower()
    if not model:
        raise ValueError(f"candidate {text!r} has no model — write it as <model>@<effort>")
    if effort not in models.EFFORTS:
        raise ValueError(
            f"candidate {text!r}: unknown effort {effort!r}; use one of "
            f"{', '.join(models.EFFORTS)}")
    return Candidate(model=model, effort=effort)


def default_candidates(settings: Any = None) -> list[Candidate]:
    """The active stack's builder at the default effort and at a careful one."""
    model = str(_settings(settings).get_agent_config("single_agent").get("model") or models.SONNET)
    return [Candidate(model, models.DEFAULT_EFFORT), Candidate(model, models.CAREFUL_EFFORT)]


@dataclass
class EstimateRow:
    candidate: Candidate
    replays: int
    per_replay_usd: float

    @property
    def total_usd(self) -> float:
        return self.replays * self.per_replay_usd


@dataclass
class Estimate:
    """What a calibration run is expected to cost, before it runs."""
    rows: list[EstimateRow]
    golden: list[GoldenTicket]
    cap_usd: float

    @property
    def replays(self) -> int:
        return sum(r.replays for r in self.rows)

    @property
    def total_usd(self) -> float:
        return sum(r.total_usd for r in self.rows)


def per_replay_estimate(candidate: Candidate, settings: Any = None) -> float:
    """The estimated cost of one replay with ``candidate``, in USD."""
    cfg = _settings(settings)
    base = float(getattr(cfg, "calibration_replay_estimate_usd", 2.0) or 0.0)
    reference = models.price_for(REFERENCE_MODEL)["output"] or 1.0
    ratio = models.price_for(candidate.model)["output"] / reference
    return base * ratio * EFFORT_COST_FACTOR.get(candidate.effort, 1.0)


def _cap(cap_usd: float | None, cfg: Any) -> float:
    cap = float(cap_usd if cap_usd is not None
                else getattr(cfg, "calibration_spend_cap_usd", 0.0) or 0.0)
    if cap <= 0:
        raise ValueError(f"a calibration needs a positive spend cap, not ${cap:.2f}")
    return cap


def estimate(golden: list[GoldenTicket], candidates: list[Candidate], *,
             settings: Any = None, cap_usd: float | None = None) -> Estimate:
    """The estimated cost of replaying ``golden`` with every candidate."""
    cfg = _settings(settings)
    return Estimate(
        rows=[EstimateRow(c, len(golden), per_replay_estimate(c, cfg)) for c in candidates],
        golden=list(golden),
        cap_usd=_cap(cap_usd, cfg),
    )


@dataclass
class CandidateSummary:
    """One row of a report: how one candidate did across the golden set."""
    model: str
    effort: str
    replays: int = 0
    gate_passed: int = 0
    total_cost_usd: float = 0.0
    total_turns: int = 0
    errors: int = 0
    verdicts: dict[str, int] = field(default_factory=lambda: dict.fromkeys(VERDICTS, 0))

    @property
    def pass_rate(self) -> float:
        return self.gate_passed / self.replays if self.replays else 0.0

    @property
    def mean_turns(self) -> float:
        return self.total_turns / self.replays if self.replays else 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "model": self.model, "effort": self.effort, "replays": self.replays,
            "gate_passed": self.gate_passed, "pass_rate": self.pass_rate,
            "verdicts": dict(self.verdicts), "total_cost_usd": self.total_cost_usd,
            "mean_turns": self.mean_turns, "errors": self.errors,
        }


@dataclass
class CalibrationReport:
    id: str
    created_at: str
    stack: str
    cap_usd: float
    estimate_usd: float
    spent_usd: float
    candidates: list[CandidateSummary]
    golden: list[GoldenTicket]
    #: One dict per replay that ran, in order.
    replays: list[dict[str, Any]] = field(default_factory=list)
    #: Replays the cap stopped before they started.
    skipped: int = 0
    #: Why the run stopped early; empty when every replay ran.
    stopped: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "created_at": self.created_at, "stack": self.stack,
            "cap_usd": self.cap_usd, "estimate_usd": self.estimate_usd,
            "spent_usd": self.spent_usd, "skipped": self.skipped, "stopped": self.stopped,
            "golden": [{"ticket_id": g.ticket_id, "base_commit": g.base_commit}
                       for g in self.golden],
            "candidates": [c.as_dict() for c in self.candidates],
            "replays": list(self.replays),
        }


def run_calibration(
    golden: list[GoldenTicket],
    candidates: list[Candidate],
    *,
    approve: Callable[[Estimate], bool],
    settings: Any = None,
    cap_usd: float | None = None,
    builder: Builder | None = None,
    replay_fn: Callable[..., ReplayResult] | None = None,
    save: bool = True,
) -> CalibrationReport | None:
    """Replay every golden ticket with every candidate, after approval.

    ``approve`` is shown the :class:`Estimate` before anything runs; unless it
    returns True nothing is replayed, nothing is saved and None is returned.
    The run stops before the next replay whose estimate would take the spend
    past the cap (``cap_usd``, else ``calibration_spend_cap_usd``), and the
    report says so. A replay that raises is recorded as an error, with no
    verdict, and the rest still run. The report is saved unless ``save`` is
    False. It changes no stack, override or .env.
    """
    cfg = _settings(settings)
    if not golden:
        raise ValueError("a calibration needs at least one golden ticket")
    if not candidates:
        raise ValueError("a calibration needs at least one candidate setup")
    est = estimate(golden, candidates, settings=cfg, cap_usd=cap_usd)
    if not approve(est):
        return None

    do_replay = replay_fn or replay
    rows = {c: CandidateSummary(c.model, c.effort) for c in candidates}
    per_replay = {r.candidate: r.per_replay_usd for r in est.rows}
    plan = [(g, c) for g in golden for c in candidates]
    spent = 0.0
    done: list[dict[str, Any]] = []
    stopped, skipped = "", 0

    for index, (ticket, cand) in enumerate(plan):
        if spent + per_replay[cand] > est.cap_usd:
            skipped = len(plan) - index
            stopped = (
                f"Stopped at the spend cap of ${est.cap_usd:.2f}: ${spent:.2f} spent, and "
                f"the next replay (#{ticket.ticket_id} with {cand.label}, est. "
                f"${per_replay[cand]:.2f}) would pass it. {skipped} replay(s) did not run."
            )
            break
        row = rows[cand]
        row.replays += 1
        entry: dict[str, Any] = {"ticket_id": ticket.ticket_id, "model": cand.model,
                                 "effort": cand.effort}
        try:
            result = do_replay(ticket, cand.model, cand.effort, settings=cfg, builder=builder)
        except Exception as exc:  # noqa: BLE001 — one replay's failure is a data point
            log.warning("calibration replay of #%s with %s failed: %s",
                        ticket.ticket_id, cand.label, exc)
            row.errors += 1
            row.verdicts["none"] += 1
            entry.update(gate_passed=False, verdict=None, cost_usd=0.0, turns=0,
                         error=str(exc) or type(exc).__name__)
            done.append(entry)
            continue
        cost = float(result.cost_usd or 0.0)
        spent += cost
        row.total_cost_usd += cost
        row.total_turns += int(result.turns or 0)
        row.gate_passed += int(bool(result.gate_passed))
        row.verdicts[result.verdict if result.verdict in VERDICTS else "none"] += 1
        entry.update(gate_passed=bool(result.gate_passed), gate_summary=result.gate_summary,
                     verdict=result.verdict, verdict_reasons=result.verdict_reasons,
                     cost_usd=cost, turns=int(result.turns or 0))
        done.append(entry)

    now = datetime.now().astimezone()
    report = CalibrationReport(
        id=now.strftime(_REPORT_ID_FORMAT),
        created_at=now.isoformat(timespec="seconds"),
        stack=str(getattr(cfg, "stack", "") or ""),
        cap_usd=est.cap_usd, estimate_usd=est.total_usd, spent_usd=spent,
        candidates=[rows[c] for c in candidates], golden=list(golden),
        replays=done, skipped=skipped, stopped=stopped,
    )
    if save:
        save_report(report, cfg)
    return report


# --- saved reports ----------------------------------------------------------

_REPORT_ID_FORMAT = "%Y%m%dT%H%M%S%f"

def reports_dir(settings: Any = None) -> Path:
    """Where reports are kept: ``<data dir>/calibration``."""
    if settings is not None:
        return Path(settings.data_dir) / "calibration"
    from . import config

    return Path(config.DATA_DIR) / "calibration"


def save_report(report: CalibrationReport, settings: Any = None) -> Path:
    folder = reports_dir(settings)
    folder.mkdir(parents=True, exist_ok=True)
    while True:
        path = folder / f"calibration-{report.id}.json"
        try:
            # "x": never write over a saved report. A coarse clock (Windows)
            # can give two runs the same timestamp.
            with path.open("x", encoding="utf-8") as handle:
                handle.write(json.dumps(report.as_dict(), indent=2))
            return path
        except FileExistsError:
            # One microsecond on, so the newer report still sorts first.
            taken = datetime.strptime(report.id, _REPORT_ID_FORMAT)
            report.id = (taken + timedelta(microseconds=1)).strftime(_REPORT_ID_FORMAT)


def list_reports(settings: Any = None) -> list[dict[str, Any]]:
    """Every saved report, newest first. An unreadable file is skipped."""
    folder = reports_dir(settings)
    if not folder.is_dir():
        return []
    found = []
    for path in folder.glob("calibration-*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("skipping unreadable calibration report %s: %s", path, exc)
            continue
        if isinstance(data, dict) and isinstance(data.get("candidates"), list):
            found.append(data)
    return sorted(found, key=lambda r: str(r.get("id", "")), reverse=True)


# --- the table --------------------------------------------------------------

def _verdict_text(verdicts: dict[str, int]) -> str:
    return (f"{verdicts.get('approve', 0)} approved, "
            f"{verdicts.get('changes_requested', 0)} changes, "
            f"{verdicts.get('none', 0)} none")


def format_table(report: CalibrationReport) -> str:
    """The report as a plain-text table, one row per candidate."""
    head = ("Model", "Effort", "Gate pass", "Verdicts", "Cost", "Mean turns")
    body = [
        (c.model, c.effort, f"{c.gate_passed}/{c.replays} ({c.pass_rate:.0%})",
         _verdict_text(c.verdicts), f"${c.total_cost_usd:.2f}", f"{c.mean_turns:.1f}")
        for c in report.candidates
    ]
    widths = [max(len(row[i]) for row in (head, *body)) for i in range(len(head))]

    def line(cells: tuple[str, ...]) -> str:
        return "  ".join(cell.ljust(w) for cell, w in zip(cells, widths)).rstrip()

    rule = "  ".join("-" * w for w in widths)
    return "\n".join([line(head), rule, *(line(r) for r in body)])
