"""A rejected ticket shows as rejected on the roadmap.

The roadmap knew four states, so a rejected ticket fell through to "ready to
start" — or to "blocked" when it also waited on something. Neither is true of
it: nothing picks it up until somebody puts it back in the queue.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from eng_crew import cli, mcp_server, tickets, tracker, tracker_views

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "eng_crew/dashboard/frontend/src"
STATIC = ROOT / "eng_crew/dashboard/static"


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "roadmap.db")
    tracker.close_connection()
    tracker._init_db()
    root = tmp_path / "proj"
    root.mkdir()
    yield str(root)
    tracker.close_connection()


def make_ticket(project: str, title: str, depends_on: list[int] | None = None) -> int:
    return tracker.add_backlog_item(
        title, "the details", project, "", acceptance_criteria="- it works",
        depends_on=depends_on, area="Engine",
    )


def move(ticket_id: int, *statuses: str) -> None:
    for status in statuses:
        tickets.move(ticket_id, status, "tester")


def reject(ticket_id: int) -> None:
    move(ticket_id, tickets.READY, tickets.IN_PROGRESS, tickets.REJECTED)


def finish(ticket_id: int, final: str = tickets.DONE) -> None:
    for status in (tickets.READY, tickets.IN_PROGRESS, tickets.IN_REVIEW,
                   tickets.IN_QA, tickets.DONE, tickets.SHIPPED):
        move(ticket_id, status)
        if status == final:
            return


def cards(project: str) -> dict[int, dict[str, Any]]:
    return {c["id"]: c for c in tickets.roadmap(project)["cards"]}


@pytest.fixture
def rejected_three_ways(project: str) -> dict[str, int]:
    """A rejected ticket with no, a met and an unmet prerequisite."""
    done = make_ticket(project, "Schema")
    finish(done)
    open_one = make_ticket(project, "Design")
    ids = {
        "alone": make_ticket(project, "Alone"),
        "met": make_ticket(project, "Met", depends_on=[done]),
        "unmet": make_ticket(project, "Unmet", depends_on=[done]),
    }
    for ticket_id in ids.values():
        reject(ticket_id)
    tickets.set_dependencies(ids["unmet"], [open_one], "tester")
    return ids


@pytest.mark.parametrize("which", ["alone", "met", "unmet"])
def test_a_rejected_ticket_is_rejected_whatever_it_waits_on(
    project: str, rejected_three_ways: dict[str, int], which: str,
) -> None:
    card = cards(project)[rejected_three_ways[which]]
    assert card["state"] == "rejected"
    assert tickets.ROADMAP_LABELS[card["state"]] == "rejected"


def test_a_rejected_ticket_is_counted_as_rejected_only(
    project: str, rejected_three_ways: dict[str, int],
) -> None:
    counts = tickets.roadmap(project)["counts"]
    # "Design" is the one ticket that can start; the other rest is done.
    assert counts == {
        "done": 1, "ready_to_start": 1, "in_flight": 0, "blocked": 0,
        "rejected": 3,
    }


def test_every_other_status_keeps_its_state_beside_a_rejected_ticket(
    project: str,
) -> None:
    expected: dict[int, str] = {}
    expected[make_ticket(project, "Backlog")] = "ready_to_start"
    ready = make_ticket(project, "Ready")
    move(ready, tickets.READY)
    expected[ready] = "ready_to_start"
    for status in (tickets.DONE, tickets.SHIPPED):
        ticket_id = make_ticket(project, status)
        finish(ticket_id, status)
        expected[ticket_id] = "done"
    expected[make_ticket(project, "Waits", depends_on=[ready])] = "blocked"
    gone = make_ticket(project, "Gone")
    reject(gone)
    expected[gone] = "rejected"
    # Last, because these three fill the WIP limit.
    path: list[str] = [tickets.READY]
    for status in (tickets.IN_PROGRESS, tickets.IN_REVIEW, tickets.IN_QA):
        path.append(status)
        ticket_id = make_ticket(project, status)
        move(ticket_id, *path)
        expected[ticket_id] = "in_flight"

    assert {i: c["state"] for i, c in cards(project).items()} == expected


def test_a_dependent_of_a_rejected_ticket_is_blocked_and_names_it(
    project: str,
) -> None:
    gone = make_ticket(project, "Gone")
    reject(gone)
    waiting = make_ticket(project, "Waiting", depends_on=[gone])

    found = cards(project)
    assert found[gone]["state"] == "rejected"
    assert found[waiting]["state"] == "blocked"
    assert [p["id"] for p in found[waiting]["unmet_prerequisites"]] == [gone]
    _, body = tracker_views.render_roadmap({"name": "Demo", "path": project})
    assert f"blocked by #{gone} (rejected)" in body


def _line_after(text: str, ticket_id: int) -> str:
    """The state line of one ticket in a rendered roadmap."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if f"#{ticket_id}" in line)
    return next(line for line in lines[start:] if "rejected ·" in line)


def test_discord_and_the_mcp_tool_show_rejected(
    project: str, rejected_three_ways: dict[str, int],
) -> None:
    _, body = tracker_views.render_roadmap({"name": "Demo", "path": project})
    shown = mcp_server.show_roadmap(project)

    for text in (body, shown):
        assert "❌ rejected 3" in text
        assert "ready to start 1" in text and "blocked" not in text
        for ticket_id in rejected_three_ways.values():
            assert _line_after(text, ticket_id).endswith("❌ rejected")


def test_the_cli_shows_rejected(
    project: str, rejected_three_ways: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "load_settings", lambda *a, **k: None)
    monkeypatch.setattr(cli.console, "width", 200)

    result = CliRunner().invoke(cli.app, ["roadmap", project])

    assert result.exit_code == 0, result.output
    assert "rejected 3" in result.output and "ready to start 1" in result.output
    assert "blocked" not in result.output
    for ticket_id in rejected_three_ways.values():
        [line] = [
            row for row in result.output.splitlines() if f"#{ticket_id} " in row
        ]
        assert line.rstrip().endswith("rejected rejected")


def test_the_dashboard_tab_labels_the_rejected_state() -> None:
    client = (FRONTEND / "api/client.ts").read_text(encoding="utf-8")
    page = (FRONTEND / "pages/ProjectTasks.tsx").read_text(encoding="utf-8")

    states = client.split("export const ROADMAP_STATES", 1)[1].split("\n", 1)[0]
    assert "'rejected'" in states
    labels = page.split("const ROADMAP_LABEL", 1)[1].split("const ROADMAP_BADGE")[0]
    assert "rejected: 'rejected'" in labels
    badges = page.split("const ROADMAP_BADGE", 1)[1].split("\n}", 1)[0]
    assert "rejected:" in badges and "text-red-300" in badges


def test_the_committed_bundle_has_the_rejected_state() -> None:
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    [name] = re.findall(r"/assets/(index-[\w-]+\.js)", index)
    bundle = (STATIC / "assets" / name).read_text(encoding="utf-8")

    # The minifier keeps the keys and the text of the label table.
    assert re.search(r"blocked:[\"'`]blocked[\"'`],rejected:[\"'`]rejected", bundle)


@pytest.mark.parametrize("text", [
    lambda: (ROOT / "CLAUDE.md").read_text(encoding="utf-8").split(
        "The **Roadmap**", 1)[1].split("\n- ", 1)[0],
    lambda: str(mcp_server.show_roadmap.__doc__),
], ids=["CLAUDE.md", "show_roadmap"])
def test_the_documents_list_the_rejected_state(text: Callable[[], str]) -> None:
    listed = " ".join(text().split())
    assert "ready to start, in flight, rejected, or blocked" in listed
