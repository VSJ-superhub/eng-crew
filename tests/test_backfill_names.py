"""``eng-crew backfill-names``: tickets filed before names existed get them.

Only ``name`` and ``summary`` are written. The title, the agent prompt (which
holds the original request) and the acceptance criteria stay as they were.
"""
from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from eng_crew import manager, models, tracker
from eng_crew.agents import base as agent_base
from eng_crew.cli import app
from eng_crew.providers.base import LLMResult

NAME = "Show runs in pages"
SUMMARY = "The runs table shows 20 rows on each page."
WRITTEN = json.dumps({"name": NAME, "summary": SUMMARY})

TITLE = "Paginate the runs table"
REQUEST = "Add pagination to the runs table — 20 rows per page. Keep the filters."
CRITERIA = "- The table shows 20 rows.\n- The filters stay."


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "backfill.db")
    tracker.close_connection()
    tracker._init_db()
    yield tmp_path
    tracker.close_connection()


def _old_ticket(project: str = "/proj", **over: Any) -> int:
    """A ticket as it was stored before names and summaries existed."""
    fields: dict[str, Any] = {
        "title": TITLE, "description": REQUEST, "project_path": project,
        "claude_md_path": "", "acceptance_criteria": CRITERIA, **over,
    }
    ticket_id = tracker.add_backlog_item(**fields)
    with tracker._connect() as con:
        con.execute("UPDATE backlog_items SET name='', summary='' WHERE id=?",
                    (ticket_id,))
    return ticket_id


def _model(monkeypatch: pytest.MonkeyPatch, *replies: str,
           cost: float = 0.001) -> list[tuple[str, str]]:
    """Stub the model. Replies are used in turn, the last one repeating.

    Returns the (model, prompt) of each call. Each call also prints a marker, so
    a test can see what was on the screen before the money was spent.
    """
    calls: list[tuple[str, str]] = []
    queue = list(replies or (WRITTEN,))

    def fake(provider: str, model: str, prompt: str, **kwargs: Any) -> LLMResult:
        print("MODEL CALLED")
        calls.append((model, prompt))
        text = queue.pop(0) if len(queue) > 1 else queue[0]
        return LLMResult(text=text, input_tokens=1, output_tokens=1,
                         cost_usd=cost, provider=provider, model=model)

    monkeypatch.setattr(agent_base, "call_llm", fake)
    return calls


def _run(*args: str, answer: str | None = None) -> Any:
    return CliRunner().invoke(app, ["backfill-names", *args], input=answer)


def _ticket(ticket_id: int) -> dict[str, Any]:
    ticket = tracker.get_backlog_item(ticket_id)
    assert ticket is not None
    return ticket


def _everything() -> list[list[tuple[Any, ...]]]:
    con = tracker._connect()
    return [[tuple(r) for r in con.execute(f"SELECT * FROM {table} ORDER BY id")]
            for table in ("backlog_items", "ticket_events")]


# ── One command fills the name and summary of old tickets ────────────────────

