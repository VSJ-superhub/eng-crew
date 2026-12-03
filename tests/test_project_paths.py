r"""One project, one spelling of its path.

Windows gives the same directory two spellings — ``C:/x`` and ``C:\x`` — and
eng-crew stored whichever one a caller happened to pass. A ticket filed with
backslashes was then invisible to a filter that asked with forward slashes, so
`/api/backlog?project=` and the ticket queue silently missed work. Many of
those rows also carried no ``project_id``, so there was no second way to find
them.

These tests pin the three halves of the fix: paths are normalized on the way
in, filters compare paths as the same project however they are spelled, and a
backfill repairs the rows already in the database.
"""
from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from eng_crew import tracker  # noqa: E402

# The real path from the bug report, in both of its spellings.
FORWARD = "C:/Users/alway/Projects/Ai Tutor/Dev"
BACKSLASH = r"C:\Users\alway\Projects\Ai Tutor\Dev"


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "paths.db")
    tracker.close_connection()
    tracker._init_db()
    yield tmp_path
    tracker.close_connection()


@pytest.fixture
def client(db: Path) -> Iterator[TestClient]:
    from eng_crew.dashboard.app import app

    with TestClient(app) as c:
        yield c


# --- filtering ----------------------------------------------------------


def test_backlog_filter_finds_a_ticket_in_either_slash_style(client: TestClient) -> None:
    """Criterion 1: the API answers the same for both spellings."""
    ticket_id = tracker.add_backlog_item(
        "do a thing", "the details", BACKSLASH, "", acceptance_criteria="- it works",
    )

    for spelling in (FORWARD, BACKSLASH):
        resp = client.get("/api/backlog", params={"project": spelling})
        assert resp.status_code == 200, resp.text
        assert [t["id"] for t in resp.json()] == [ticket_id], spelling


def test_list_backlog_items_filters_across_slash_styles(db: Path) -> None:
    """The storage layer, not just the HTTP route, folds the spellings."""
    ticket_id = tracker.add_backlog_item(
        "do a thing", "the details", FORWARD, "", acceptance_criteria="- it works",
    )
    other = tracker.add_backlog_item("elsewhere", "d", "C:/Users/alway/Projects/Other", "")

    found: list[int] = []
    for spelling in (FORWARD, BACKSLASH, BACKSLASH + "\\"):
        found = [t["id"] for t in tracker.list_backlog_items(project_path=spelling)]
        assert found == [ticket_id], spelling
    assert other not in found


def test_the_ticket_queue_counts_one_project_however_it_is_spelled(db: Path) -> None:
    """WIP and the ready queue read the same project as the filter does."""
    from eng_crew import tickets

    ticket_id = tracker.add_backlog_item(
        "do a thing", "d", BACKSLASH, "", acceptance_criteria="- it works",
    )
    tickets.move(ticket_id, tickets.READY, "tester")

    assert [t["id"] for t in tracker.list_ready_tickets(FORWARD)] == [ticket_id]
    assert [t["id"] for t in tracker.list_project_tickets(FORWARD)] == [ticket_id]
    tickets.move(ticket_id, tickets.IN_PROGRESS, "tester")
    assert tracker.count_tickets_in_flight(FORWARD) == 1


# --- storage ------------------------------------------------------------


@pytest.mark.parametrize("spelling", [FORWARD, BACKSLASH])
def test_a_new_ticket_is_stored_normalized_with_its_project_id(
    db: Path, spelling: str,
) -> None:
    """Criterion 2: either spelling lands on one path and the right project."""
    project_id = tracker.add_project("Ai Tutor", FORWARD, "")

    ticket_id = tracker.add_backlog_item("do a thing", "d", spelling, "")

    row = tracker.get_backlog_item(ticket_id)
    assert row is not None
    assert row["project_path"] == tracker.normalize_project_path(FORWARD)
    assert row["project_path"] == tracker.normalize_project_path(BACKSLASH)
    assert row["project_id"] == project_id


def test_a_ticket_created_through_the_api_gets_the_project_id(client: TestClient) -> None:
    project_id = tracker.add_project("Ai Tutor", FORWARD, "")

    resp = client.post("/api/backlog", json={
        "title": "do a thing", "project_path": BACKSLASH,
        "acceptance_criteria": "- it works",
    })
    assert resp.status_code == 200, resp.text
    row = tracker.get_backlog_item(resp.json()["id"])
    assert row is not None
    assert row["project_id"] == project_id
    assert row["project_path"] == tracker.normalize_project_path(FORWARD)


# --- the backfill -------------------------------------------------------


def test_the_backfill_normalizes_paths_and_sets_the_project_id(db: Path) -> None:
    """Criterion 3: every row matching a registered project ends up linked."""
    project_id = tracker.add_project("Ai Tutor", FORWARD, "")
    con = tracker._connect()
    for path in (BACKSLASH, FORWARD + "/", FORWARD.upper(), "C:/Users/alway/Projects/Nobody"):
        con.execute(
            "INSERT INTO backlog_items (title, description, project_path, claude_md_path,"
            " priority, status) VALUES (?,?,?,?,?,?)",
            ("legacy", "d", path, "", 50, "backlog"),
        )
    con.commit()

    changed = tracker.backfill_project_paths()
    assert changed >= 3

    rows = tracker.list_backlog_items()
    matched = [r for r in rows if tracker.project_path_key(r["project_path"])
               == tracker.project_path_key(FORWARD)]
    assert len(matched) == 3
    for row in matched:
        assert row["project_id"] == project_id
        assert row["project_path"] == os.path.normpath(row["project_path"])
        assert row["project_path"].rstrip("/\\") == row["project_path"]
    unmatched = [r for r in rows if r["project_path"].endswith("Nobody")]
    assert unmatched and unmatched[0]["project_id"] is None


def test_the_backfill_is_idempotent(db: Path) -> None:
    tracker.add_project("Ai Tutor", FORWARD, "")
    tracker.add_backlog_item("do a thing", "d", BACKSLASH, "")
    tracker.backfill_project_paths()
    assert tracker.backfill_project_paths() == 0
