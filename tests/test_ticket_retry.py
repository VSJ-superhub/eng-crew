"""Putting a rejected ticket back in the queue looks at why it failed first.

A rejected ticket used to go back to `ready` on anybody's word, and the next
build repeated the last one: the same red phase that showed the ticket needed
no code change, the same failure a third time, or work a person had already
turned down. `eng_crew.retry` is the one check every surface runs before it
moves the ticket — Discord's `/retry` and `eng-crew retry` alike — and `force`
is the person's override, recorded on the ticket.
"""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from eng_crew import notify, retry, tickets, tracker
from eng_crew.config import Settings
from eng_crew.providers.base import LLMResult

RED = ("Wrote tests for the criteria.\n\n"
       "[RED] FAILED (red phase) — new tests pass without the change")
PYTEST = "Implemented it.\n\n[VERIFICATION FAILED] FAILED (pytest)"
BUILD = "Implemented it.\n\n[VERIFICATION FAILED] FAILED (npm run build)"


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "retry.db")
    tracker.close_connection()
    tracker._init_db()
    notify.forget_posted()
    yield tmp_path
    tracker.close_connection()
    notify.forget_posted()


@pytest.fixture
def cfg(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path, wip_limit=3, ticket_budget_usd=20.0,
                    ticket_review_enabled=False, triage_enabled=False)


@pytest.fixture
def project(tmp_path: Path) -> str:
    root = tmp_path / "proj"
    root.mkdir()
    return str(root)