def test_one_command_names_the_old_tickets_and_skips_the_rest(
    db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = [_old_ticket(), _old_ticket("/other")]
    named = tracker.add_backlog_item("Fix login", "d", "/proj", "", name="Sign in")
    subtask = _old_ticket(item_type="subtask")
    calls = _model(monkeypatch)

    result = _run("--yes")

    assert result.exit_code == 0, result.output
    for ticket_id in old:
        assert (_ticket(ticket_id)["name"], _ticket(ticket_id)["summary"]) == (NAME, SUMMARY)
    assert _ticket(named)["name"] == "Sign in"
    assert _ticket(subtask)["name"] == ""
    assert [model for model, _ in calls] == [models.HAIKU, models.HAIKU]
    assert all(REQUEST in prompt and TITLE in prompt for _, prompt in calls)


def test_the_command_can_be_limited_to_one_project(
    db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wanted = _old_ticket(str(db / "one"))
    other = _old_ticket(str(db / "two"))
    _model(monkeypatch)

    result = _run("--project", str(db / "one"), "--yes")

    assert result.exit_code == 0, result.output
    assert _ticket(wanted)["name"] == NAME
    assert _ticket(other)["name"] == ""


# ── It shows the estimated cost before it spends money ───────────────────────

def test_the_count_and_estimate_are_shown_before_any_model_call(
    db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _old_ticket()
    _old_ticket()
    _model(monkeypatch)

    result = _run(answer="y\n")

    assert result.exit_code == 0, result.output
    before = result.output[:result.output.index("MODEL CALLED")]
    assert "2 ticket(s) without a name" in before
    assert "Estimated cost: $" in before
    assert "Estimated cost: $0.0000" not in before
    assert models.HAIKU in before


@pytest.mark.parametrize("answer", ["n\n", "\n"], ids=["no", "just enter"])
def test_nothing_is_spent_without_approval(
    db: Path, monkeypatch: pytest.MonkeyPatch, answer: str,
) -> None:
    _old_ticket()
    calls = _model(monkeypatch)
    before = _everything()

    result = _run(answer=answer)

    assert result.exit_code == 0, result.output
    assert "Estimated cost: $" in result.output
    assert calls == []
    assert _everything() == before


def test_the_estimate_grows_with_the_work(db: Path) -> None:
    short = {"title": "a", "description": "b"}
    long = {"title": "a", "description": "word " * 1000}

    assert manager.estimate_naming_usd([]) == 0
    assert 0 < manager.estimate_naming_usd([short]) < manager.estimate_naming_usd([long])
    assert manager.estimate_naming_usd([short, short]) == pytest.approx(
        2 * manager.estimate_naming_usd([short]))


# ── It does not change the checks or the original text ───────────────────────

def test_only_the_name_and_summary_change(
    db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticket_id = _old_ticket()
    before = _ticket(ticket_id)
    events = tracker.get_ticket_events(ticket_id)
    _model(monkeypatch, json.dumps({
        "name": NAME, "summary": SUMMARY, "title": "Other",
        "description": "Rewritten.", "acceptance_criteria": ["Other."],
    }))

    result = _run("--yes")

    assert result.exit_code == 0, result.output
    after = _ticket(ticket_id)
    assert after == {**before, "name": NAME, "summary": SUMMARY}
    assert after["description"] == REQUEST
    assert after["acceptance_criteria"] == CRITERIA
    assert tracker.get_ticket_events(ticket_id) == events


def test_a_summary_somebody_wrote_is_kept(
    db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticket_id = _old_ticket()
    tracker.update_backlog_item(ticket_id, summary="Mine.")
    # update_backlog_item fills nothing it was not asked to, so no name yet.
    _model(monkeypatch)

    _run("--yes")

    assert (_ticket(ticket_id)["name"], _ticket(ticket_id)["summary"]) == (NAME, "Mine.")


# ── A second run changes nothing ─────────────────────────────────────────────

def test_a_second_run_changes_nothing(
    db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _old_ticket()
    calls = _model(monkeypatch)
    _run("--yes")
    after_first = _everything()

    result = _run("--yes")

    assert result.exit_code == 0, result.output
    assert "Nothing to do" in result.output
    assert len(calls) == 1
    assert _everything() == after_first


def test_an_unusable_name_still_ends_the_work_for_that_ticket(
    db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticket_id = _old_ticket()
    calls = _model(monkeypatch, json.dumps(
        {"name": "one two three four five six seven", "summary": "One. Two."}))

    _run("--yes")
    _run("--yes")

    assert _ticket(ticket_id)["name"] == TITLE
    assert _ticket(ticket_id)["summary"] == TITLE
    assert len(calls) == 1


def test_a_ticket_the_model_did_not_answer_for_is_left_for_the_next_run(
    db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = _old_ticket(), _old_ticket()
    _model(monkeypatch, "I cannot help.", WRITTEN)

    result = _run("--yes")

    assert result.exit_code == 1
    assert f"#{first}" in result.output
    assert _ticket(first)["name"] == ""
    assert _ticket(second)["name"] == NAME

    assert _run("--yes").exit_code == 0
    assert _ticket(first)["name"] == NAME


def test_the_actual_spend_is_reported(
    db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _old_ticket()
    _old_ticket()
    _model(monkeypatch, cost=0.25)

    result = _run("--yes")

    assert "Named 2 of 2 ticket(s). Spent $0.5000." in result.output
