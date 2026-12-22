"""The plain ticket card.

A person reads a ticket's name, status and one-sentence summary, and its "Done
when" checks on opening it. The agent prompt, the original request, the runs,
models and cost sit under a closed "Technical details" section, which opens by
itself only when a build failed or the review asked for changes.

When the section starts open is decided by the server, so it is tested as
behaviour. The markup is read from the source, like the run page's tests.
"""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from eng_crew import tickets, tracker
from eng_crew.providers.base import LLMResult

FRONTEND = Path(__file__).resolve().parents[1] / "eng_crew/dashboard/frontend/src"
PROJECT_TASKS_TSX = FRONTEND / "pages/ProjectTasks.tsx"
TECHNICAL_TSX = FRONTEND / "components/TechnicalDetails.tsx"

REQUEST = "Add pagination to the runs table.\n  - 20 rows, NOT 25\n"
CRITERIA = "- the table shows 20 rows\n- filters survive paging"


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "card.db")
    tracker.close_connection()
    tracker._init_db()
    yield tmp_path
    tracker.close_connection()


@pytest.fixture
def client(db: Path) -> Iterator[TestClient]:
    from eng_crew.dashboard.app import app

    with TestClient(app) as c:
        yield c


@pytest.fixture
def project(db: Path) -> tuple[int, str]:
    path = str(db / "proj")
    return tracker.add_project("Proj", path, ""), path


def _ticket(path: str) -> int:
    return tracker.add_backlog_item(
        "Add pagination to the runs table.", REQUEST, path, "",
        acceptance_criteria=CRITERIA, name="Runs pagination",
        summary="The runs table shows 20 rows a page.",
    )


def _build(ticket_id: int, path: str, status: str) -> int:
    """One build of a ready ticket, ending in ``status``."""
    tickets.move(ticket_id, tickets.IN_PROGRESS, "user")
    run_id = tracker.create_run("task", path, ticket_id=ticket_id)
    tracker.finish_run(run_id, status=status)
    tickets.move(
        ticket_id,
        tickets.REJECTED if status == "failed" else tickets.IN_REVIEW,
        "user",
    )
    return run_id


def _queued(client: TestClient, project_id: int, ticket_id: int) -> dict[str, Any]:
    body = client.get(f"/api/projects/{project_id}/queue").json()
    return next(t for t in body["tickets"] if t["id"] == ticket_id)


def _card_source() -> str:
    src = PROJECT_TASKS_TSX.read_text(encoding="utf-8")
    start = src.index("function TicketCard(")
    return src[start:src.index("const ROADMAP_LABEL", start)]


# ── The card shows the name and summary ──────────────────────────────────────

def test_the_card_shows_the_name_and_summary(
    client: TestClient, project: tuple[int, str],
) -> None:
    project_id, path = project
    card = _queued(client, project_id, _ticket(path))
    assert card["display_name"] == "Runs pagination"
    assert card["summary"] == "The runs table shows 20 rows a page."

    # Both are above the part that only shows once the card is opened.
    always = _card_source().split("{open && (")[0]
    assert "{ticket.display_name" in always
    assert "{ticket.summary" in always
    assert "STATUS_BADGE" in always


# ── The checks show when you open the card ───────────────────────────────────

def test_the_checks_show_when_you_open_the_card() -> None:
    always, opened = _card_source().split("{open && (", 1)
    opened = opened.split("<TechnicalDetails")[0]

    assert "Done when" in opened
    assert "Done when" not in always
    assert "checks.map(" in opened
    # The agent prompt and the cost are not part of the plain card.
    assert "ticket.description" not in _card_source()
    assert "money(spent)" not in _card_source()


# ── 'Technical details' is closed by default and you can open it ─────────────

def test_technical_details_is_closed_by_default_and_can_be_opened(
    client: TestClient, project: tuple[int, str],
) -> None:
    project_id, path = project
    ticket_id = _ticket(path)
    assert _queued(client, project_id, ticket_id)["details_open"] is False

    tickets.move(ticket_id, tickets.READY, "user")
    run_id = _build(ticket_id, path, "completed")
    for model in ("claude-sonnet-5-6", "claude-haiku-5-5", "claude-sonnet-5-6"):
        tracker.log_event(run_id, 0, "coder", LLMResult(
            text="", input_tokens=1, output_tokens=1, cost_usd=0.25,
            provider="claude_cli", model=model))

    body = client.get(f"/api/tickets/{ticket_id}/technical").json()
    assert body["original_request"] == REQUEST
    stored = tracker.get_backlog_item(ticket_id)
    assert stored is not None
    assert body["agent_prompt"] == tickets.task_text(stored)
    [run] = body["runs"]
    assert (run["id"], run["status"]) == (run_id, "completed")
    assert run["models"] == ["claude-sonnet-5-6", "claude-haiku-5-5"]
    assert run["cost_usd"] == pytest.approx(0.75)
    assert body["spent_usd"] == pytest.approx(0.75)
    assert client.get("/api/tickets/999/technical").status_code == 404

    # The section is on the card whether or not the card is open, and its
    # heading is a button that toggles it.
    card = _card_source()
    assert "<TechnicalDetails" in card
    assert "defaultOpen={ticket.details_open === true}" in card
    section = TECHNICAL_TSX.read_text(encoding="utf-8")
    assert "Technical details" in section
    assert "aria-expanded={open}" in section
    assert "toggled ?? defaultOpen" in section
    for heading in ("Original request", "Agent prompt", "Runs", "Cost"):
        assert heading in section


# ── It is open when a build fails or the review asks for changes ─────────────

def test_it_is_open_when_a_build_fails_or_the_review_asks_for_changes(
    client: TestClient, project: tuple[int, str],
) -> None:
    project_id, path = project

    def is_open(ticket_id: int) -> bool:
        shown = _queued(client, project_id, ticket_id)["details_open"]
        single = client.get(f"/api/tickets/{ticket_id}").json()
        assert single["ticket"]["details_open"] is shown
        return bool(shown)

    failed = _ticket(path)
    tickets.move(failed, tickets.READY, "user")
    _build(failed, path, "failed")
    assert is_open(failed)
    # Back in the queue, the last build is still a failed one...
    tickets.move(failed, tickets.READY, "user")
    assert is_open(failed)
    # ...and a new build under way is not.
    tickets.move(failed, tickets.IN_PROGRESS, "user")
    assert not is_open(failed)

    reviewed = _ticket(path)
    tickets.move(reviewed, tickets.READY, "user")
    _build(reviewed, path, "completed")
    assert not is_open(reviewed)
    tickets.note(reviewed, "reviewer",
                 "review: changes_requested — the filters are lost")
    assert is_open(reviewed)
    # A note written afterwards does not close it.
    tickets.note(reviewed, "user", "looking at it")
    assert is_open(reviewed)
    # The rebuild that answers the review is judged afresh.
    tickets.move(reviewed, tickets.IN_PROGRESS, "user")
    _run = tracker.create_run("task", path, ticket_id=reviewed)
    tracker.finish_run(_run, status="completed")
    tickets.move(reviewed, tickets.IN_REVIEW, "user")
    assert not is_open(reviewed)
    tickets.note(reviewed, "reviewer", "review: approved — fine")
    assert not is_open(reviewed)
