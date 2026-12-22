"""Every new ticket gets a plain name and summary.

``name``, ``summary`` and the acceptance criteria are for people and are
written in ASD-STE100 Simplified Technical English. ``description`` is the agent
prompt and stays in normal, exact technical language.
"""
from __future__ import annotations

import json
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from eng_crew import dispatch, manager, planning, tickets, tracker
from eng_crew.agents import base as agent_base
from eng_crew.providers.base import LLMResult

STE = "ASD-STE100"
NOT_FOR_THE_PROMPT = "Do not apply ASD-STE100 to the agent prompt"

NAME = "Show runs in pages"
SUMMARY = "The runs table shows 20 rows on each page."
CRITERION = "The table shows 20 rows."
PROMPT = "Paginate `RunsTable.tsx` with a `?page=` query param, preserving filters."


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "names.db")
    tracker.close_connection()
    tracker._init_db()
    yield tmp_path
    tracker.close_connection()


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    return root


@pytest.fixture
def no_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: object())


def _result(text: str) -> LLMResult:
    return LLMResult(text=text, input_tokens=1, output_tokens=1, cost_usd=0.0,
                     provider="stub", model="stub")


def _says(monkeypatch: pytest.MonkeyPatch, module: Any, text: str) -> list[str]:
    """Stub ``module.call_llm`` with one reply. Returns the prompts it was sent."""
    seen: list[str] = []

    def fake(provider: str, model: str, prompt: str, **kwargs: Any) -> LLMResult:
        seen.append(prompt)
        return _result(text)

    monkeypatch.setattr(module, "call_llm", fake)
    return seen


def _card(**over: Any) -> str:
    card = {"title": "Paginate the runs table", "name": NAME, "summary": SUMMARY,
            "description": PROMPT, "acceptance_criteria": [CRITERION], **over}
    return f"```ticket\n{json.dumps(card)}\n```"


def _plan(**over: Any) -> str:
    ticket = {"title": "Paginate the runs table", "name": NAME, "summary": SUMMARY,
              "description": PROMPT, "acceptance_criteria": f"- {CRITERION}", **over}
    return json.dumps({"tickets": [ticket]})


WRITTEN = json.dumps({"name": NAME, "summary": SUMMARY})


def _stored(ticket_id: int | None) -> dict[str, Any]:
    assert ticket_id is not None
    ticket = tracker.get_backlog_item(ticket_id)
    assert ticket is not None
    return ticket


def _assert_plain(ticket: dict[str, Any]) -> None:
    assert (ticket["name"], ticket["summary"]) == (NAME, SUMMARY)


def _assert_within_limits(ticket: dict[str, Any]) -> None:
    assert ticket["name"].strip()
    assert len(ticket["name"].split()) <= tickets.NAME_MAX_WORDS
    assert ticket["summary"].strip()
    assert tickets.normalize_summary(ticket["summary"]) == ticket["summary"]


# ── Each creation path gives a name and a summary ────────────────────────────