@pytest.fixture
def launched(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake_popen(cmd: list[str], **kw: Any) -> object:
        calls.append([str(part) for part in cmd])
        return object()

    monkeypatch.setattr("eng_crew.dispatch.subprocess.Popen", fake_popen)
    return calls


def _ticket(project: str, title: str = "Add a logout button") -> int:
    return tracker.add_backlog_item(
        title=title, description=title, project_path=project, claude_md_path="",
        priority=50, acceptance_criteria="- a user can log out", created_by="planner",
    )


def failed_run(ticket_id: int, project: str, summary: str, *, cost: float = 0.0,
               actor: str = "queue", status: str = "failed") -> int:
    """One build of the ticket that ended `status`, settled the way run.py does."""
    current = str((tracker.get_backlog_item(ticket_id) or {}).get("status")
                  or tickets.BACKLOG)
    tracker.set_ticket_status(ticket_id, current, tickets.IN_PROGRESS, actor, "build started")
    run_id = tracker.create_run("build it", project, ticket_id=ticket_id)
    if cost:
        tracker.log_event(run_id, 0, "single_agent", LLMResult(text="", cost_usd=cost))
    tracker.finish_run(run_id, status=status, final_summary=summary)
    tracker.set_ticket_status(ticket_id, tickets.IN_PROGRESS, tickets.REJECTED, actor,
                              f"run {run_id} finished as {status}")
    return run_id


def _status(ticket_id: int) -> str:
    return str((tracker.get_backlog_item(ticket_id) or {}).get("status") or "")


def _notes(ticket_id: int) -> list[dict[str, Any]]:
    return tickets.events(ticket_id)


# ── The check: cause, spend, budget ─────────────────────────────────────────

def test_the_check_reads_the_last_failure_its_spend_and_its_budget(db: Path, cfg: Settings,
        project: str) -> None:
    ticket_id = _ticket(project)
    # The build was started from Discord, so the run settled in a person's name.
    # That is still a failed run, not a person turning the work down.
    run_id = failed_run(ticket_id, project, PYTEST, cost=3.0, actor="alway")

    check = retry.check(ticket_id, cfg)

    assert check.error == ""
    assert check.refusals == []
    assert f"run {run_id}" in check.cause
    assert "[VERIFICATION FAILED] FAILED (pytest)" in check.cause
    assert check.spent_usd == pytest.approx(3.0)
    assert check.budget_usd == pytest.approx(20.0)
    assert check.warning == ""
    # A check moves nothing.
    assert _status(ticket_id) == tickets.REJECTED


def test_only_a_rejected_ticket_can_be_retried(db: Path, cfg: Settings, project: str) -> None:
    ticket_id = _ticket(project)
    outcome = retry.retry(ticket_id, "alway", force=True, settings=cfg)
    assert not outcome.ok
    assert "rejected" in outcome.detail
    assert _status(ticket_id) == tickets.BACKLOG
    assert not retry.retry(99999, "alway", settings=cfg).ok


# ── The three refusals ──────────────────────────────────────────────────────

def test_it_refuses_when_the_red_phase_showed_no_code_change_is_needed(db: Path, cfg: Settings,
        project: str) -> None:
    ticket_id = _ticket(project)
    failed_run(ticket_id, project, RED)

    outcome = retry.retry(ticket_id, "alway", settings=cfg)

    assert not outcome.ok
    assert [kind for kind, _ in outcome.check.refusals] == [retry.NO_CODE_CHANGE]
    assert "pass without the change" in outcome.detail
    assert _status(ticket_id) == tickets.REJECTED


def test_it_refuses_a_ticket_that_failed_the_same_way_twice_in_a_row(db: Path, cfg: Settings,
        project: str) -> None:
    ticket_id = _ticket(project)
    failed_run(ticket_id, project, PYTEST)
    tracker.set_ticket_status(ticket_id, tickets.REJECTED, tickets.READY, "alway", "retry")
    failed_run(ticket_id, project, PYTEST)

    outcome = retry.retry(ticket_id, "alway", settings=cfg)

    assert not outcome.ok
    assert [kind for kind, _ in outcome.check.refusals] == [retry.SAME_FAILURE_TWICE]
    assert "twice" in outcome.detail
    assert _status(ticket_id) == tickets.REJECTED


def test_two_different_failures_in_a_row_are_not_the_same_way(
        db: Path, cfg: Settings, project: str) -> None:
    ticket_id = _ticket(project)
    failed_run(ticket_id, project, BUILD)
    tracker.set_ticket_status(ticket_id, tickets.REJECTED, tickets.READY, "alway", "retry")
    failed_run(ticket_id, project, PYTEST)

    assert retry.check(ticket_id, cfg).refusals == []


def test_it_refuses_a_ticket_a_person_rejected(db: Path, cfg: Settings, project: str) -> None:
    ticket_id = _ticket(project)
    tracker.set_ticket_status(ticket_id, tickets.BACKLOG, tickets.IN_REVIEW, "queue", "landed")
    tracker.set_ticket_status(ticket_id, tickets.IN_REVIEW, tickets.REJECTED, "alway",
                              "not what I asked for")

    outcome = retry.retry(ticket_id, "someone-else", settings=cfg)

    assert not outcome.ok
    assert [kind for kind, _ in outcome.check.refusals] == [retry.REJECTED_BY_PERSON]
    assert "alway" in outcome.detail
    assert "alway" in outcome.check.cause and "not what I asked for" in outcome.check.cause
    assert _status(ticket_id) == tickets.REJECTED


# ── The override ────────────────────────────────────────────────────────────

def test_force_overrides_a_refusal_and_the_override_is_recorded(db: Path, cfg: Settings,
        project: str) -> None:
    ticket_id = _ticket(project)
    failed_run(ticket_id, project, RED)

    outcome = retry.retry(ticket_id, "alway", force=True, settings=cfg)

    assert outcome.ok and outcome.forced
    assert _status(ticket_id) == tickets.READY
    forced = [e for e in _notes(ticket_id)
              if (e.get("note") or "").startswith(retry.NOTE_PREFIX) and "forced" in e["note"]]
    assert forced, "the override must be in the ticket's history"
    assert forced[0]["actor"] == "alway"
    assert "pass without the change" in forced[0]["note"]


def test_eng_crew_itself_cannot_force_a_retry(db: Path, cfg: Settings, project: str) -> None:
    ticket_id = _ticket(project)
    failed_run(ticket_id, project, RED)
    outcome = retry.retry(ticket_id, "autopilot", force=True, settings=cfg)
    assert not outcome.ok
    assert _status(ticket_id) == tickets.REJECTED


def test_a_retry_with_nothing_against_it_needs_no_force_and_records_no_override(
        db: Path, cfg: Settings, project: str) -> None:
    ticket_id = _ticket(project)
    failed_run(ticket_id, project, PYTEST)

    outcome = retry.retry(ticket_id, "alway", settings=cfg)

    assert outcome.ok and not outcome.forced
    assert _status(ticket_id) == tickets.READY
    assert not any("forced" in (e.get("note") or "") for e in _notes(ticket_id))


# ── The budget warning ──────────────────────────────────────────────────────

def test_it_warns_when_less_than_a_quarter_of_the_budget_is_left(db: Path, cfg: Settings,
        project: str) -> None:
    ticket_id = _ticket(project)
    failed_run(ticket_id, project, PYTEST, cost=16.0)

    check = retry.check(ticket_id, cfg)

    assert check.remaining_usd == pytest.approx(4.0)
    assert check.warning
    assert f"eng-crew budget {ticket_id}" in check.warning
    # A warning, not a refusal.
    assert check.refusals == []


def test_a_quarter_or_more_left_is_no_warning(db: Path, cfg: Settings, project: str) -> None:
    ticket_id = _ticket(project)
    failed_run(ticket_id, project, PYTEST, cost=15.0)
    assert retry.check(ticket_id, cfg).warning == ""


# ── build:true ──────────────────────────────────────────────────────────────

def test_build_starts_the_build_at_once(db: Path, cfg: Settings, project: str,
        launched: list[list[str]]) -> None:
    ticket_id = _ticket(project)
    failed_run(ticket_id, project, PYTEST)

    outcome = retry.retry(ticket_id, "alway", build=True, settings=cfg)

    assert outcome.ok and outcome.build is not None and outcome.build.started
    assert _status(ticket_id) == tickets.IN_PROGRESS
    assert len(launched) == 1


def test_without_build_the_ticket_waits_in_ready(db: Path, cfg: Settings, project: str,
        launched: list[list[str]]) -> None:
    ticket_id = _ticket(project)
    failed_run(ticket_id, project, PYTEST)

    outcome = retry.retry(ticket_id, "alway", settings=cfg)

    assert outcome.ok and outcome.build is None
    assert _status(ticket_id) == tickets.READY
    assert launched == []


def test_build_respects_the_wip_limit(db: Path, project: str, launched: list[list[str]],
        tmp_path: Path) -> None:
    cfg = Settings(data_dir=tmp_path, wip_limit=1, ticket_review_enabled=False,
                   triage_enabled=False)
    busy = _ticket(project, "Something else")
    tracker.set_ticket_status(busy, tickets.BACKLOG, tickets.IN_PROGRESS, "queue", "x")
    ticket_id = _ticket(project)
    failed_run(ticket_id, project, PYTEST)

    outcome = retry.retry(ticket_id, "alway", build=True, settings=cfg)

    assert outcome.ok and outcome.build is not None and not outcome.build.started
    assert "WIP limit" in outcome.build.detail
    assert _status(ticket_id) == tickets.READY
    assert launched == []


# ── The CLI uses the same rules ─────────────────────────────────────────────

def test_the_cli_refuses_and_forces_by_the_same_rules(db: Path, project: str) -> None:
    from typer.testing import CliRunner

    from eng_crew.cli import app

    ticket_id = _ticket(project)
    failed_run(ticket_id, project, RED)

    refused = CliRunner().invoke(app, ["retry", str(ticket_id)])
    assert refused.exit_code == 1
    # Rich wraps at the terminal width; the words are what matter.
    assert "pass without the change" in " ".join(refused.output.split())
    assert _status(ticket_id) == tickets.REJECTED

    forced = CliRunner().invoke(app, ["retry", str(ticket_id), "--force"])
    assert forced.exit_code == 0, forced.output
    assert _status(ticket_id) == tickets.READY
    assert any("forced" in (e.get("note") or "") for e in _notes(ticket_id))


def test_the_cli_goes_through_the_one_shared_function(db: Path, project: str,
        monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from eng_crew.cli import app

    seen: list[tuple[Any, ...]] = []
    real = retry.retry

    def spy(ticket_id: int, actor: str, **kw: Any) -> retry.Outcome:
        seen.append((ticket_id, actor, kw.get("force"), kw.get("build")))
        return real(ticket_id, actor, **kw)

    monkeypatch.setattr(retry, "retry", spy)
    ticket_id = _ticket(project)
    failed_run(ticket_id, project, PYTEST)

    CliRunner().invoke(app, ["retry", str(ticket_id)])

    assert seen == [(ticket_id, "cli", False, False)]
