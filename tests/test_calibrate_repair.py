"""Calibration replays take bounded repair passes, and `eng-crew calibrate replay`.

A real build gets repair passes when its gate fails; a one-shot replay failed
every golden ticket on new lint findings, so the models could not be told
apart. Each test answers one acceptance criterion:

1. Setting bounds the passes, default = verification_max_fix_attempts, 0 = one shot:
   ``test_the_repair_bound_defaults_to_a_real_builds_fix_attempts`` and
   ``test_a_bound_of_zero_is_the_old_one_shot_replay``.
2. A failing gate is repaired on the replay's model/effort, in its worktree:
   ``test_a_lint_finding_the_repair_fixes_ends_with_the_gate_passed``,
   ``test_repair_repeats_until_the_bound`` and
   ``test_the_default_repairer_runs_the_replays_model_and_effort_in_the_worktree``.
3. Checks failed before / after and passes used:
   ``test_a_lint_finding_the_repair_fixes_ends_with_the_gate_passed`` and
   ``test_a_replay_that_needs_no_repair_reports_no_failures_and_no_passes``.
4. Repair cost and turns: ``test_repair_cost_and_turns_are_added_to_the_replay``.
5. Nothing recorded, cleanup on a raise, review only on a final pass:
   ``test_a_repaired_replay_records_nothing_on_the_ticket``,
   ``test_a_repair_that_raises_still_leaves_nothing_behind`` and
   ``test_the_reviewer_runs_only_when_the_final_gate_passes``.
6. / 7. The CLI: ``test_the_cli_compares_pairs_side_by_side`` and the error tests.
8. Docs: ``test_the_docstring_and_claude_md_describe_the_repair_passes``.

Real git repositories and the real gate (ruff included); the builder, the
repairer and the reviewer's model are stand-ins, so no test makes a paid call.
Where a test needs only the gate's pass or fail, its pytest is a stand-in too
(``quick_pytest``).
"""
from __future__ import annotations

import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import repo_templates
from typer.testing import CliRunner

from eng_crew import calibrate, models, prompts, providers, tickets, tracker, verify
from eng_crew.config import Settings
from eng_crew.providers.base import LLMResult


def _git(*args: str, cwd: str | Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


GOOD = "def add(a, b):\n    return a + b\n"
#: Correct, but with an import ruff reports as unused (F401).
LINTY = "import os\n\n\ndef add(a, b):\n    return a + b\n"
BROKEN = "def add(a, b):\n    return a - b\n"
STUB = "def add(a, b):\n    raise NotImplementedError\n"
TEST = "from calc import add\n\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n"


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "calibrate.db")
    tracker.close_connection()
    tracker._init_db()
    yield tmp_path
    tracker.close_connection()


@pytest.fixture
def cfg(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path, worktree_dir=str(tmp_path / "worktrees"),
        ticket_reviewer_provider="claude_cli", ticket_reviewer_model=models.HAIKU,
        verification_lint=True, verification_max_fix_attempts=2,
    )


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, str]:
    """A project with ruff configured, whose ticket was built on ``base``."""
    base = repo_templates.copy("calibrate", _build_project, tmp_path)
    return tmp_path / "proj", base


