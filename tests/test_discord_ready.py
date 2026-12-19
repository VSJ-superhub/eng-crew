"""Discord `/ready`: approve backlog tickets to `ready`, with a check first.

Approval is the step that lets autopilot spend money, so the command never
acts on the first word: it lists what it would approve — in build order, each
budget and the total — names what it skips and why, warns when autopilot will
start the work at once or when the total outruns the rest of today's cap, and
only then moves anything, on a button click credited to the person who clicked.

Nothing here talks to Discord: the command and its buttons are thin wrappers
over the functions tested below.
"""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from eng_crew import autopilot, tickets, tracker
from eng_crew.config import Settings

discord_bot = pytest.importorskip(
    "eng_crew.discord_bot", reason="discord.py not installed (optional [discord] extra)"
)


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "ready.db")
    tracker.close_connection()
    tracker._init_db()
    yield tmp_path
    tracker.close_connection()


@pytest.fixture
def cfg(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path, wip_limit=3, ticket_budget_usd=15.0,
                    autopilot_daily_cap_usd=45.0, discord_webhook_url="")


@pytest.fixture
def project(tmp_path: Path) -> str:
    root = tmp_path / "shop"
    root.mkdir()
    return str(root)


@pytest.fixture
def projects(project: str) -> dict[str, dict[str, str]]:
    return {"shop": {"name": "Shop", "path": project}}


