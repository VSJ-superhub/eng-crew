"""A ticket's name and summary, beside the agent prompt.

``name`` and ``summary`` are what a person reads. ``description`` stays the
agent prompt: the request as it was made, never a rewrite of it, because a
rewrite can drop a detail. Acceptance criteria stay the one definition of done.
"""
from __future__ import annotations

import asyncio
import sqlite3
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from eng_crew import dispatch, manager, review, tickets, tracker
from eng_crew.agents import base as agent_base
from eng_crew.providers.base import LLMResult

#: A request with everything a tidy-up would lose: indentation, a blank line,
#: an exact figure and a trailing newline.
REQUEST = (
    "  Add pagination to the runs table.\n\n"
    "    - 20 rows per page, NOT 25\n"
    "Keep the filters.\n"
)
CRITERIA = "- the table shows 20 rows\n- filters survive paging"


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "fields.db")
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


def _model_says(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    """Stub the manager's one model call."""

    def fake(provider: str, model: str, prompt: str, **kwargs: Any) -> LLMResult:
        return LLMResult(text=text, input_tokens=1, output_tokens=1,
                         cost_usd=0.0, provider=provider, model=model)

    monkeypatch.setattr(manager, "call_llm", fake)


REWRITE = (
    '```ticket\n{"title": "Paginate runs", "description": "paginate the table", '
    '"acceptance_criteria": ["the table shows 20 rows"], "rationale": "fits"}\n```'
)


def _stored(ticket_id: int | None) -> dict[str, Any]:
    assert ticket_id is not None
    ticket = tracker.get_backlog_item(ticket_id)
    assert ticket is not None
    return ticket


def _ticket(**kwargs: str) -> dict[str, Any]:
    ticket_id = tracker.add_backlog_item(
        "Add pagination to the runs table.", REQUEST, "/proj", "",
        acceptance_criteria=CRITERIA, name=kwargs.get("name", ""),
        summary=kwargs.get("summary", ""),
    )
    return _stored(ticket_id)


# ── A ticket can hold a name, a summary and an agent prompt ──────────────────

def test_a_ticket_holds_a_name_a_summary_and_an_agent_prompt(db: Path) -> None:
    ticket = _ticket(name="Runs table pagination",
                     summary="The runs table shows 20 rows a page.")

    assert ticket["name"] == "Runs table pagination"
    assert ticket["summary"] == "The runs table shows 20 rows a page."
    assert ticket["description"] == REQUEST


def test_a_name_is_six_words_at_most_and_a_summary_one_sentence(db: Path) -> None:
    with pytest.raises(ValueError, match="6 words"):
        _ticket(name="one two three four five six seven")
    with pytest.raises(ValueError, match="one sentence"):
        _ticket(summary="It paginates. It keeps filters.")

    ticket = _ticket(name="one two three four five six",
                     summary="Pages the table, e.g. 20 rows, in tracker.py v1.2.")
    assert ticket["summary"].endswith("v1.2.")
    with pytest.raises(ValueError, match="6 words"):
        tracker.update_backlog_item(ticket["id"], name="a b c d e f g")


def test_the_api_stores_and_refuses_the_fields(db: Path) -> None:
    from eng_crew.dashboard.app import app

    with TestClient(app) as client:
        made = client.post("/api/backlog", json={
            "title": "t", "project_path": "/proj", "name": "Short name",
            "summary": "One sentence.",
        })
        item_id = made.json()["id"]
        client.put(f"/api/backlog/{item_id}", json={"name": "New name"})
        refused = client.put(f"/api/backlog/{item_id}",
                             json={"summary": "One. Two."})

    stored = _stored(item_id)
    assert (stored["name"], stored["summary"]) == ("New name", "One sentence.")
    assert refused.status_code == 400
    assert "one sentence" in refused.json()["error"]


# ── A ticket with no name shows its current first-line title ─────────────────

def test_a_ticket_with_no_name_shows_its_first_line_title(db: Path) -> None:
    from eng_crew.dashboard.app import app

    unnamed = _ticket()
    named = _ticket(name="Runs pagination")

    assert tickets.display_name(unnamed) == "Add pagination to the runs table."
    assert tickets.display_name(named) == "Runs pagination"
    with TestClient(app) as client:
        shown = {t["id"]: t["display_name"]
                 for t in client.get("/api/backlog").json()}
    assert shown == {unnamed["id"]: "Add pagination to the runs table.",
                     named["id"]: "Runs pagination"}


# ── The original request is saved without changes ────────────────────────────

@pytest.mark.parametrize("criteria", [CRITERIA, ""], ids=["given", "drafted"])
def test_a_dispatch_saves_the_request_unchanged(
    db: Path, project: Path, no_launch: None, monkeypatch: pytest.MonkeyPatch,
    criteria: str,
) -> None:
    _model_says(monkeypatch, REWRITE)

    result = dispatch.dispatch_task(str(project), REQUEST, criteria)

    assert _stored(result.ticket_id)["description"] == REQUEST


def test_a_manager_card_files_the_request_not_the_rewrite(
    db: Path, project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _model_says(monkeypatch, REWRITE)

    reply = manager.assess(REQUEST, str(project))
    assert reply.proposal is not None
    filed = manager.accept(reply.proposal, str(project))

    assert filed["ticket"]["description"] == REQUEST


def test_a_chat_directive_files_the_message_as_it_was_typed(
    db: Path, project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("discord")
    from eng_crew import discord_bot

    _model_says(monkeypatch, REWRITE)
    typed = "proj add pagination:\n  - 20 rows,   NOT 25"
    cards: list[dict[str, Any]] = []

    async def capture(send: Any, cfg: dict[str, Any], reply: manager.ManagerReply) -> None:
        assert reply.proposal is not None
        cards.append(reply.proposal)

    class Typing:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *exc: object) -> None:
            return None

    class Channel:
        send = None

        def typing(self) -> Typing:
            return Typing()

    class Message:
        channel = Channel()

    monkeypatch.setattr(discord_bot, "_post_manager_reply", capture)
    asyncio.run(discord_bot._handle_directive(
        Message(), {"path": str(project)}, "add pagination: - 20 rows, NOT 25",
        request=typed,
    ))
    filed = manager.accept(cards[0], str(project))

    assert filed["ticket"]["description"] == typed


# ── The builder and the reviewer use the same checks ─────────────────────────

def test_the_builder_and_the_reviewer_use_the_same_checks(
    db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticket = _ticket(name="Runs pagination",
                     summary="The runs table gets pages.")
    seen: list[str] = []

    def fake(provider: str, model: str, prompt: str, **kwargs: Any) -> LLMResult:
        seen.append(prompt)
        return LLMResult(text="APPROVE\nfine", input_tokens=1, output_tokens=1,
                         cost_usd=0.0, provider=provider, model=model)

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("ENG_CREW_TICKET_REVIEWER_PROVIDER", "anthropic")
    monkeypatch.setattr(agent_base, "call_llm", fake)

    task = tickets.task_text(ticket)
    review.judge(ticket, "+x", verification="passed")

    checks = tickets.criteria_of(ticket)
    assert checks == CRITERIA
    assert tickets.acceptance_criteria_of(task) == checks
    assert checks in seen[0]
    # And the builder's task is made of all four fields, name first.
    assert task.startswith("Runs pagination\n\nThe runs table gets pages.\n\n")
    assert REQUEST.strip() in task
    assert "Runs pagination" in seen[0]


# ── An old ticket builds as before ───────────────────────────────────────────

def test_an_old_ticket_builds_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute(
        "CREATE TABLE backlog_items (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " title TEXT NOT NULL, description TEXT NOT NULL,"
        " project_path TEXT NOT NULL, claude_md_path TEXT NOT NULL,"
        " priority INTEGER DEFAULT 50, status TEXT DEFAULT 'backlog',"
        " acceptance_criteria TEXT DEFAULT '')"
    )
    old.execute(
        "INSERT INTO backlog_items (title, description, project_path,"
        " claude_md_path, acceptance_criteria) VALUES (?,?,?,?,?)",
        ("Add a logout button", "Put it in the header.", "/proj", "",
         "- the header shows Log out"),
    )
    old.commit()
    old.close()
    monkeypatch.setattr(tracker, "DB_PATH", path)
    tracker.close_connection()
    try:
        tracker._init_db()
        ticket = _stored(1)

        assert (ticket["name"], ticket["summary"]) == ("", "")
        assert tickets.task_text(ticket) == (
            "Add a logout button\n\nPut it in the header.\n\n"
            "Acceptance criteria:\n- the header shows Log out"
        )
    finally:
        tracker.close_connection()
