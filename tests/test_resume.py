"""A resumed run settles its run and its ticket, the same as a normal build.

`resume_run` used to call the pipeline with only the task text and the project
path. Run 100537 (a ticket a Claude usage limit paused) was resumed as run
100538 with no ticket: it passed the gate, the ticket stayed `ready`, no review
started and the original run stayed paused. These tests pin the other behaviour
down. No model is called: the graph is a stub and so is the reviewer.
"""
from __future__ import annotations

import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from eng_crew import (
    autopilot,
    mcp_server,
    notify,
    pipeline,
    retro,
    tickets,
    tracker,
    usage_limit,
)
from eng_crew import run as run_mod
from eng_crew.agents import base as agent_base
from eng_crew.config import Settings
from eng_crew.providers.base import LLMResult
from eng_crew.providers.claude_cli import CLIErrorResult

LIMIT = "You've hit your 5-hour limit · resets 12:50am (America/Chicago)"

Graph = Callable[[dict[str, Any]], dict[str, Any]]


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "resume.db")
    tracker.close_connection()
    tracker._init_db()
    notify.forget_posted()
    yield tmp_path
    tracker.close_connection()
    notify.forget_posted()


@pytest.fixture
def graph(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The stub graph. ``box["steps"]`` is consumed one build at a time."""
    box: dict[str, Any] = {"steps": [], "seen": []}

    class Stub:
        def invoke(self, state: dict[str, Any]) -> dict[str, Any]:
            box["seen"].append(dict(state))
            step: Graph = box["steps"].pop(0)
            return step(state)

    monkeypatch.setattr(pipeline, "_build_graph", lambda settings: Stub())
    return box


def cfg(**kw: Any) -> Settings:
    kw.setdefault("discord_webhook_url", "")
    kw.setdefault("ticket_review_enabled", False)
    kw.setdefault("wip_limit", 10)
    return Settings(**kw)


def hit_limit(state: dict[str, Any]) -> dict[str, Any]:
    """Half the work, then the usage limit."""
    (Path(state["project_path"]) / "half.py").write_text("x = 1\n", encoding="utf-8")
    raise CLIErrorResult(LIMIT)


def finish(state: dict[str, Any]) -> dict[str, Any]:
    (Path(state["project_path"]) / "rest.py").write_text("y = 2\n", encoding="utf-8")
    tracker.log_event(state["run_id"], 0, "engineer", LLMResult(
        text="done", input_tokens=10, output_tokens=10, cost_usd=0.75,
        provider="claude_cli", model="claude-sonnet-5-6",
    ))
    return {**state, "final_summary": "done", "verification_passed": True}


def fail_gate(state: dict[str, Any]) -> dict[str, Any]:
    return {**state, "final_summary": "tests failed", "verification_passed": False}


def explode(state: dict[str, Any]) -> dict[str, Any]:
    raise RuntimeError("the agent crashed")


def _git(*args: str, cwd: str | Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)


def _repo(tmp_path: Path) -> str:
    root = tmp_path / "repo"
    root.mkdir()
    _git("init", "-q", "-b", "main", cwd=root)
    _git("config", "user.email", "t@example.com", cwd=root)
    _git("config", "user.name", "Test", cwd=root)
    (root / "app.py").write_text("print('v1')\n", encoding="utf-8")
    _git("add", "app.py", cwd=root)
    _git("commit", "-qm", "init", cwd=root)
    tracker.ensure_project(str(root))
    return str(root)


def _folder(tmp_path: Path) -> str:
    """A project that is not a repository, for a test that stubs subprocesses."""
    root = tmp_path / "plain"
    root.mkdir(exist_ok=True)
    tracker.ensure_project(str(root))
    return str(root)


def _ticket(project: str, title: str = "Do a thing") -> int:
    ticket_id = tracker.add_backlog_item(
        title=title, description=title, project_path=project, claude_md_path="",
        priority=50, acceptance_criteria="- it works", created_by="planner",
    )
    tracker.set_ticket_status(ticket_id, tickets.BACKLOG, tickets.READY, "tester", "setup")
    return ticket_id


def _set_status(ticket_id: int, status: str) -> None:
    tracker.set_ticket_status(ticket_id, _status(ticket_id), status, "tester", "setup")


def _status(ticket_id: int) -> str:
    return str((tracker.get_backlog_item(ticket_id) or {}).get("status") or "")


def _run(run_id: int | None) -> dict[str, Any]:
    assert run_id is not None, "no run"
    run = tracker.get_run_detail(run_id)
    assert run is not None
    return dict(run)


def _run_count() -> int:
    return int(tracker._connect().execute("SELECT COUNT(*) FROM runs").fetchone()[0])


def _paused_ticket(project: str, graph: dict[str, Any]) -> tuple[int, int]:
    """A ticket whose build met a usage limit. Returns (ticket id, run id)."""
    ticket_id = _ticket(project)
    graph["steps"].append(hit_limit)
    run_mod.run_ticket(ticket_id, actor="tester", settings=cfg())
    paused = tracker.get_ticket_run(ticket_id)
    assert paused is not None and paused["status"] == usage_limit.RUN_STATUS
    assert _status(ticket_id) == tickets.READY
    return ticket_id, int(paused["id"])


def _paused_run_row(project: str, ticket_id: int | None = None) -> int:
    """A paused run recorded by hand, with no git behind it."""
    run_id = tracker.create_run("do it", project, ticket_id=ticket_id)
    tracker.finish_run(run_id, status=usage_limit.RUN_STATUS, final_summary="paused")
    return run_id


def _latest(ticket_id: int) -> dict[str, Any]:
    run = tracker.get_ticket_run(ticket_id)
    assert run is not None
    return dict(run)


# ── The worktree, the ticket and the money ────────────────────────────────────

def test_a_resume_continues_in_the_paused_runs_worktree_and_branch(
    db: Path, graph: dict[str, Any],
) -> None:
    _, run_id = _paused_ticket(_repo(db), graph)

    def check_and_finish(state: dict[str, Any]) -> dict[str, Any]:
        assert (Path(state["project_path"]) / "half.py").is_file(), "the work is gone"
        return finish(state)

    graph["steps"].append(check_and_finish)
    result = run_mod.resume_run(run_id, settings=cfg())

    assert result, result.detail
    first, second = graph["seen"]
    assert second["project_path"] == first["project_path"], "same worktree"
    assert second["git_branch"] == first["git_branch"], "same branch"


def test_the_resumed_work_is_linked_to_the_ticket_and_charged_to_it(
    db: Path, graph: dict[str, Any],
) -> None:
    ticket_id, run_id = _paused_ticket(_repo(db), graph)

    graph["steps"].append(finish)
    result = run_mod.resume_run(run_id, settings=cfg())

    assert result.run_id is not None and result.run_id != run_id
    assert _run(result.run_id)["ticket_id"] == ticket_id
    assert (tracker.get_backlog_item(ticket_id) or {}).get("run_id") == result.run_id
    assert tracker.ticket_spend(ticket_id) == pytest.approx(0.75)


def test_a_completed_resume_moves_the_ticket_to_review_and_clears_the_pause(
    db: Path, graph: dict[str, Any],
) -> None:
    ticket_id, run_id = _paused_ticket(_repo(db), graph)

    graph["steps"].append(finish)
    result = run_mod.resume_run(run_id, settings=cfg())

    original = _run(run_id)
    assert original["status"] == usage_limit.RESUMED_STATUS
    assert f"run {result.run_id}" in original["final_summary"]
    assert _run(result.run_id)["status"] == "completed"
    moves = [(e["from_status"], e["to_status"]) for e in tickets.events(ticket_id)
             if e["from_status"] != e["to_status"]]
    assert moves[-2:] == [(tickets.READY, tickets.IN_PROGRESS),
                          (tickets.IN_PROGRESS, tickets.IN_REVIEW)]
    # The paused run was not a build, resumed or not.
    facts = retro.history(ticket_id, cfg())
    assert facts is not None and facts["builds"] == 1


def test_an_approved_resume_is_reviewed_and_passes_qa_to_done(
    db: Path, graph: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    def approve(provider: str, model: str, prompt: str, **kwargs: Any) -> LLMResult:
        return LLMResult(text="APPROVE\nIt works.", input_tokens=1, output_tokens=1,
                         cost_usd=0.001, provider=provider, model=model)

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("ENG_CREW_TICKET_REVIEWER_PROVIDER", "anthropic")
    monkeypatch.setattr(agent_base, "call_llm", approve)
    ticket_id, run_id = _paused_ticket(_repo(db), graph)

    graph["steps"].append(finish)
    run_mod.resume_run(run_id, settings=cfg(ticket_review_enabled=True))

    assert _status(ticket_id) == tickets.DONE
    actors = {(e["actor"], e["to_status"]) for e in tickets.events(ticket_id)}
    assert ("reviewer", tickets.IN_QA) in actors
    assert ("qa", tickets.DONE) in actors


# ── Failures and a second limit ───────────────────────────────────────────────

def test_a_resumed_run_that_fails_the_gate_rejects_the_ticket(
    db: Path, graph: dict[str, Any],
) -> None:
    ticket_id, run_id = _paused_ticket(_repo(db), graph)

    graph["steps"].append(fail_gate)
    result = run_mod.resume_run(run_id, settings=cfg())

    assert _status(ticket_id) == tickets.REJECTED
    assert _latest(ticket_id)["status"] == "failed"
    assert _run(run_id)["status"] == usage_limit.RESUMED_STATUS
    assert "failed" in result.detail


def test_a_resumed_run_that_raises_is_recorded_as_failed(
    db: Path, graph: dict[str, Any],
) -> None:
    ticket_id, run_id = _paused_ticket(_repo(db), graph)

    graph["steps"].append(explode)
    result = run_mod.resume_run(run_id, settings=cfg())

    assert not result
    assert "the agent crashed" in result.detail
    assert _status(ticket_id) == tickets.REJECTED
    assert _latest(ticket_id)["status"] == "failed"


def test_a_resume_that_fails_before_the_agents_start_leaves_no_open_run(
    db: Path, graph: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticket_id, run_id = _paused_ticket(_repo(db), graph)

    def broken(settings: Any) -> Any:
        raise RuntimeError("no graph")

    monkeypatch.setattr(pipeline, "_build_graph", broken)
    result = run_mod.resume_run(run_id, settings=cfg())

    assert not result
    assert _status(ticket_id) == tickets.REJECTED
    assert _latest(ticket_id)["status"] == "failed", "the run still reads as running"


def test_a_second_limit_pauses_again_and_puts_the_ticket_back_to_ready(
    db: Path, graph: dict[str, Any],
) -> None:
    ticket_id, run_id = _paused_ticket(_repo(db), graph)

    graph["steps"].append(hit_limit)
    result = run_mod.resume_run(run_id, settings=cfg())

    assert "usage limit" in result.detail
    assert _status(ticket_id) == tickets.READY
    again = _latest(ticket_id)
    assert again["id"] != run_id and again["status"] == usage_limit.RUN_STATUS
    assert _run(run_id)["status"] == usage_limit.RESUMED_STATUS

    # And that second pause is resumable in the same worktree.
    graph["steps"].append(finish)
    assert run_mod.resume_run(int(again["id"]), settings=cfg())
    assert graph["seen"][2]["project_path"] == graph["seen"][0]["project_path"]
    assert _status(ticket_id) == tickets.IN_REVIEW


# ── Refusals start nothing ────────────────────────────────────────────────────

def _refused(run_id: int, settings: Settings | None = None) -> str:
    before = _run_count()
    original = _run(run_id)["status"]
    result = run_mod.resume_run(run_id, settings=settings or cfg())
    assert not result
    assert _run_count() == before, "a refused resume created a run"
    assert _run(run_id)["status"] == original
    return result.detail


def test_the_wip_limit_refuses_a_resume(db: Path, graph: dict[str, Any]) -> None:
    project = _folder(db)
    ticket_id = _ticket(project)
    run_id = _paused_run_row(project, ticket_id)
    _set_status(_ticket(project, "already in review"), tickets.IN_REVIEW)

    assert "WIP limit" in _refused(run_id, cfg(wip_limit=1))
    assert _status(ticket_id) == tickets.READY
    assert graph["seen"] == []


def test_a_spent_budget_refuses_a_resume(db: Path, graph: dict[str, Any]) -> None:
    project = _folder(db)
    ticket_id = _ticket(project)
    run_id = _paused_run_row(project, ticket_id)
    tracker.update_backlog_item(ticket_id, budget_usd=0)

    assert "budget" in _refused(run_id)
    assert _status(ticket_id) == tickets.READY
    assert graph["seen"] == []


@pytest.mark.parametrize("status,words", [
    (tickets.IN_PROGRESS, "already building"),
    (tickets.IN_REVIEW, "in review"),
    (tickets.DONE, "already done"),
    (tickets.SHIPPED, "already shipped"),
])
def test_a_ticket_that_is_building_or_finished_refuses_a_resume(
    db: Path, graph: dict[str, Any], status: str, words: str,
) -> None:
    project = _folder(db)
    ticket_id = _ticket(project)
    run_id = _paused_run_row(project, ticket_id)
    _set_status(ticket_id, status)

    assert words in _refused(run_id).lower()
    assert _status(ticket_id) == status
    assert graph["seen"] == []


def test_a_run_a_newer_run_replaced_cannot_be_resumed(
    db: Path, graph: dict[str, Any],
) -> None:
    project = _folder(db)
    ticket_id = _ticket(project)
    old = _paused_run_row(project, ticket_id)
    new = _paused_run_row(project, ticket_id)

    reason = _refused(old)

    assert f"run {new}" in reason and "replaced" in reason
    assert _status(ticket_id) == tickets.READY
    assert graph["seen"] == []


def test_an_unknown_run_is_refused_with_its_reason(db: Path) -> None:
    assert "not found" in run_mod.resume_run(999999, settings=cfg()).detail


# ── A run with no ticket ──────────────────────────────────────────────────────

def test_a_paused_run_with_no_ticket_continues_and_reads_completed(
    db: Path, graph: dict[str, Any],
) -> None:
    project = _repo(db)
    graph["steps"].append(hit_limit)
    with pytest.raises(usage_limit.UsageLimitReached) as stopped:
        pipeline.run_pipeline("add the thing", project, cfg())
    assert stopped.value.run_id is not None
    run_id = stopped.value.run_id

    graph["steps"].append(finish)
    result = run_mod.resume_run(run_id, settings=cfg())

    assert result, result.detail
    assert graph["seen"][1]["project_path"] == graph["seen"][0]["project_path"]
    assert graph["seen"][1]["git_branch"] == graph["seen"][0]["git_branch"]
    assert _run(result.run_id)["status"] == "completed"
    assert _run(result.run_id)["ticket_id"] is None
    assert _run(run_id)["status"] == usage_limit.RESUMED_STATUS
    assert "already resumed" in _refused(run_id)


@pytest.mark.parametrize("step,status", [(fail_gate, "failed"), (explode, "failed"),
                                         (hit_limit, usage_limit.RUN_STATUS)])
def test_a_resumed_run_with_no_ticket_records_how_it_ended(
    db: Path, graph: dict[str, Any], step: Graph, status: str,
) -> None:
    run_id = _paused_run_row(_folder(db))

    graph["steps"].append(step)
    result = run_mod.resume_run(run_id, settings=cfg())

    assert _run(result.run_id)["status"] == status
    assert _run(run_id)["status"] == usage_limit.RESUMED_STATUS
    if step is hit_limit:
        assert autopilot.paused_until() is not None


def test_a_run_that_is_still_running_cannot_be_resumed(db: Path) -> None:
    run_id = tracker.create_run("t", _folder(db))
    tracker.update_run_status(run_id, "running")

    assert "still running" in _refused(run_id)


# ── The CLI, the MCP tool and the dashboard ───────────────────────────────────

@pytest.fixture
def launches(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    class Process:
        pid = 4242

    def fake_popen(cmd: list[str], **kwargs: Any) -> Process:
        calls.append([str(part) for part in cmd])
        return Process()

    monkeypatch.setattr("eng_crew.run.subprocess.Popen", fake_popen)
    return calls


def _done_ticket_run(db: Path) -> int:
    project = _folder(db)
    ticket_id = _ticket(project)
    run_id = _paused_run_row(project, ticket_id)
    _set_status(ticket_id, tickets.DONE)
    return run_id


def test_the_cli_shows_why_a_resume_was_refused(db: Path) -> None:
    from eng_crew.cli import app

    out = CliRunner().invoke(app, ["resume", str(_done_ticket_run(db))])

    assert out.exit_code == 1
    assert "already done" in " ".join(out.output.split())


def test_the_mcp_tool_shows_why_a_resume_was_refused(
    db: Path, launches: list[list[str]],
) -> None:
    reply = mcp_server.resume_run(_done_ticket_run(db))

    assert "already done" in reply
    assert launches == []


def test_the_dashboard_shows_why_a_resume_was_refused(
    db: Path, launches: list[list[str]],
) -> None:
    from fastapi.testclient import TestClient

    from eng_crew.dashboard.app import app

    run_id = _done_ticket_run(db)
    with TestClient(app) as client:
        reply = client.post(f"/api/runs/{run_id}/resume")

    assert reply.status_code == 409
    assert "already done" in reply.json()["error"]
    assert launches == []


def test_the_mcp_tool_and_the_dashboard_start_the_resume_in_its_own_process(
    db: Path, launches: list[list[str]],
) -> None:
    from fastapi.testclient import TestClient

    from eng_crew.dashboard.app import app

    project = _folder(db)
    run_id = _paused_run_row(project, _ticket(project))

    assert "Resume dispatched" in mcp_server.resume_run(run_id)
    with TestClient(app) as client:
        assert client.post(f"/api/runs/{run_id}/resume").status_code == 200

    assert len(launches) == 2
    for cmd in launches:
        at = cmd.index("resume")
        assert cmd[at + 1] == str(run_id) and "--log-path" in cmd


# ── The documents ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", ["README.md", "CLAUDE.md"])
def test_the_documents_describe_the_resume_rule(name: str) -> None:
    text = (Path(__file__).parents[1] / name).read_text(encoding="utf-8")
    words = " ".join(text.split())
    assert "A resumed run of a ticket is a build of that ticket" in words