@pytest.fixture
def launched(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Capture any build command instead of running it."""
    calls: list[list[str]] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> object:
        calls.append([str(c) for c in cmd])
        return object()

    monkeypatch.setattr("eng_crew.dispatch.subprocess.Popen", fake_popen)
    return calls


def _ticket(project: str, title: str, *, criteria: str = "- it works",
            priority: int = 50, status: str = tickets.BACKLOG, area: str = "",
            depends_on: list[int] | None = None, budget: float | None = None) -> int:
    ticket_id = tracker.add_backlog_item(
        title=title, description=title, project_path=project, claude_md_path="",
        priority=priority, acceptance_criteria=criteria, created_by="planner",
        depends_on=depends_on, area=area, budget_usd=budget,
    )
    if status != tickets.BACKLOG:
        tracker.set_ticket_status(ticket_id, tickets.BACKLOG, status, "tester", "setup")
    return ticket_id


def _status(ticket_id: int) -> str:
    return str((tracker.get_backlog_item(ticket_id) or {}).get("status") or "")


def _ids(plan: Any) -> list[int]:
    return [int(t["id"]) for t in plan.approve]


def _skipped(plan: Any) -> dict[int, str]:
    return {int(t["id"]): reason for t, reason in plan.skipped}


def _approve(plan: Any, actor: str, cfg: Settings) -> str:
    """Click the confirm button as many times as the plan asks for."""
    confirmation = discord_bot.ReadyConfirmation(plan, settings=cfg)
    reply = ""
    while not confirmation.done:
        reply = confirmation.click(actor)
    return reply


# ── Criterion 1: the three selection modes ──────────────────────────────────────

def test_ready_by_ids_approves_one_or_more_tickets(
        db: Path, cfg: Settings, project: str, projects: dict[str, dict[str, str]]) -> None:
    first = _ticket(project, "Cart page")
    second = _ticket(project, "Checkout page")
    untouched = _ticket(project, "Wishlist")

    plan = discord_bot.ready_plan(projects, tickets=f"{first}, #{second}", settings=cfg)

    assert not plan.error
    assert sorted(_ids(plan)) == [first, second]
    _approve(plan, "alway", cfg)
    assert _status(first) == tickets.READY
    assert _status(second) == tickets.READY
    assert _status(untouched) == tickets.BACKLOG


def test_ready_by_area_approves_the_backlog_tickets_in_that_area(
        db: Path, cfg: Settings, project: str, projects: dict[str, dict[str, str]]) -> None:
    engine_a = _ticket(project, "Parser", area="Engine")
    engine_b = _ticket(project, "Evaluator", area="Engine")
    website = _ticket(project, "Landing page", area="Website")
    in_flight = _ticket(project, "Lexer", area="Engine", status=tickets.IN_PROGRESS)

    plan = discord_bot.ready_plan(projects, project="shop", area="engine", settings=cfg)

    assert not plan.error
    assert sorted(_ids(plan)) == [engine_a, engine_b]
    assert in_flight not in _ids(plan)
    _approve(plan, "alway", cfg)
    assert _status(engine_a) == _status(engine_b) == tickets.READY
    assert _status(website) == tickets.BACKLOG
    assert _status(in_flight) == tickets.IN_PROGRESS


def test_ready_by_area_needs_a_known_project(
        db: Path, cfg: Settings, projects: dict[str, dict[str, str]]) -> None:
    plan = discord_bot.ready_plan(projects, project="nope", area="Engine", settings=cfg)
    assert plan.error and "Unknown project" in plan.error


def test_ready_chain_approves_what_it_waits_on_and_what_waits_on_it(
        db: Path, cfg: Settings, project: str, projects: dict[str, dict[str, str]]) -> None:
    root = _ticket(project, "Schema")
    middle = _ticket(project, "API", depends_on=[root])
    leaf = _ticket(project, "UI", depends_on=[middle])
    unrelated = _ticket(project, "Docs")

    plan = discord_bot.ready_plan(projects, ticket=middle, chain=True, settings=cfg)

    assert not plan.error
    assert _ids(plan) == [root, middle, leaf]
    _approve(plan, "alway", cfg)
    assert {_status(root), _status(middle), _status(leaf)} == {tickets.READY}
    assert _status(unrelated) == tickets.BACKLOG


def test_a_selection_must_name_something(
        db: Path, cfg: Settings, projects: dict[str, dict[str, str]]) -> None:
    plan = discord_bot.ready_plan(projects, settings=cfg)
    assert plan.error


# ── Criterion 2: a preview in build order, with budgets, behind a button ────────

def test_the_preview_lists_build_order_each_budget_and_the_total(
        db: Path, cfg: Settings, project: str, projects: dict[str, dict[str, str]]) -> None:
    leaf = _ticket(project, "UI on top", priority=1)
    root = _ticket(project, "Schema underneath", priority=90, budget=7.5)
    tracker.set_ticket_dependencies(leaf, [root])

    plan = discord_bot.ready_plan(projects, tickets=f"{leaf},{root}", settings=cfg)
    text = discord_bot.render_ready_plan(plan)

    # The prerequisite comes first even though it has the lower priority.
    assert _ids(plan) == [root, leaf]
    assert text.index(f"#{root}") < text.index(f"#{leaf}")
    assert "$7.50" in text and "$15.00" in text
    assert plan.total_usd == pytest.approx(22.5)
    assert "$22.50" in text


def test_the_preview_moves_nothing_until_the_button_is_clicked(
        db: Path, cfg: Settings, project: str, projects: dict[str, dict[str, str]]) -> None:
    ticket_id = _ticket(project, "Cart page")

    plan = discord_bot.ready_plan(projects, tickets=str(ticket_id), settings=cfg)
    discord_bot.render_ready_plan(plan)
    confirmation = discord_bot.ReadyConfirmation(plan, settings=cfg)

    assert _status(ticket_id) == tickets.BACKLOG
    assert not confirmation.done
    confirmation.click("alway")
    assert confirmation.done
    assert _status(ticket_id) == tickets.READY


# ── Criterion 3: each skip reason ───────────────────────────────────────────────

def test_a_ticket_with_no_acceptance_criteria_is_skipped_with_the_reason(
        db: Path, cfg: Settings, project: str, projects: dict[str, dict[str, str]]) -> None:
    vague = _ticket(project, "Make it nicer", criteria="")
    plan = discord_bot.ready_plan(projects, tickets=str(vague), settings=cfg)

    assert vague not in _ids(plan)
    assert "no acceptance criteria" in _skipped(plan)[vague]
    assert "no acceptance criteria" in discord_bot.render_ready_plan(plan)


def test_a_superseded_ticket_is_skipped_with_the_reason(
        db: Path, cfg: Settings, project: str, projects: dict[str, dict[str, str]]) -> None:
    newer = _ticket(project, "Checkout v2")
    older = _ticket(project, "Checkout v1")
    tickets.mark_replaced(older, newer, actor="alway")

    plan = discord_bot.ready_plan(projects, tickets=f"{older},{newer}", settings=cfg)

    assert _ids(plan) == [newer]
    assert f"superseded by #{newer}" in _skipped(plan)[older]


def test_a_duplicate_of_an_open_ticket_is_skipped_with_the_reason(
        db: Path, cfg: Settings, project: str, projects: dict[str, dict[str, str]]) -> None:
    original = _ticket(project, "Login", status=tickets.IN_PROGRESS)
    copy = _ticket(project, "Login (again)")
    tickets.mark_replaced(copy, original, actor="alway", duplicate=True)

    plan = discord_bot.ready_plan(projects, tickets=str(copy), settings=cfg)

    assert copy not in _ids(plan)
    assert f"duplicate of #{original}" in _skipped(plan)[copy]


def test_a_duplicate_of_a_rejected_ticket_is_not_skipped(
        db: Path, cfg: Settings, project: str, projects: dict[str, dict[str, str]]) -> None:
    dropped = _ticket(project, "Login", status=tickets.REJECTED)
    copy = _ticket(project, "Login (again)")
    tickets.mark_replaced(copy, dropped, actor="alway", duplicate=True)

    plan = discord_bot.ready_plan(projects, tickets=str(copy), settings=cfg)

    assert _ids(plan) == [copy]


def test_a_ticket_that_waits_on_a_rejected_ticket_is_skipped_with_the_reason(
        db: Path, cfg: Settings, project: str, projects: dict[str, dict[str, str]]) -> None:
    dead = _ticket(project, "Old schema", status=tickets.REJECTED)
    direct = _ticket(project, "API", depends_on=[dead])
    indirect = _ticket(project, "UI", depends_on=[direct])

    plan = discord_bot.ready_plan(projects, tickets=f"{direct},{indirect}", settings=cfg)

    assert _ids(plan) == []
    assert f"waits on rejected #{dead}" in _skipped(plan)[direct]
    assert f"waits on rejected #{dead}" in _skipped(plan)[indirect]


@pytest.mark.parametrize("status", [
    tickets.READY, tickets.IN_PROGRESS, tickets.IN_REVIEW, tickets.DONE,
    tickets.SHIPPED,
])
def test_a_ticket_already_ready_or_later_is_skipped_with_the_reason(
        db: Path, cfg: Settings, project: str,
        projects: dict[str, dict[str, str]], status: str) -> None:
    ticket_id = _ticket(project, "Already moving", status=status)
    plan = discord_bot.ready_plan(projects, tickets=str(ticket_id), settings=cfg)

    assert _ids(plan) == []
    assert f"already {status}" in _skipped(plan)[ticket_id]
    assert _status(ticket_id) == status


def test_an_unknown_ticket_id_is_skipped_rather_than_crashing(
        db: Path, cfg: Settings, project: str, projects: dict[str, dict[str, str]]) -> None:
    real = _ticket(project, "Cart page")
    plan = discord_bot.ready_plan(projects, tickets=f"{real}, 9999", settings=cfg)
    assert _ids(plan) == [real]
    assert "no such ticket" in discord_bot.render_ready_plan(plan)


# ── Criterion 4: the autopilot and cap warnings ─────────────────────────────────

def test_it_warns_that_autopilot_will_start_the_tickets_at_once(
        db: Path, cfg: Settings, project: str, projects: dict[str, dict[str, str]]) -> None:
    ticket_id = _ticket(project, "Cart page")
    autopilot.set_enabled(project, True, actor="alway", settings=cfg)

    plan = discord_bot.ready_plan(projects, tickets=str(ticket_id), settings=cfg)

    text = " ".join(plan.warnings).lower()
    assert "autopilot is on" in text and "at once" in text
    assert "autopilot is on" in discord_bot.render_ready_plan(plan).lower()


def test_it_warns_when_the_total_is_more_than_the_rest_of_todays_cap(
        db: Path, cfg: Settings, project: str, projects: dict[str, dict[str, str]]) -> None:
    autopilot.set_cap(project, 20.0, actor="alway", settings=cfg)
    first = _ticket(project, "Cart page")
    second = _ticket(project, "Checkout page")

    plan = discord_bot.ready_plan(projects, tickets=f"{first},{second}", settings=cfg)

    text = " ".join(plan.warnings)
    assert "cap" in text and "$30.00" in text and "$20.00" in text


def test_no_warning_when_autopilot_is_off_and_the_cap_covers_it(
        db: Path, cfg: Settings, project: str, projects: dict[str, dict[str, str]]) -> None:
    ticket_id = _ticket(project, "Cart page")
    plan = discord_bot.ready_plan(projects, tickets=str(ticket_id), settings=cfg)
    assert plan.warnings == []


def test_with_autopilot_on_the_approved_ticket_starts_at_once(
        db: Path, cfg: Settings, project: str,
        projects: dict[str, dict[str, str]], launched: list[list[str]]) -> None:
    ticket_id = _ticket(project, "Cart page")
    autopilot.set_enabled(project, True, actor="alway", settings=cfg)

    plan = discord_bot.ready_plan(projects, tickets=str(ticket_id), settings=cfg)
    _approve(plan, "alway", cfg)

    assert _status(ticket_id) == tickets.IN_PROGRESS
    assert any(str(ticket_id) in cmd for cmd in launched)


# ── Criterion 5: more than 8 tickets needs a second confirmation ────────────────

def test_more_than_eight_tickets_needs_a_second_confirmation(
        db: Path, cfg: Settings, project: str, projects: dict[str, dict[str, str]]) -> None:
    ids = [_ticket(project, f"Ticket {n}", area="Engine") for n in range(9)]
    plan = discord_bot.ready_plan(projects, project="shop", area="Engine", settings=cfg)
    assert len(plan.approve) == 9

    confirmation = discord_bot.ReadyConfirmation(plan, settings=cfg)
    first = confirmation.click("alway")

    assert not confirmation.done
    assert "9" in first
    assert all(_status(i) == tickets.BACKLOG for i in ids)

    confirmation.click("alway")
    assert confirmation.done
    assert all(_status(i) == tickets.READY for i in ids)


def test_eight_tickets_need_only_one_confirmation(
        db: Path, cfg: Settings, project: str, projects: dict[str, dict[str, str]]) -> None:
    ids = [_ticket(project, f"Ticket {n}", area="Engine") for n in range(8)]
    plan = discord_bot.ready_plan(projects, project="shop", area="Engine", settings=cfg)

    confirmation = discord_bot.ReadyConfirmation(plan, settings=cfg)
    confirmation.click("alway")

    assert confirmation.done
    assert all(_status(i) == tickets.READY for i in ids)


def test_a_large_selection_says_so_in_the_preview(
        db: Path, cfg: Settings, project: str, projects: dict[str, dict[str, str]]) -> None:
    for n in range(9):
        _ticket(project, f"Ticket {n}", area="Engine")
    plan = discord_bot.ready_plan(projects, project="shop", area="Engine", settings=cfg)
    assert "confirm twice" in discord_bot.render_ready_plan(plan)


# ── Criterion 6: an approved ticket with no area gets an offer to set one ───────

def test_the_reply_offers_an_area_for_an_approved_ticket_without_one(
        db: Path, cfg: Settings, project: str, projects: dict[str, dict[str, str]]) -> None:
    _ticket(project, "Parser", area="Engine")
    homeless = _ticket(project, "Cart page")

    plan = discord_bot.ready_plan(projects, tickets=str(homeless), settings=cfg)
    reply = _approve(plan, "alway", cfg)

    assert f"/area ticket_id:{homeless}" in reply
    assert "Engine" in reply  # the areas already in use are suggested


def test_no_area_offer_when_every_approved_ticket_has_one(
        db: Path, cfg: Settings, project: str, projects: dict[str, dict[str, str]]) -> None:
    placed = _ticket(project, "Parser", area="Engine")
    plan = discord_bot.ready_plan(projects, tickets=str(placed), settings=cfg)
    reply = _approve(plan, "alway", cfg)
    assert "/area" not in reply


# ── Criterion 7: the Discord user is the actor of every move ────────────────────

def test_each_move_records_the_discord_user_as_the_actor(
        db: Path, cfg: Settings, project: str, projects: dict[str, dict[str, str]]) -> None:
    first = _ticket(project, "Cart page")
    second = _ticket(project, "Checkout page")

    plan = discord_bot.ready_plan(projects, tickets=f"{first},{second}", settings=cfg)
    _approve(plan, "alway_discord", cfg)

    for ticket_id in (first, second):
        readied = [e for e in tickets.events(ticket_id)
                   if e["to_status"] == tickets.READY]
        assert readied and readied[-1]["actor"] == "alway_discord"


def test_a_ticket_that_moved_after_the_preview_is_reported_not_forced(
        db: Path, cfg: Settings, project: str, projects: dict[str, dict[str, str]]) -> None:
    ticket_id = _ticket(project, "Cart page")
    plan = discord_bot.ready_plan(projects, tickets=str(ticket_id), settings=cfg)
    tracker.set_ticket_status(ticket_id, tickets.BACKLOG, tickets.READY, "other", "raced")

    reply = _approve(plan, "alway", cfg)

    assert f"#{ticket_id}" in reply and "not approved" in reply.lower()