def test_the_planner_stores_the_name_and_summary(
    db: Path, project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _says(monkeypatch, agent_base, _plan())

    (ticket,) = planning.plan_tickets("page the runs", str(project))

    _assert_plain(ticket)


def test_a_manager_proposal_stores_the_name_and_summary(
    db: Path, project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _says(monkeypatch, manager, _card())

    reply = manager.chat("write it up", project_path=str(project))
    assert reply.proposal is not None
    filed = manager.accept(reply.proposal, str(project))

    _assert_plain(filed["ticket"])


def test_the_dashboard_accept_keeps_the_name_and_summary(
    db: Path, project: Path,
) -> None:
    from eng_crew.dashboard.app import app

    with TestClient(app) as client:
        made = client.post("/api/manager/accept", json={
            "title": "Paginate the runs table", "name": NAME, "summary": SUMMARY,
            "description": PROMPT, "acceptance_criteria": [CRITERION],
            "project_path": str(project),
        })

    _assert_plain(_stored(made.json()["ticket_id"]))


def test_a_drafted_dispatch_stores_the_name_and_summary(
    db: Path, project: Path, no_launch: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _says(monkeypatch, manager, _card())

    result = dispatch.dispatch_task(str(project), PROMPT)

    _assert_plain(_stored(result.ticket_id))


def test_a_dispatch_with_criteria_gets_a_written_name_and_summary(
    db: Path, project: Path, no_launch: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _says(monkeypatch, agent_base, WRITTEN)

    result = dispatch.dispatch_task(str(project), PROMPT, "- 20 rows")

    ticket = _stored(result.ticket_id)
    _assert_plain(ticket)
    assert ticket["description"] == PROMPT
    assert ticket["acceptance_criteria"] == "- 20 rows"


@pytest.mark.parametrize("path", ["backlog", "issues"])
def test_a_dashboard_ticket_gets_a_written_name_and_summary(
    db: Path, project: Path, monkeypatch: pytest.MonkeyPatch, path: str,
) -> None:
    from eng_crew.dashboard.app import app

    _says(monkeypatch, agent_base, WRITTEN)
    project_id = tracker.ensure_project(str(project))
    with TestClient(app) as client:
        if path == "backlog":
            made = client.post("/api/backlog", json={
                "title": "paginate runs", "description": PROMPT,
                "project_path": str(project),
            })
        else:
            made = client.post(f"/api/projects/{project_id}/issues", json={
                "title": "paginate runs", "description": PROMPT,
            })

    ticket = _stored(made.json()["id"])
    _assert_plain(ticket)
    assert ticket["description"] == PROMPT


def test_a_ticket_still_gets_both_when_no_model_answers(
    db: Path, project: Path, no_launch: None,
) -> None:
    # conftest refuses every unstubbed model call.
    result = dispatch.dispatch_task(
        str(project),
        "Add pagination to the runs table on the dashboard. Keep the filters.",
        "- 20 rows",
    )

    ticket = _stored(result.ticket_id)
    _assert_within_limits(ticket)
    assert ticket["name"] == "Add pagination to the runs table"
    assert ticket["summary"] == (
        "Add pagination to the runs table on the dashboard."
    )
    # A cut name never costs the builder the words it left off.
    assert tickets.task_text(ticket).startswith(ticket["title"])


# ── Name, summary and checks follow ASD-STE100 ───────────────────────────────

def test_every_writing_prompt_asks_for_ste(
    db: Path, project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    planner = _says(monkeypatch, agent_base, _plan())
    planning.plan_tickets("page the runs", str(project))
    conversation = _says(monkeypatch, manager, _card())
    manager.chat("write it up", project_path=str(project))
    manager.draft_ticket(PROMPT, str(project))
    writer = _says(monkeypatch, agent_base, WRITTEN)
    manager.describe_ticket(PROMPT)

    for prompt in (planner[0], conversation[0], conversation[1], writer[0]):
        assert STE in prompt
        assert "6 words" in prompt
        assert "one sentence" in prompt
    for prompt in (planner[0], conversation[0], conversation[1]):
        assert f"name, the summary and the acceptance criteria in {STE}" in prompt


# ── The agent prompt uses normal technical language ──────────────────────────

def test_ste_is_not_applied_to_the_agent_prompt(
    db: Path, project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    planner = _says(monkeypatch, agent_base, _plan())
    (planned,) = planning.plan_tickets("page the runs", str(project))
    conversation = _says(monkeypatch, manager, _card())
    reply = manager.chat("write it up", project_path=str(project))
    assert reply.proposal is not None
    proposed = manager.accept(reply.proposal, str(project))["ticket"]

    assert NOT_FOR_THE_PROMPT in planner[0]
    assert NOT_FOR_THE_PROMPT in conversation[0]
    assert planned["description"] == PROMPT
    assert proposed["description"].startswith(PROMPT)


# ── A ticket is never saved with an empty name ───────────────────────────────

@pytest.mark.parametrize("name", ["", "   ", "one two three four five six seven"],
                         ids=["empty", "blank", "too long"])
def test_an_unusable_model_name_falls_back_to_the_title(
    db: Path, project: Path, monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    _says(monkeypatch, agent_base, _plan(name=name, summary="One. Two."))
    (planned,) = planning.plan_tickets("page the runs", str(project))
    proposed = manager.accept(
        {"title": "Paginate the runs table", "name": name,
         "acceptance_criteria": [CRITERION]},
        str(project),
    )["ticket"]

    for ticket in (planned, proposed):
        assert ticket["name"] == "Paginate the runs table"
        _assert_within_limits(ticket)


@pytest.mark.parametrize("title,description,name", [
    ("Fix login", "d", "Fix login"),
    ("\n## Fix login\nmore detail", "d", "Fix login"),
    ("", "Repair the export button.\nDetails.", "Repair the export button."),
    ("", "", "Untitled ticket"),
], ids=["title", "first line", "no title", "nothing"])
def test_the_store_never_saves_an_empty_name(
    db: Path, title: str, description: str, name: str,
) -> None:
    ticket = _stored(tracker.add_backlog_item(title, description, "/proj", ""))

    assert ticket["name"] == name
    _assert_within_limits(ticket)


def test_an_update_cannot_empty_the_name(db: Path) -> None:
    ticket_id = tracker.add_backlog_item("Fix login", "d", "/proj", "", name="Sign in")

    tracker.update_backlog_item(ticket_id, name="")

    assert _stored(ticket_id)["name"] == "Fix login"


def test_a_fallback_name_follows_a_renamed_title(db: Path) -> None:
    fallback = tracker.add_backlog_item("Fix login", "d", "/proj", "")
    chosen = tracker.add_backlog_item("Fix login", "d", "/proj", "", name="Sign in")

    tracker.update_backlog_item(fallback, title="Fix logout")
    tracker.update_backlog_item(chosen, title="Fix logout")

    assert _stored(fallback)["name"] == "Fix logout"
    assert _stored(fallback)["summary"] == "Fix logout"
    assert _stored(chosen)["name"] == "Sign in"
