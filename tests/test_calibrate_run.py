"""Calibration runs: estimate, approve, replay under a cap, report.

``calibrate.run_calibration`` replays every golden ticket with every candidate
(model, effort) setup. Before it replays anything it hands the caller an
estimate and spends nothing unless the caller approves it; a spend cap stops
it before the next replay that would pass the cap; and what it found is a
report — one row per candidate — saved so the dashboard can show it.

The replay itself is a stand-in here (``test_calibrate.py`` covers the real
one against real git repositories), so no test makes a paid call.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, tzinfo
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from eng_crew import calibrate, config, models, review, stacks
from eng_crew.config import Settings

GOLDEN = [
    calibrate.GoldenTicket(ticket_id=101, base_commit="abc1234"),
    calibrate.GoldenTicket(ticket_id=102, base_commit="abc1235"),
    calibrate.GoldenTicket(ticket_id=103, base_commit="abc1236"),
]


def _result(golden: calibrate.GoldenTicket, model: str, effort: str, *,
            passed: bool = True, verdict: str | None = review.APPROVE,
            cost: float = 1.0, turns: int = 10) -> calibrate.ReplayResult:
    return calibrate.ReplayResult(
        ticket_id=golden.ticket_id, base_commit=golden.base_commit,
        model=model, effort=effort, gate_passed=passed,
        gate_summary="ok" if passed else "tests failed",
        verdict=verdict if passed else None,
        verdict_reasons="fine" if passed else "not reviewed: the gate failed",
        cost_usd=cost, turns=turns,
    )


class FakeReplay:
    """Records every replay asked for; answers from ``outcomes`` or a default."""

    def __init__(self, outcomes: dict[tuple[int, str, str], dict[str, Any]] | None = None,
                 cost: float = 1.0):
        self.calls: list[tuple[int, str, str]] = []
        self.outcomes = outcomes or {}
        self.cost = cost

    def __call__(self, golden: calibrate.GoldenTicket, model: str, effort: str,
                 **kw: Any) -> calibrate.ReplayResult:
        self.calls.append((golden.ticket_id, model, effort))
        spec = {"cost": self.cost, **self.outcomes.get((golden.ticket_id, model, effort), {})}
        return _result(golden, model, effort, **spec)


@pytest.fixture
def cfg(tmp_path: Path) -> Settings:
    # One replay at Sonnet, medium effort, is estimated at exactly $1.
    return Settings(data_dir=tmp_path, calibration_replay_estimate_usd=1.0,
                    calibration_spend_cap_usd=100.0)


def sonnet_med() -> Any:
    return calibrate.Candidate(models.SONNET, "medium")


def opus_high() -> Any:
    return calibrate.Candidate(models.OPUS, "high")


# --- candidates -------------------------------------------------------------

def test_a_candidate_is_model_at_effort() -> None:
    assert calibrate.parse_candidate(f"{models.OPUS}@high") == opus_high()
    with pytest.raises(ValueError, match="effort"):
        calibrate.parse_candidate(f"{models.OPUS}@extreme")
    with pytest.raises(ValueError, match="model"):
        calibrate.parse_candidate("@high")


# --- the estimate and the approval gate -------------------------------------

def test_the_estimate_covers_every_replay_and_scales_with_model_and_effort(
        cfg: Settings) -> None:
    est = calibrate.estimate(GOLDEN, [sonnet_med(), opus_high()], settings=cfg)
    assert est.replays == 6
    rows = {(r.candidate.model, r.candidate.effort): r for r in est.rows}
    assert rows[(models.SONNET, "medium")].per_replay_usd == pytest.approx(1.0)
    assert rows[(models.SONNET, "medium")].total_usd == pytest.approx(3.0)
    # Opus costs more per token than Sonnet, and high effort more than medium.
    assert rows[(models.OPUS, "high")].per_replay_usd > 1.0
    assert est.total_usd == pytest.approx(sum(r.total_usd for r in est.rows))


def test_refused_approval_spends_nothing_and_saves_nothing(cfg: Settings) -> None:
    fake = FakeReplay()
    shown: list[calibrate.Estimate] = []

    def refuse(est: calibrate.Estimate) -> bool:
        shown.append(est)
        return False

    report = calibrate.run_calibration(
        GOLDEN, [sonnet_med(), opus_high()], approve=refuse, settings=cfg, replay_fn=fake)

    assert report is None
    assert len(shown) == 1 and shown[0].total_usd > 0  # the estimate came first
    assert fake.calls == []
    assert calibrate.list_reports(cfg) == []


def test_approval_is_asked_before_the_first_replay(cfg: Settings) -> None:
    fake = FakeReplay()
    order: list[str] = []

    def approve(est: calibrate.Estimate) -> bool:
        order.append(f"approve:{len(fake.calls)}")
        return True

    report = calibrate.run_calibration(
        GOLDEN, [sonnet_med(), opus_high()], approve=approve, settings=cfg, replay_fn=fake)

    assert order == ["approve:0"]
    assert report is not None
    assert sorted(fake.calls) == sorted(
        (g.ticket_id, c.model, c.effort) for g in GOLDEN for c in (sonnet_med(), opus_high()))


# --- the spend cap ----------------------------------------------------------

def test_the_spend_cap_stops_before_the_next_replay_that_would_pass_it(
        cfg: Settings) -> None:
    fake = FakeReplay(cost=1.0)
    report = calibrate.run_calibration(
        GOLDEN, [sonnet_med(), calibrate.Candidate(models.SONNET, "low")],
        approve=lambda est: True, settings=cfg, replay_fn=fake, cap_usd=2.5)

    assert report is not None
    assert len(fake.calls) == 2           # a third $1 replay would pass $2.50
    assert report.spent_usd == pytest.approx(2.0)
    assert report.spent_usd <= report.cap_usd == 2.5
    assert report.skipped == 4
    assert "cap" in report.stopped.lower() and "$2.50" in report.stopped


def test_the_cap_counts_what_replays_really_cost(cfg: Settings) -> None:
    # The first replay costs far more than its $1 estimate: nothing more runs.
    fake = FakeReplay(cost=4.0)
    report = calibrate.run_calibration(
        GOLDEN, [sonnet_med()], approve=lambda est: True, settings=cfg,
        replay_fn=fake, cap_usd=4.5)
    assert report is not None
    assert len(fake.calls) == 1
    assert report.skipped == 2 and report.stopped


def test_the_cap_defaults_to_config(cfg: Settings) -> None:
    cfg.calibration_spend_cap_usd = 1.5
    fake = FakeReplay(cost=1.0)
    report = calibrate.run_calibration(
        GOLDEN, [sonnet_med()], approve=lambda est: True, settings=cfg, replay_fn=fake)
    assert report is not None and report.cap_usd == 1.5
    assert len(fake.calls) == 1


def test_a_cap_that_is_not_positive_is_refused(cfg: Settings) -> None:
    with pytest.raises(ValueError, match="cap"):
        calibrate.run_calibration(GOLDEN, [sonnet_med()], approve=lambda est: True,
                                  settings=cfg, replay_fn=FakeReplay(), cap_usd=0)


# --- the report -------------------------------------------------------------

def test_the_report_has_one_row_per_candidate(cfg: Settings) -> None:
    fake = FakeReplay({
        (101, models.SONNET, "medium"): {"cost": 0.5, "turns": 10},
        (102, models.SONNET, "medium"): {"passed": False, "cost": 0.7, "turns": 20},
        (103, models.SONNET, "medium"): {"verdict": review.CHANGES_REQUESTED,
                                         "cost": 0.8, "turns": 30},
        (101, models.OPUS, "high"): {"cost": 2.0, "turns": 5},
        (102, models.OPUS, "high"): {"cost": 2.0, "turns": 7},
        (103, models.OPUS, "high"): {"cost": 2.0, "turns": 9},
    })
    report = calibrate.run_calibration(
        GOLDEN, [sonnet_med(), opus_high()], approve=lambda est: True,
        settings=cfg, replay_fn=fake)
    assert report is not None

    rows = {(r.model, r.effort): r for r in report.candidates}
    assert len(rows) == 2
    sonnet = rows[(models.SONNET, "medium")]
    assert sonnet.replays == 3 and sonnet.gate_passed == 2
    assert sonnet.pass_rate == pytest.approx(2 / 3)
    assert sonnet.verdicts == {"approve": 1, "changes_requested": 1, "none": 1}
    assert sonnet.total_cost_usd == pytest.approx(2.0)
    assert sonnet.mean_turns == pytest.approx(20.0)
    opus = rows[(models.OPUS, "high")]
    assert opus.pass_rate == 1.0 and opus.verdicts["approve"] == 3
    assert opus.total_cost_usd == pytest.approx(6.0) and opus.mean_turns == pytest.approx(7.0)

    table = calibrate.format_table(report)
    for heading in ("Model", "Effort", "Gate pass", "Verdicts", "Cost", "Mean turns"):
        assert heading in table
    assert models.SONNET in table and "2/3" in table and "$2.00" in table


def test_a_replay_that_cannot_start_is_recorded_and_the_rest_still_run(
        cfg: Settings) -> None:
    calls: list[int] = []

    def replay_fn(golden: calibrate.GoldenTicket, model: str, effort: str,
                  **kw: Any) -> calibrate.ReplayResult:
        calls.append(golden.ticket_id)
        if golden.ticket_id == 102:
            raise calibrate.CalibrationError("golden ticket #102 is not in the tracker")
        return _result(golden, model, effort)

    report = calibrate.run_calibration(GOLDEN, [sonnet_med()], approve=lambda est: True,
                                       settings=cfg, replay_fn=replay_fn)
    assert report is not None and calls == [101, 102, 103]
    row = report.candidates[0]
    assert row.replays == 3 and row.gate_passed == 2 and row.errors == 1
    assert any("#102" in (r.get("error") or "") for r in report.replays)


def test_reports_are_saved_and_listed_newest_first(cfg: Settings) -> None:
    first = calibrate.run_calibration(GOLDEN[:1], [sonnet_med()], approve=lambda e: True,
                                      settings=cfg, replay_fn=FakeReplay())
    second = calibrate.run_calibration(GOLDEN[:1], [opus_high()], approve=lambda e: True,
                                       settings=cfg, replay_fn=FakeReplay())
    assert first is not None and second is not None
    saved = calibrate.list_reports(cfg)
    assert [r["id"] for r in saved] == [second.id, first.id]
    assert saved[0]["candidates"][0]["model"] == models.OPUS
    assert (Path(cfg.data_dir) / "calibration").is_dir()


def test_two_reports_in_one_clock_tick_are_both_kept(
    cfg: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class StoppedClock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> StoppedClock:
            return cls(2026, 1, 1, 12, 0, 0)

    monkeypatch.setattr(calibrate, "datetime", StoppedClock)
    first = calibrate.run_calibration(GOLDEN[:1], [sonnet_med()], approve=lambda e: True,
                                      settings=cfg, replay_fn=FakeReplay())
    second = calibrate.run_calibration(GOLDEN[:1], [opus_high()], approve=lambda e: True,
                                       settings=cfg, replay_fn=FakeReplay())
    assert first is not None and second is not None
    assert [r["id"] for r in calibrate.list_reports(cfg)] == [second.id, first.id]


def test_an_unreadable_report_file_is_skipped(cfg: Settings) -> None:
    calibrate.run_calibration(GOLDEN[:1], [sonnet_med()], approve=lambda e: True,
                              settings=cfg, replay_fn=FakeReplay())
    (Path(cfg.data_dir) / "calibration" / "calibration-broken.json").write_text(
        "{not json", encoding="utf-8")
    assert len(calibrate.list_reports(cfg)) == 1


# --- the CLI ----------------------------------------------------------------

@pytest.fixture
def env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in list(os.environ):
        if key.startswith("ENG_CREW_") and key.endswith(("_MODEL", "_PROVIDER")):
            monkeypatch.delenv(key, raising=False)
    for key in ("ENG_CREW_STACK", "ENG_CREW_DATA_DIR", "ENG_CREW_CALIBRATION_GOLDEN_SET",
                "ENG_CREW_CALIBRATION_SPEND_CAP_USD",
                "ENG_CREW_CALIBRATION_REPLAY_ESTIMATE_USD"):
        monkeypatch.delenv(key, raising=False)
    path = tmp_path / ".env"
    path.write_text(
        "ENG_CREW_STACK=quality\nANTHROPIC_API_KEY=sk-test\n"
        f"ENG_CREW_DATA_DIR={(tmp_path / 'data').as_posix()}\n"
        "ENG_CREW_CALIBRATION_GOLDEN_SET=101@abc1234,102@abc1235\n"
        "ENG_CREW_CALIBRATION_REPLAY_ESTIMATE_USD=1.0\n"
        "ENG_CREW_CALIBRATION_SPEND_CAP_USD=50\n",
        encoding="utf-8")
    return path


def _cli(args: list[str], env_file: Path, input: str | None = None) -> Any:
    from eng_crew.cli import app

    return CliRunner().invoke(app, ["calibrate", *args, "--env", str(env_file)],
                              input=input)


def test_bare_calibrate_lists_the_models_and_reports_newer_ones(
        env_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    newer = "claude-opus-6"

    class Client:
        def __init__(self) -> None:
            self.models = self

        def list(self, **kw: Any) -> list[SimpleNamespace]:
            return [SimpleNamespace(id=i, display_name=i, created_at=None)
                    for i in (models.OPUS, models.SONNET, models.HAIKU, newer)]

    monkeypatch.setattr(calibrate, "_anthropic_client", lambda api_key: Client())
    from eng_crew.cli import app

    result = CliRunner().invoke(app, ["calibrate", "--env", str(env_file)])
    assert result.exit_code == 0, result.output
    assert models.OPUS in result.output
    assert newer in result.output and "newer" in result.output


def test_cli_run_shows_the_estimate_and_a_no_runs_nothing(
        env_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeReplay()
    monkeypatch.setattr(calibrate, "replay", fake)
    result = _cli(["run", "--candidate", f"{models.SONNET}@medium"], env_file, input="n\n")
    assert "Estimated cost" in result.output and "$2.00" in result.output
    assert fake.calls == []
    assert "Nothing was replayed" in result.output
    assert not (env_file.parent / "data" / "calibration").exists() or not list(
        (env_file.parent / "data" / "calibration").glob("*.json"))


def test_cli_run_after_yes_prints_the_table_and_saves_the_report(
        env_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeReplay()
    monkeypatch.setattr(calibrate, "replay", fake)
    result = _cli(["run", "--candidate", f"{models.SONNET}@medium",
                   "--candidate", f"{models.OPUS}@high"], env_file, input="y\n")
    assert result.exit_code == 0, result.output
    assert len(fake.calls) == 4
    for heading in ("Gate pass", "Verdicts", "Cost", "Mean turns"):
        assert heading in result.output
    saved = list((env_file.parent / "data" / "calibration").glob("*.json"))
    assert len(saved) == 1
    assert len(json.loads(saved[0].read_text(encoding="utf-8"))["candidates"]) == 2


def test_cli_cap_flag_overrides_config(env_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeReplay(cost=1.0)
    monkeypatch.setattr(calibrate, "replay", fake)
    result = _cli(["run", "--candidate", f"{models.SONNET}@medium", "--cap", "1.5",
                   "--yes"], env_file)
    assert result.exit_code == 0, result.output
    assert len(fake.calls) == 1
    assert "cap" in result.output.lower()


def test_cli_run_never_changes_the_stack_or_env(
        env_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(calibrate, "replay", FakeReplay())
    before_env = env_file.read_bytes()
    before_stack = stacks.get_active_stack()
    before_overrides = stacks.get_custom_overrides()
    before_quality = {r: dict(c) for r, c in stacks.STACKS["quality"].items()
                      if isinstance(c, dict)}

    result = _cli(["run", "--candidate", f"{models.OPUS}@high", "--yes"], env_file)

    assert result.exit_code == 0, result.output
    assert env_file.read_bytes() == before_env
    assert stacks.get_active_stack() == before_stack
    assert stacks.get_custom_overrides() == before_overrides
    assert {r: dict(c) for r, c in stacks.STACKS["quality"].items()
            if isinstance(c, dict)} == before_quality


# --- the dashboard ----------------------------------------------------------

@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from eng_crew import tracker

    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "dash.db")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    tracker.close_connection()
    tracker._init_db()
    from eng_crew.dashboard.app import app

    with TestClient(app) as c:
        yield c
    tracker.close_connection()


def test_the_dashboard_says_when_there_is_no_report(client: Any) -> None:
    resp = client.get("/api/calibration/reports")
    assert resp.status_code == 200
    assert resp.json() == {"reports": []}


def test_the_dashboard_lists_reports_newest_first_one_row_per_candidate(
        client: Any, tmp_path: Path) -> None:
    cfg = Settings(data_dir=tmp_path, calibration_replay_estimate_usd=1.0)
    older = calibrate.run_calibration(GOLDEN, [sonnet_med()], approve=lambda e: True,
                                      settings=cfg, replay_fn=FakeReplay())
    newer = calibrate.run_calibration(GOLDEN, [sonnet_med(), opus_high()],
                                      approve=lambda e: True, settings=cfg,
                                      replay_fn=FakeReplay())
    assert older is not None and newer is not None

    body = client.get("/api/calibration/reports").json()
    assert [r["id"] for r in body["reports"]] == [newer.id, older.id]
    rows = body["reports"][0]["candidates"]
    assert len(rows) == 2
    for row in rows:
        for key in ("model", "effort", "pass_rate", "verdicts", "total_cost_usd",
                    "mean_turns"):
            assert key in row


def test_the_dashboard_calibration_api_is_read_only() -> None:
    pytest.importorskip("fastapi")
    from eng_crew.dashboard.app import app

    methods = {
        method.upper()
        for path, ops in app.openapi()["paths"].items()
        if path.startswith("/api/calibration")
        for method in ops
    }
    assert methods == {"GET"}