def _build_project(into: Path) -> str:
    """The project of :func:`repo`, built once; returns the ticket's base."""
    root = into / "proj"
    root.mkdir()
    _git("init", "-q", "-b", "main", cwd=root)
    _git("config", "user.email", "t@example.com", cwd=root)
    _git("config", "user.name", "Test", cwd=root)
    (root / "ruff.toml").write_text('[lint]\nselect = ["F"]\n', encoding="utf-8")
    (root / "calc.py").write_text(STUB, encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_calc.py").write_text(TEST, encoding="utf-8")
    _git("add", "-A", cwd=root)
    _git("commit", "-qm", "the ticket's base", cwd=root)
    base = _git("rev-parse", "HEAD", cwd=root).stdout.strip()
    (root / "calc.py").write_text(GOOD, encoding="utf-8")
    _git("commit", "-qam", "the ticket shipped", cwd=root)
    return base


@pytest.fixture
def golden(db: Path, repo: tuple[Path, str]) -> calibrate.GoldenTicket:
    root, base = repo
    ticket_id = tracker.add_backlog_item(
        "Add two numbers", "calc.add returns the sum", str(root), "",
        acceptance_criteria="- add(2, 3) returns 5",
    )
    return calibrate.GoldenTicket(ticket_id=ticket_id, base_commit=base)


@pytest.fixture
def reviewer(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    box: dict[str, Any] = {"text": "APPROVE — add returns the sum", "cost": 0.05, "calls": []}

    def call_llm(provider: str, model: str, prompt: str, **kw: Any) -> LLMResult:
        box["calls"].append({"provider": provider, "model": model, "prompt": prompt})
        return LLMResult(text=box["text"], cost_usd=box["cost"])

    monkeypatch.setattr("eng_crew.agents.base.call_llm", call_llm)
    return box


@pytest.fixture
def quick_pytest(monkeypatch: pytest.MonkeyPatch) -> None:
    """The gate's pytest answers in this process: does ``add(2, 3)`` give 5?

    That is all :data:`TEST` asks, so the pass or fail is the real one without a
    Python to start. Ruff still runs for real: what it finds is what repair is
    handed. A test of the gate's own pytest child does not take this.
    """
    real = verify._launch

    def launch(cmd: list[str], cwd: Path, timeout: int,
               env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] != ["-m", "pytest"]:
            return real(cmd, cwd, timeout, env)
        module: dict[str, Any] = {}
        try:
            exec((cwd / "calc.py").read_text(encoding="utf-8"), module)
            passed = module["add"](2, 3) == 5
        except Exception:
            passed = False
        return subprocess.CompletedProcess(
            cmd, 0 if passed else 1,
            "1 passed" if passed else "FAILED tests/test_calc.py::test_add", "")

    monkeypatch.setattr(verify, "_tool_available", lambda check, env=None: True)
    monkeypatch.setattr(verify, "_launch", launch)


def builder(write: str, *, cost: float = 1.0, turns: int = 10,
            seen: list[Any] | None = None,
            ) -> Callable[[calibrate.BuildRequest], calibrate.BuildOutcome]:
    def build(request: calibrate.BuildRequest) -> calibrate.BuildOutcome:
        if seen is not None:
            seen.append(request)
        (Path(request.worktree) / "calc.py").write_text(write, encoding="utf-8")
        return calibrate.BuildOutcome(cost_usd=cost, turns=turns, text="done")

    return build


def repairer(*writes: str, cost: float = 0.5, turns: int = 4,
             seen: list[calibrate.RepairRequest] | None = None,
             raise_with: Exception | None = None,
             ) -> Callable[[calibrate.RepairRequest], calibrate.BuildOutcome]:
    """A repairer that writes ``calc.py`` once per pass, in order."""
    queue = list(writes)

    def repair(request: calibrate.RepairRequest) -> calibrate.BuildOutcome:
        if seen is not None:
            seen.append(request)
        if raise_with is not None:
            raise raise_with
        if queue:
            (Path(request.worktree) / "calc.py").write_text(queue.pop(0), encoding="utf-8")
        return calibrate.BuildOutcome(cost_usd=cost, turns=turns, text="repaired")

    return repair


def snapshot(root: Path) -> dict[str, Any]:
    return {
        "main": repo_templates.read_ref(root, "refs/heads/main"),
        "status": _git("status", "--porcelain", cwd=root).stdout,
        "branches": sorted(_git("branch", "--format=%(refname:short)", cwd=root).stdout.split()),
        "worktrees": _git("worktree", "list", "--porcelain", cwd=root).stdout,
    }


# --- 1. the bound -----------------------------------------------------------

def test_the_repair_bound_defaults_to_a_real_builds_fix_attempts() -> None:
    assert calibrate.repair_bound(Settings(verification_max_fix_attempts=3)) == 3
    assert calibrate.repair_bound(Settings(verification_max_fix_attempts=1)) == 1
    assert calibrate.repair_bound(Settings(verification_max_fix_attempts=3,
                                           calibration_max_repair_passes=1)) == 1


@pytest.mark.usefixtures("quick_pytest")
def test_a_bound_of_zero_is_the_old_one_shot_replay(
        golden: calibrate.GoldenTicket, cfg: Settings, reviewer: dict[str, Any],
) -> None:
    cfg.calibration_max_repair_passes = 0
    seen: list[calibrate.RepairRequest] = []
    result = calibrate.replay(golden, models.HAIKU, "low", settings=cfg,
                              builder=builder(LINTY, cost=0.8, turns=9),
                              repairer=repairer(GOOD, seen=seen))
    assert seen == []
    assert result.gate_passed is False
    assert result.repair_passes == 0
    assert result.failed_before == ["ruff"]
    assert result.failed_after == ["ruff"]
    assert result.cost_usd == pytest.approx(0.8)
    assert result.turns == 9
    assert result.repair_cost_usd == 0.0
    assert reviewer["calls"] == []


# --- 2. / 3. repair on the replay's model, and what failed before and after --

def test_a_lint_finding_the_repair_fixes_ends_with_the_gate_passed(
        golden: calibrate.GoldenTicket, cfg: Settings, reviewer: dict[str, Any],
) -> None:
    seen: list[calibrate.RepairRequest] = []
    built: list[calibrate.BuildRequest] = []
    result = calibrate.replay(golden, models.SONNET, "high", settings=cfg,
                              builder=builder(LINTY, seen=built),
                              repairer=repairer(GOOD, seen=seen))

    assert result.gate_passed is True
    assert result.failed_before == ["ruff"]
    assert result.failed_after == []
    assert result.repair_passes == 1
    assert len(seen) == 1
    request = seen[0]
    assert (request.model, request.effort) == (models.SONNET, "high")
    assert Path(request.worktree) == Path(built[0].worktree)
    assert request.attempt == 1
    assert "F401" in request.failures
    # The same prompt a real build's repair pass is handed.
    assert request.prompt == prompts.render(
        "repair-verification-failure", task=request.task, failures=request.failures)
    assert "add(2, 3) returns 5" in request.task


def test_repair_repeats_until_the_bound(
        golden: calibrate.GoldenTicket, cfg: Settings, reviewer: dict[str, Any],
) -> None:
    seen: list[calibrate.RepairRequest] = []
    result = calibrate.replay(golden, models.HAIKU, "low", settings=cfg,
                              builder=builder(BROKEN),
                              repairer=repairer(LINTY, BROKEN, GOOD, seen=seen))
    assert [r.attempt for r in seen] == [1, 2]
    assert result.repair_passes == 2
    assert result.gate_passed is False
    assert result.failed_before == ["pytest"]
    assert result.failed_after == ["pytest"]
    assert reviewer["calls"] == []


@pytest.mark.usefixtures("quick_pytest")
def test_repair_stops_once_the_gate_passes(
        golden: calibrate.GoldenTicket, cfg: Settings, reviewer: dict[str, Any],
) -> None:
    cfg.calibration_max_repair_passes = 3
    seen: list[calibrate.RepairRequest] = []
    result = calibrate.replay(golden, models.HAIKU, "low", settings=cfg,
                              builder=builder(BROKEN),
                              repairer=repairer(LINTY, GOOD, BROKEN, seen=seen))
    assert result.repair_passes == 2
    assert result.gate_passed is True
    assert result.failed_before == ["pytest"]
    assert result.failed_after == []


@pytest.mark.usefixtures("quick_pytest")
def test_a_replay_that_needs_no_repair_reports_no_failures_and_no_passes(
        golden: calibrate.GoldenTicket, cfg: Settings, reviewer: dict[str, Any],
) -> None:
    seen: list[calibrate.RepairRequest] = []
    result = calibrate.replay(golden, models.HAIKU, "low", settings=cfg,
                              builder=builder(GOOD, cost=1.25, turns=17),
                              repairer=repairer(BROKEN, seen=seen))
    assert seen == []
    assert result.gate_passed is True
    assert (result.failed_before, result.failed_after, result.repair_passes) == ([], [], 0)
    assert result.repair_cost_usd == 0.0
    assert result.cost_usd == pytest.approx(1.30)


@pytest.mark.usefixtures("quick_pytest")
def test_the_default_repairer_runs_the_replays_model_and_effort_in_the_worktree(
        golden: calibrate.GoldenTicket, cfg: Settings, reviewer: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    def call_llm(provider: str, model: str, prompt: str, **kw: Any) -> LLMResult:
        calls.append({"provider": provider, "model": model, "prompt": prompt, **kw})
        (Path(kw["cwd"]) / "calc.py").write_text(GOOD, encoding="utf-8")
        return LLMResult(text="fixed", cost_usd=0.3, num_turns=5)

    monkeypatch.setattr(providers, "call_llm", call_llm)
    built: list[calibrate.BuildRequest] = []
    result = calibrate.replay(golden, models.OPUS, "xhigh", settings=cfg,
                              builder=builder(LINTY, seen=built))

    assert len(calls) == 1
    call = calls[0]
    assert (call["provider"], call["model"], call["effort"]) == (
        "claude_cli", models.OPUS, "xhigh")
    assert Path(call["cwd"]) == Path(built[0].worktree)
    assert "F401" in call["prompt"]
    assert call.get("max_budget_usd") is None
    assert result.gate_passed is True
    assert result.repair_cost_usd == pytest.approx(0.3)


# --- 4. cost and turns --------------------------------------------------------

@pytest.mark.usefixtures("quick_pytest")
def test_repair_cost_and_turns_are_added_to_the_replay(
        golden: calibrate.GoldenTicket, cfg: Settings, reviewer: dict[str, Any],
) -> None:
    result = calibrate.replay(golden, models.HAIKU, "low", settings=cfg,
                              builder=builder(BROKEN, cost=1.0, turns=10),
                              repairer=repairer(LINTY, GOOD, cost=0.5, turns=4))
    assert result.repair_passes == 2
    assert result.build_cost_usd == pytest.approx(1.0)
    assert result.repair_cost_usd == pytest.approx(1.0)
    assert result.review_cost_usd == pytest.approx(0.05)
    assert result.cost_usd == pytest.approx(2.05)
    assert result.turns == 18


# --- 5. nothing on the ticket, cleanup, review only on a final pass ----------

@pytest.mark.usefixtures("quick_pytest")
def test_a_repaired_replay_records_nothing_on_the_ticket(
        golden: calibrate.GoldenTicket, repo: tuple[Path, str], cfg: Settings,
        reviewer: dict[str, Any],
) -> None:
    root, _ = repo
    before = snapshot(root)
    row = tracker.get_backlog_item(golden.ticket_id)
    assert row is not None
    status_before = row["status"]
    events_before = len(tickets.events(golden.ticket_id))

    result = calibrate.replay(golden, models.HAIKU, "low", settings=cfg,
                              builder=builder(LINTY), repairer=repairer(GOOD))

    assert result.repair_passes == 1
    after = tracker.get_backlog_item(golden.ticket_id)
    assert after is not None and after["status"] == status_before
    assert len(tickets.events(golden.ticket_id)) == events_before
    assert snapshot(root) == before
    from eng_crew import budget
    spend = budget.status(golden.ticket_id)
    assert spend is not None and spend["spent_usd"] == 0.0


@pytest.mark.usefixtures("quick_pytest")
def test_a_repair_that_raises_still_leaves_nothing_behind(
        golden: calibrate.GoldenTicket, repo: tuple[Path, str], cfg: Settings,
        reviewer: dict[str, Any],
) -> None:
    root, _ = repo
    before = snapshot(root)
    built: list[calibrate.BuildRequest] = []
    with pytest.raises(RuntimeError, match="the repair crashed"):
        calibrate.replay(golden, models.HAIKU, "low", settings=cfg,
                         builder=builder(LINTY, seen=built),
                         repairer=repairer(raise_with=RuntimeError("the repair crashed")))
    assert snapshot(root) == before
    assert not Path(built[0].worktree).exists()
    assert reviewer["calls"] == []


@pytest.mark.usefixtures("quick_pytest")
def test_the_reviewer_runs_only_when_the_final_gate_passes(
        golden: calibrate.GoldenTicket, cfg: Settings, reviewer: dict[str, Any],
) -> None:
    failed = calibrate.replay(golden, models.HAIKU, "low", settings=cfg,
                              builder=builder(LINTY), repairer=repairer(LINTY, LINTY))
    assert failed.gate_passed is False and failed.verdict is None
    assert reviewer["calls"] == []

    passed = calibrate.replay(golden, models.HAIKU, "low", settings=cfg,
                              builder=builder(LINTY), repairer=repairer(GOOD))
    assert passed.gate_passed is True and passed.verdict == "approve"
    assert len(reviewer["calls"]) == 1
    assert "import os" not in reviewer["calls"][0]["prompt"], "the repaired diff is judged"


# --- 6. / 7. eng-crew calibrate replay ---------------------------------------

@pytest.fixture
def two_golden(db: Path, repo: tuple[Path, str], cfg: Settings,
               monkeypatch: pytest.MonkeyPatch) -> list[int]:
    root, base = repo
    ids = [
        tracker.add_backlog_item(f"Add two numbers {n}", "calc.add returns the sum",
                                 str(root), "", acceptance_criteria="- add(2, 3) returns 5")
        for n in (1, 2)
    ]
    cfg.calibration_golden_set = ",".join(f"{i}@{base}" for i in ids)
    monkeypatch.setattr(calibrate, "load_settings", lambda env_file=None: cfg)
    return ids


def _invoke(*args: str) -> Any:
    from eng_crew.cli import app

    return CliRunner().invoke(app, ["calibrate", "replay", *args])


@pytest.mark.usefixtures("quick_pytest")
def test_the_cli_compares_pairs_side_by_side(
        two_golden: list[int], reviewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = two_golden

    def build(request: calibrate.BuildRequest, settings: Any = None) -> calibrate.BuildOutcome:
        # Haiku leaves a lint finding on the first ticket that repair fixes and
        # breaks the second; Opus gets both right first time.
        if request.model == models.HAIKU:
            write = LINTY if request.ticket_id == first else BROKEN
        else:
            write = GOOD
        (Path(request.worktree) / "calc.py").write_text(write, encoding="utf-8")
        return calibrate.BuildOutcome(cost_usd=1.0, turns=10, text="done")

    def repair(request: calibrate.RepairRequest, settings: Any = None) -> calibrate.BuildOutcome:
        if request.ticket_id == first:
            (Path(request.worktree) / "calc.py").write_text(GOOD, encoding="utf-8")
        return calibrate.BuildOutcome(cost_usd=0.5, turns=3, text="repaired")

    monkeypatch.setattr(calibrate, "claude_builder", build)
    monkeypatch.setattr(calibrate, "claude_repairer", repair)

    result = _invoke("--pair", f"{models.HAIKU}:low", "--pair", f"{models.OPUS}:high")

    assert result.exit_code == 0, result.output
    out = result.output
    assert f"{models.HAIKU}:low" in out and f"{models.OPUS}:high" in out
    gate_row = next(ln for ln in out.splitlines() if ln.lstrip().startswith("Gate passed"))
    assert "1/2" in gate_row and "2/2" in gate_row
    assert gate_row.index("1/2") < gate_row.index("2/2"), "pairs in the order given"
    approve_row = next(ln for ln in out.splitlines() if ln.lstrip().startswith("Approved"))
    assert approve_row.split()[-2:] == ["1", "2"]
    cost_row = next(ln for ln in out.splitlines() if ln.lstrip().startswith("Total cost"))
    # Haiku: 2 builds, 3 repairs (1 on the first ticket, 2 on the second), 1 review.
    assert "$3.55" in cost_row and "$2.10" in cost_row
    per_row = next(ln for ln in out.splitlines() if ln.lstrip().startswith("Cost per pass"))
    assert "$3.55" in per_row and "$1.05" in per_row
    # Per ticket: what failed before and after repair.
    first_line = next(ln for ln in out.splitlines()
                      if f"#{first}" in ln and models.HAIKU in ln)
    assert "before: ruff" in first_line and "after: none" in first_line
    second_line = next(ln for ln in out.splitlines()
                       if f"#{second}" in ln and models.HAIKU in ln)
    assert "before: pytest" in second_line and "after: pytest" in second_line


@pytest.mark.usefixtures("quick_pytest")
def test_a_replay_that_raises_is_reported_against_its_ticket_and_the_rest_run(
        two_golden: list[int], reviewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = two_golden

    def build(request: calibrate.BuildRequest, settings: Any = None) -> calibrate.BuildOutcome:
        if request.ticket_id == first:
            raise RuntimeError("the agent crashed")
        (Path(request.worktree) / "calc.py").write_text(GOOD, encoding="utf-8")
        return calibrate.BuildOutcome(cost_usd=1.0, turns=10, text="done")

    monkeypatch.setattr(calibrate, "claude_builder", build)
    monkeypatch.setattr(calibrate, "claude_repairer", repairer())

    result = _invoke("--pair", f"{models.HAIKU}:low")

    assert "Traceback" not in result.output
    error_line = next(ln for ln in result.output.splitlines() if f"#{first}" in ln)
    assert "the agent crashed" in error_line
    gate_row = next(ln for ln in result.output.splitlines()
                    if ln.lstrip().startswith("Gate passed"))
    assert "1/2" in gate_row


@pytest.mark.parametrize("pair, words", [
    (f"{models.HAIKU}:extreme", ["extreme", "effort"]),
    ("no-colon-here", ["no-colon-here", "<model>:<effort>"]),
    (":low", [":low", "<model>:<effort>"]),
])
def test_a_bad_pair_is_a_readable_error_and_a_nonzero_exit(
        two_golden: list[int], monkeypatch: pytest.MonkeyPatch, pair: str, words: list[str],
) -> None:
    called: list[Any] = []
    monkeypatch.setattr(calibrate, "replay", lambda *a, **k: called.append(a))
    result = _invoke("--pair", pair)
    assert result.exit_code != 0
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "Traceback" not in result.output
    for word in words:
        assert word in result.output
    assert called == []


def test_a_bad_golden_set_is_a_readable_error_and_a_nonzero_exit(
        cfg: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg.calibration_golden_set = "101@not-a-sha"
    monkeypatch.setattr(calibrate, "load_settings", lambda env_file=None: cfg)
    result = _invoke("--pair", f"{models.HAIKU}:low")
    assert result.exit_code != 0
    assert isinstance(result.exception, SystemExit)
    assert "101@not-a-sha" in result.output


def test_the_cli_needs_at_least_one_pair() -> None:
    result = _invoke()
    assert result.exit_code != 0
    assert "--pair" in result.output
    assert "No such command" not in result.output


# --- 8. docs ------------------------------------------------------------------

def test_the_docstring_and_claude_md_describe_the_repair_passes() -> None:
    doc = calibrate.__doc__ or ""
    assert "no repair pass" not in doc
    assert "repair pass" in doc
    claude_md = (Path(__file__).resolve().parents[1] / "CLAUDE.md").read_text(encoding="utf-8")
    paragraph = claude_md[claude_md.index("**Calibration**"):]
    paragraph = paragraph[:paragraph.index("\n- ")]
    assert "no repair pass" not in paragraph
    assert "calibration_max_repair_passes" in paragraph.replace("`", "").lower() or \
        "ENG_CREW_CALIBRATION_MAX_REPAIR_PASSES" in paragraph
    assert "eng-crew calibrate replay" in paragraph
