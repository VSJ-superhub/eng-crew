"""One build of a ticket at a time.

Ticket 100794 got two concurrent runs (100349 and 100350, 2026-11-02): one
surface claimed it and started a build, then `eng-crew ticket 100794` from the
CLI found it in_progress, kept it there and started another. Both raced in their
own worktrees. A ticket that already has a run in status `running` must not be
built again — on any surface — and the refusal names that run. Once the run has
finished, completed or failed, the ticket builds exactly as before.
"""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from eng_crew import autopilot, dispatch, notify, tickets, tracker
from eng_crew.config import Settings


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "single_build.db")
    tracker.close_connection()
    tracker._init_db()
    notify.forget_posted()
    yield tmp_path
    tracker.close_connection()
    notify.forget_posted()


@pytest.fixture(autouse=True)
def no_posts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing in this suite may reach a real Discord webhook."""

    class Reply:
        status_code = 204
        text = ""

    monkeypatch.setattr("eng_crew.notify.httpx.post", lambda *a, **k: Reply())


@pytest.fixture
def project(tmp_path: Path) -> str:
    root = tmp_path / "proj"
    root.mkdir()
    tracker.ensure_project(str(root))
    return str(root)


@pytest.fixture
def launched(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Capture every `eng-crew ticket` build subprocess instead of starting it.

    Anything else (git, say) still runs: only the build launch is faked.
    """
    import subprocess

    real_popen = subprocess.Popen
    calls: list[list[str]] = []

    class FakeBuild:
        pid = 4242

        def poll(self) -> None:
            return None

    def popen(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        parts = [str(part) for part in cmd] if isinstance(cmd, (list, tuple)) else []
        if "eng_crew" in parts and "ticket" in parts:
            calls.append(parts)
            return FakeBuild()
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen)
    return calls


