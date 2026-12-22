"""Calibration replays a shipped ticket with a chosen model and effort.

The golden set — shipped tickets and the commit each build started from — is
config. A replay rebuilds one of them in a throwaway worktree at that commit,
runs the project's own gate and the independent reviewer on the result, and
reports what happened. It never touches the project's main branch, and it
leaves nothing behind, also when the build blows up.

These run against real git repositories and the real gate. Only the builder
(and the reviewer's model) is a stand-in, so no test makes a paid call.
"""
from __future__ import annotations

import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from eng_crew import calibrate, git_skill, models, providers, review, tickets, tracker
from eng_crew.config import Settings
from eng_crew.providers import claude_cli
from eng_crew.providers.base import LLMResult


def _git(*args: str, cwd: str | Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


GOOD = "def add(a, b):\n    return a + b\n"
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
        verification_lint=False,
        # These tests describe the one-shot replay, which a bound of 0 is; it
        # also keeps the real repairer (a paid call) out of them.
        calibration_max_repair_passes=0,
    )


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, str]:
    """A project whose ticket was built on ``base``; main has moved on since."""
    root = tmp_path / "proj"
    root.mkdir()
    _git("init", "-q", "-b", "main", cwd=root)
    _git("config", "user.email", "t@example.com", cwd=root)
    _git("config", "user.name", "Test", cwd=root)
    (root / "calc.py").write_text(STUB, encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_calc.py").write_text(TEST, encoding="utf-8")
    _git("add", "-A", cwd=root)
    _git("commit", "-qm", "the ticket's base", cwd=root)
    base = _git("rev-parse", "HEAD", cwd=root).stdout.strip()
    (root / "calc.py").write_text(GOOD, encoding="utf-8")
    _git("commit", "-qam", "the ticket shipped", cwd=root)
    (root / "NOTES.md").write_text("later work\n", encoding="utf-8")
    _git("add", "-A", cwd=root)
    _git("commit", "-qm", "main moved on", cwd=root)
    return root, base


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
    """The reviewer's model. Answers APPROVE and costs a few cents."""
    box: dict[str, Any] = {"text": "APPROVE — add returns the sum", "cost": 0.05, "calls": []}

    def call_llm(provider: str, model: str, prompt: str, **kw: Any) -> LLMResult:
        box["calls"].append({"provider": provider, "model": model, "prompt": prompt, **kw})
        return LLMResult(text=box["text"], cost_usd=box["cost"])

    monkeypatch.setattr("eng_crew.agents.base.call_llm", call_llm)
    return box


def fake_builder(write: str, *, cost: float = 1.25, turns: int = 17,
                 seen: list[dict[str, Any]] | None = None,
                 raise_after: Exception | None = None,
                 ) -> Callable[[calibrate.BuildRequest], calibrate.BuildOutcome]:
    """A builder that writes ``calc.py`` the way an agent would edit it."""

    def build(request: calibrate.BuildRequest) -> calibrate.BuildOutcome:
        if seen is not None:
            seen.append({
                "request": request,
                "head": _git("rev-parse", "HEAD", cwd=request.worktree).stdout.strip(),
                "branch": git_skill.current_branch(request.worktree),
                "calc": (Path(request.worktree) / "calc.py").read_text(encoding="utf-8"),
            })
        (Path(request.worktree) / "calc.py").write_text(write, encoding="utf-8")
        if raise_after is not None:
            raise raise_after
        return calibrate.BuildOutcome(cost_usd=cost, turns=turns, text="done")

    return build


def branches(root: Path) -> list[str]:
    return sorted(_git("branch", "--format=%(refname:short)", cwd=root).stdout.split())


def status_of(ticket_id: int) -> str:
    row = tracker.get_backlog_item(ticket_id)
    assert row is not None
    return str(row["status"])


def snapshot(root: Path) -> dict[str, Any]:
    return {
        "main": _git("rev-parse", "main", cwd=root).stdout.strip(),
        "checked_out": git_skill.current_branch(root),
        "status": _git("status", "--porcelain", cwd=root).stdout,
        "branches": branches(root),
        "worktrees": [Path(e["path"]).resolve() for e in git_skill.list_worktrees(root)],
    }


# --- the golden set is config, and a bad entry says what is wrong -----------

def test_the_golden_set_is_read_from_config_as_ticket_id_and_base_commit() -> None:
    sha = "0123456789abcdef0123456789abcdef01234567"
    cfg = Settings(calibration_golden_set=f"101@abc1234, 102@{sha}")
    assert calibrate.golden_set(cfg) == [
        calibrate.GoldenTicket(ticket_id=101, base_commit="abc1234"),
        calibrate.GoldenTicket(ticket_id=102, base_commit=sha),
    ]


def test_the_golden_set_can_be_a_yaml_file(tmp_path: Path) -> None:
    path = tmp_path / "golden.yaml"
    path.write_text(
        "- ticket_id: 7\n  base_commit: abcdef1\n"
        "- ticket_id: 8\n  base_commit: '1234567'\n",
        encoding="utf-8",
    )
    got = calibrate.golden_set(Settings(calibration_golden_set=str(path)))
    assert [(g.ticket_id, g.base_commit) for g in got] == [(7, "abcdef1"), (8, "1234567")]


def test_the_shipped_golden_set_has_five_to_eight_valid_entries() -> None:
    got = calibrate.golden_set(Settings(calibration_golden_set=""))
    assert 5 <= len(got) <= 8
    assert len({g.ticket_id for g in got}) == len(got)
    for entry in got:
        assert isinstance(entry.ticket_id, int) and entry.ticket_id > 0
        assert len(entry.base_commit) == 40
        int(entry.base_commit, 16)


@pytest.mark.parametrize("raw, names", [
    ("abc@1234567", ["abc@1234567", "ticket id"]),
    ("101", ["101", "base commit"]),
    ("101@not-a-sha", ["101@not-a-sha", "base commit"]),
    ("101@abc", ["101@abc", "base commit"]),
    ("101@abc1234, 101@def5678", ["101", "more than once"]),
    ("0@abc1234", ["0@abc1234", "ticket id"]),
])
def test_an_invalid_inline_entry_gives_a_clear_error(raw: str, names: list[str]) -> None:
    with pytest.raises(calibrate.GoldenSetError) as err:
        calibrate.golden_set(Settings(calibration_golden_set=raw))
    for name in names:
        assert name in str(err.value)


def test_an_invalid_file_entry_gives_a_clear_error(tmp_path: Path) -> None:
    path = tmp_path / "golden.yaml"
    path.write_text("- ticket_id: 7\n  base_commit: abcdef1\n- ticket_id: 9\n",
                    encoding="utf-8")
    with pytest.raises(calibrate.GoldenSetError) as err:
        calibrate.golden_set(Settings(calibration_golden_set=str(path)))
    assert "entry 2" in str(err.value) and "base_commit" in str(err.value)
    assert str(path) in str(err.value)


# --- replay builds at the base commit, with the model and effort given -------

def test_replay_builds_in_a_fresh_worktree_at_the_base_commit_with_the_model_and_effort(
        golden: calibrate.GoldenTicket,
        repo: tuple[Path, str],
        cfg: Settings,
        reviewer: dict[str, Any],
) -> None:
    root, base = repo
    seen: list[dict[str, Any]] = []

    calibrate.replay(golden, models.HAIKU, "low", settings=cfg,
                     builder=fake_builder(GOOD, seen=seen))

    assert len(seen) == 1
    request = seen[0]["request"]
    assert Path(request.worktree).resolve() != root.resolve()
    assert seen[0]["head"] == base
    assert seen[0]["calc"] == STUB, "the build starts from the base, not from main"
    assert seen[0]["branch"] not in ("main", "master")
    assert request.model == models.HAIKU
    assert request.effort == "low"
    assert request.ticket_id == golden.ticket_id
    assert "add(2, 3) returns 5" in request.task


def test_the_default_builder_runs_the_given_model_and_effort_and_counts_turns(
        golden: calibrate.GoldenTicket,
        repo: tuple[Path, str],
        cfg: Settings,
        reviewer: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    def call_llm(provider: str, model: str, prompt: str, **kw: Any) -> LLMResult:
        calls.append({"provider": provider, "model": model, "prompt": prompt, **kw})
        (Path(kw["cwd"]) / "calc.py").write_text(GOOD, encoding="utf-8")
        return LLMResult(text="implemented", cost_usd=2.5, num_turns=23)

    monkeypatch.setattr(providers, "call_llm", call_llm)

    result = calibrate.replay(golden, models.OPUS, "xhigh", settings=cfg)

    assert len(calls) == 1
    assert calls[0]["model"] == models.OPUS
    assert calls[0]["effort"] == "xhigh"
    assert calls[0]["provider"] == "claude_cli"
    assert Path(calls[0]["cwd"]).resolve() != repo[0].resolve()
    assert result.turns == 23
    assert result.build_cost_usd == pytest.approx(2.5)


def test_the_claude_cli_reports_how_many_turns_a_session_took(
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = claude_cli.ClaudeCLIProvider()
    stream = [{"type": "result", "subtype": "success", "result": "done",
               "total_cost_usd": 0.4, "num_turns": 31, "session_id": "s"}]
    monkeypatch.setattr(provider, "_stream", lambda *a, **k: iter(stream))
    assert provider.call(models.SONNET, "build it").num_turns == 31


def test_an_unknown_effort_is_refused_before_anything_is_built(
        golden: calibrate.GoldenTicket,
        repo: tuple[Path, str],
        cfg: Settings,
) -> None:
    root, _ = repo
    before = snapshot(root)
    with pytest.raises(ValueError, match="effort"):
        calibrate.replay(golden, models.HAIKU, "extreme", settings=cfg,
                         builder=fake_builder(GOOD))
    assert snapshot(root) == before


def test_a_base_commit_the_project_does_not_have_is_a_clear_error(
        golden: calibrate.GoldenTicket,
        repo: tuple[Path, str],
        cfg: Settings,
) -> None:
    root, _ = repo
    before = snapshot(root)
    missing = calibrate.GoldenTicket(golden.ticket_id, "deadbeef" * 5)
    with pytest.raises(calibrate.CalibrationError, match="deadbeef"):
        calibrate.replay(missing, models.HAIKU, "low", settings=cfg, builder=fake_builder(GOOD))
    assert snapshot(root) == before


# --- what replay returns ------------------------------------------------------

def test_a_passing_replay_returns_the_gate_the_verdict_the_cost_and_the_turns(
        golden: calibrate.GoldenTicket,
        repo: tuple[Path, str],
        cfg: Settings,
        reviewer: dict[str, Any],
) -> None:
    result = calibrate.replay(golden, models.HAIKU, "medium", settings=cfg,
                              builder=fake_builder(GOOD, cost=1.25, turns=17))

    assert result.gate_passed is True
    assert result.gate_summary.startswith("PASSED")
    assert result.verdict == review.APPROVE
    assert "sum" in result.verdict_reasons
    assert result.cost_usd == pytest.approx(1.30)
    assert result.turns == 17
    assert (result.ticket_id, result.base_commit) == (golden.ticket_id, golden.base_commit)
    assert (result.model, result.effort) == (models.HAIKU, "medium")
    assert len(reviewer["calls"]) == 1
    assert "return a + b" in reviewer["calls"][0]["prompt"], "the reviewer judges the diff"


def test_a_failing_replay_returns_the_gate_failure(
        golden: calibrate.GoldenTicket,
        repo: tuple[Path, str],
        cfg: Settings,
        reviewer: dict[str, Any],
) -> None:
    result = calibrate.replay(golden, models.HAIKU, "medium", settings=cfg,
                              builder=fake_builder(BROKEN, cost=0.8, turns=9))

    assert result.gate_passed is False
    assert result.gate_summary.startswith("FAILED")
    assert result.verdict is None, "a build that fails the gate is not reviewed"
    assert result.verdict_reasons
    assert result.cost_usd == pytest.approx(0.8)
    assert result.turns == 9
    assert reviewer["calls"] == []


def test_a_reviewer_that_cannot_judge_is_not_a_verdict(
        golden: calibrate.GoldenTicket,
        repo: tuple[Path, str],
        cfg: Settings,
        reviewer: dict[str, Any],
) -> None:
    reviewer["text"] = "UNABLE_TO_JUDGE — the diff is cut"
    result = calibrate.replay(golden, models.HAIKU, "medium", settings=cfg,
                              builder=fake_builder(GOOD))
    assert result.gate_passed is True
    assert result.verdict is None
    assert "could not judge" in result.verdict_reasons


# --- main is never touched, and nothing is left behind -----------------------

def test_replay_leaves_main_alone_and_removes_its_worktree_and_branch(
        golden: calibrate.GoldenTicket,
        repo: tuple[Path, str],
        cfg: Settings,
        reviewer: dict[str, Any],
) -> None:
    root, _ = repo
    before = snapshot(root)
    seen: list[dict[str, Any]] = []
    status_before = status_of(golden.ticket_id)
    events_before = len(tickets.events(golden.ticket_id))

    calibrate.replay(golden, models.HAIKU, "low", settings=cfg,
                     builder=fake_builder(GOOD, seen=seen))

    assert snapshot(root) == before
    assert not Path(seen[0]["request"].worktree).exists()
    assert status_of(golden.ticket_id) == status_before
    assert len(tickets.events(golden.ticket_id)) == events_before


def test_a_failing_replay_also_cleans_up(
        golden: calibrate.GoldenTicket,
        repo: tuple[Path, str],
        cfg: Settings,
        reviewer: dict[str, Any],
) -> None:
    root, _ = repo
    before = snapshot(root)
    seen: list[dict[str, Any]] = []
    calibrate.replay(golden, models.HAIKU, "low", settings=cfg,
                     builder=fake_builder(BROKEN, seen=seen))
    assert snapshot(root) == before
    assert not Path(seen[0]["request"].worktree).exists()


def test_a_builder_that_raises_still_leaves_nothing_behind(
        golden: calibrate.GoldenTicket,
        repo: tuple[Path, str],
        cfg: Settings,
        reviewer: dict[str, Any],
) -> None:
    root, _ = repo
    before = snapshot(root)
    seen: list[dict[str, Any]] = []

    with pytest.raises(RuntimeError, match="the agent crashed"):
        calibrate.replay(golden, models.HAIKU, "low", settings=cfg,
                         builder=fake_builder(BROKEN, seen=seen,
                                              raise_after=RuntimeError("the agent crashed")))

    assert snapshot(root) == before
    assert not Path(seen[0]["request"].worktree).exists()


def test_an_unquoted_numeric_sha_in_a_file_is_a_clear_error(tmp_path: Path) -> None:
    """YAML reads 0123456 as a number and drops the zero: refuse, do not guess."""
    path = tmp_path / "golden.yaml"
    path.write_text("- ticket_id: 7\n  base_commit: 0123456\n", encoding="utf-8")
    with pytest.raises(calibrate.GoldenSetError, match="quoted string"):
        calibrate.golden_set(Settings(calibration_golden_set=str(path)))


# --- a whole calibration run, against the real repository -------------------

def test_a_calibration_run_replays_each_candidate_and_leaves_the_project_alone(
        golden: calibrate.GoldenTicket,
        repo: tuple[Path, str],
        cfg: Settings,
        reviewer: dict[str, Any],
) -> None:
    """Every candidate replays the golden ticket at its base commit; main never
    moves, and no worktree or branch is left once the run is over."""
    root, base = repo
    before = snapshot(root)
    seen: list[dict[str, Any]] = []

    report = calibrate.run_calibration(
        [golden],
        [calibrate.Candidate(models.HAIKU, "low"), calibrate.Candidate(models.SONNET, "high")],
        approve=lambda est: True, settings=cfg, cap_usd=50.0,
        builder=fake_builder(GOOD, seen=seen),
    )

    assert report is not None
    assert [(s["request"].model, s["request"].effort) for s in seen] == [
        (models.HAIKU, "low"), (models.SONNET, "high")]
    assert all(s["head"] == base for s in seen)
    assert all(row.gate_passed == 1 and row.verdicts["approve"] == 1
               for row in report.candidates)
    assert snapshot(root) == before
    assert not any(Path(s["request"].worktree).exists() for s in seen)
    assert not [b for b in branches(root) if b.startswith(calibrate.BRANCH_PREFIX)]
    assert status_of(golden.ticket_id) == "backlog"