@pytest.fixture
def pipeline(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The build itself, stubbed: records each run it was handed and lands it."""
    from eng_crew import run as run_mod

    seen: list[int] = []

    def fake_pipeline(*, run_id: int, **_: Any) -> dict[str, Any]:
        seen.append(run_id)
        tracker.finish_run(run_id, status="completed")
        return {}

    monkeypatch.setattr(run_mod, "run_pipeline", fake_pipeline)
    monkeypatch.setattr(run_mod, "_review_ticket", lambda *a, **k: None)
    return seen


def cfg(**kw: Any) -> Settings:
    kw.setdefault("discord_webhook_url", "")
    return Settings(**kw)


def _ticket(project: str, status: str = tickets.READY) -> int:
    ticket_id = tracker.add_backlog_item(
        title="Build a thing", description="the details", project_path=project,
        claude_md_path="", acceptance_criteria="- it works", created_by="tester",
    )
    if status != tickets.BACKLOG:
        tracker.set_ticket_status(ticket_id, tickets.BACKLOG, status, "tester", "setup")
    return ticket_id


def _running_run(ticket_id: int) -> int:
    """A run of this ticket that is still building (a new run row is `running`)."""
    ticket = tracker.get_backlog_item(ticket_id)
    assert ticket is not None
    run_id = tracker.create_run(tickets.task_text(ticket), ticket["project_path"],
                                ticket_id=ticket_id)
    run = tracker.get_run_detail(run_id)
    assert run is not None and run["status"] == "running"
    return run_id


def _status_of(ticket_id: int) -> str:
    return str((tracker.get_backlog_item(ticket_id) or {}).get("status") or "")


def _run_ids(ticket_id: int) -> list[int]:
    return [int(r["id"]) for r in tracker.get_ticket_runs(ticket_id)]


def _cli(ticket_id: int, monkeypatch: pytest.MonkeyPatch) -> Any:
    from typer.testing import CliRunner

    import eng_crew.cli as cli

    monkeypatch.setattr(cli, "load_settings", lambda *a, **k: cfg())
    return CliRunner().invoke(cli.app, ["ticket", str(ticket_id), "--no-approval"])


# ── Criterion 1 + 2: refused, naming the running run, on every surface ─────────

def test_the_cli_refuses_a_ticket_that_is_already_being_built(
    db: Path, project: str, pipeline: list[int], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The 100794 race: the ticket is in_progress and its run is running."""
    ticket_id = _ticket(project, tickets.IN_PROGRESS)
    running = _running_run(ticket_id)

    result = _cli(ticket_id, monkeypatch)

    assert result.exit_code == 1
    assert f"run {running}" in result.output
    assert pipeline == [], "a second build (and its worktree) was started"
    assert _run_ids(ticket_id) == [running], "a second run row was created"
    assert _status_of(ticket_id) == tickets.IN_PROGRESS


def test_the_dashboard_refuses_a_ticket_that_is_already_being_built(
    db: Path, project: str, launched: list[list[str]],
) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from eng_crew.dashboard.app import app

    ticket_id = _ticket(project)
    running = _running_run(ticket_id)

    with TestClient(app) as client:
        resp = client.post(f"/api/tickets/{ticket_id}/run")

    assert resp.status_code == 409
    assert f"run {running}" in resp.json()["error"]
    assert launched == [], "a second build was launched"
    assert _run_ids(ticket_id) == [running]
    assert _status_of(ticket_id) == tickets.READY


def test_discord_build_refuses_a_ticket_that_is_already_being_built(
    db: Path, project: str, launched: list[list[str]],
) -> None:
    discord_bot = pytest.importorskip(
        "eng_crew.discord_bot",
        reason="discord.py not installed (optional [discord] extra)",
    )
    ticket_id = _ticket(project)
    running = _running_run(ticket_id)

    reply = discord_bot.build_reply(ticket_id, "alway", cfg())

    assert f"run {running}" in reply
    assert launched == [], "a second build was launched"
    assert _run_ids(ticket_id) == [running]
    assert _status_of(ticket_id) == tickets.READY


def test_the_dispatch_launcher_refuses_a_ticket_that_is_already_being_built(
    db: Path, project: str, launched: list[list[str]],
) -> None:
    """MCP `run_task` claims and launches through `_claim_and_launch`, the
    launcher `build_ticket` shares; the build it launches is `eng-crew ticket`,
    which the CLI test above covers. Neither may start a second build."""
    ticket_id = _ticket(project)
    running = _running_run(ticket_id)

    result = dispatch._claim_and_launch(ticket_id, project, "user", settings=cfg())

    assert not result.started
    assert f"run {running}" in result.detail
    assert launched == [], "a second build was launched"
    assert _status_of(ticket_id) == tickets.READY


def test_a_queue_pull_refuses_a_ticket_that_is_already_being_built(
    db: Path, project: str, launched: list[list[str]],
) -> None:
    autopilot.set_enabled(project, True, settings=cfg())
    ticket_id = _ticket(project)
    running = _running_run(ticket_id)

    result = autopilot.pull(project, settings=cfg())

    assert not result.started
    assert f"run {running}" in result.detail
    assert launched == [], "a second build was launched"
    assert _run_ids(ticket_id) == [running]
    # The ticket is being built — that is not a failure to switch off over.
    assert autopilot.enabled(project) is True


# ── Criterion 3: once the run has finished, the ticket builds as before ────────

@pytest.mark.parametrize("finished", ["completed", "failed"])
def test_the_cli_builds_again_once_the_previous_run_has_finished(
    db: Path, project: str, pipeline: list[int], monkeypatch: pytest.MonkeyPatch,
    finished: str,
) -> None:
    ticket_id = _ticket(project)
    previous = _running_run(ticket_id)

    refused = _cli(ticket_id, monkeypatch)
    assert refused.exit_code == 1 and f"run {previous}" in refused.output
    assert pipeline == []

    tracker.finish_run(previous, status=finished)
    rebuilt = _cli(ticket_id, monkeypatch)

    assert rebuilt.exit_code == 0, rebuilt.output
    assert len(pipeline) == 1 and pipeline[0] != previous
    assert _run_ids(ticket_id) == [previous, pipeline[0]]


@pytest.mark.parametrize(
    "finished, status", [("completed", tickets.READY), ("failed", tickets.REJECTED)]
)
def test_discord_build_builds_again_once_the_previous_run_has_finished(
    db: Path, project: str, launched: list[list[str]], finished: str, status: str,
) -> None:
    discord_bot = pytest.importorskip(
        "eng_crew.discord_bot",
        reason="discord.py not installed (optional [discord] extra)",
    )
    ticket_id = _ticket(project, status)
    previous = _running_run(ticket_id)

    assert f"run {previous}" in discord_bot.build_reply(ticket_id, "alway", cfg())
    assert launched == []

    tracker.finish_run(previous, status=finished)
    reply = discord_bot.build_reply(ticket_id, "alway", cfg())

    assert "Building ticket" in reply, reply
    assert len(launched) == 1 and str(ticket_id) in launched[0]
    assert _status_of(ticket_id) == tickets.IN_PROGRESS


def test_the_dashboard_builds_again_once_the_previous_run_has_finished(
    db: Path, project: str, launched: list[list[str]],
) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from eng_crew.dashboard.app import app

    ticket_id = _ticket(project)
    previous = _running_run(ticket_id)

    with TestClient(app) as client:
        refused = client.post(f"/api/tickets/{ticket_id}/run")
        assert refused.status_code == 409 and f"run {previous}" in refused.json()["error"]

        tracker.finish_run(previous, status="failed")
        resp = client.post(f"/api/tickets/{ticket_id}/run")

    assert resp.status_code == 200, resp.json()
    assert len(launched) == 1
    assert _status_of(ticket_id) == tickets.IN_PROGRESS
