"""The user view of a ticket: name, summary and checks — not the agent prompt.

Discord, MCP replies and the CLI are read by people. They show what a ticket
is called, what it is for and when it is done. The agent prompt (the
``description``) is shown only to somebody who asks for it.
"""
from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console
from typer.testing import CliRunner

from eng_crew import cli, dispatch, notify, tickets, tracker

NAME = "Runs table pages"
SUMMARY = "The runs table shows twenty rows."
TITLE = "Paginate the runs listing backend"
PROMPT = "ZZPROMPT use LIMIT and OFFSET in the tracker"
CHECK = "- the table shows 20 rows"


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "view.db")
    tracker.close_connection()
    tracker._init_db()
    yield tmp_path
    tracker.close_connection()


@pytest.fixture
def project(tmp_path: Path) -> str:
    root = tmp_path / "proj"
    root.mkdir()
    return str(root)


@pytest.fixture
def ticket_id(db: Path, project: str) -> int:
    return tracker.add_backlog_item(
        TITLE, PROMPT, project, "", acceptance_criteria=CHECK,
        name=NAME, summary=SUMMARY,
    )


@pytest.fixture
def wide(monkeypatch: pytest.MonkeyPatch) -> None:
    """A terminal wide enough that a table does not wrap the text under test."""
    monkeypatch.setattr(cli, "console", Console(width=250))


def _cli(*args: str) -> str:
    result = CliRunner().invoke(cli.app, list(args))
    assert result.exit_code == 0, result.output
    return result.output


def _user_view(text: str) -> None:
    assert NAME in text
    assert SUMMARY in text
    assert "ZZPROMPT" not in text


def _discord() -> Any:
    return pytest.importorskip("eng_crew.discord_bot",
                               reason="discord library not installed")


class _Followup:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, content: str = "", *, embed: Any = None, **_: Any) -> None:
        if embed is not None:
            self.sent.append(f"{embed.title}\n{embed.description}")
        else:
            self.sent.append(content)


class _Response:
    def __init__(self, followup: _Followup) -> None:
        self._followup = followup

    async def defer(self, **_: Any) -> None:
        return None

    async def send_message(self, content: str = "", **kwargs: Any) -> None:
        await self._followup.send(content, **kwargs)


class _Interaction:
    def __init__(self) -> None:
        self.followup = _Followup()
        self.response = _Response(self.followup)

    @property
    def text(self) -> str:
        return "\n".join(self.followup.sent)


# ── Discord, MCP replies and the CLI show the name and summary ──────────────


def test_discord_shows_the_name_and_summary(ticket_id: int, project: str) -> None:
    bot = _discord()
    cfg = {"name": "Demo", "path": project}

    interaction = _Interaction()
    asyncio.run(bot.cmd_ticket.callback(interaction, ticket_id))
    _user_view(interaction.text)
    assert CHECK in interaction.text

    _user_view("\n".join(bot.render_backlog(cfg)))
    _user_view("\n".join(bot.queue_lines(cfg)))
    _user_view("\n".join(bot.render_roadmap(cfg)))
    _user_view(bot.render_ready_plan(
        bot.ready_plan({"demo": cfg}, tickets=str(ticket_id))))


def test_a_retry_card_shows_the_name_and_summary(ticket_id: int) -> None:
    bot = _discord()
    for status in (tickets.READY, tickets.IN_PROGRESS, tickets.REJECTED):
        tickets.move(ticket_id, status, "tester")

    _user_view(bot.retry_preview(ticket_id)[1])


def test_a_notification_shows_the_name_and_summary(ticket_id: int) -> None:
    ticket = tracker.get_backlog_item(ticket_id)
    assert ticket is not None

    _user_view(notify.compose(ticket, notify.DONE)["content"])


def test_a_ticket_card_shows_name_summary_and_checks(db: Path, project: str) -> None:
    bot = _discord()
    proposal = {"title": TITLE, "name": NAME, "summary": SUMMARY,
                "description": PROMPT, "acceptance_criteria": [CHECK[2:]]}

    embed = bot._proposal_embed(proposal)
    card = f"{embed.title}\n{embed.description}"
    _user_view(card)
    assert CHECK[2:] in card

    filed = bot.accept_proposal({"name": "Demo", "path": project}, proposal)
    _user_view(filed)
    assert CHECK[2:] in filed


def test_mcp_replies_show_the_name_and_summary(
    ticket_id: int, project: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mcp_server = pytest.importorskip("eng_crew.mcp_server")
    monkeypatch.setattr(
        dispatch, "dispatch_task",
        lambda *a, **k: dispatch.Dispatch(
            True, f"building ticket {ticket_id}", ticket_id=ticket_id,
            started=True, criteria_source="given"),
    )

    shown = mcp_server.show_ticket(ticket_id)
    _user_view(shown)
    assert CHECK in shown

    _user_view(mcp_server.list_tickets(project))

    dispatched = mcp_server.run_task(project, PROMPT, CHECK)
    _user_view(dispatched)
    assert CHECK in dispatched


def test_the_cli_shows_the_name_and_summary(
    ticket_id: int, project: str, wide: None,
) -> None:
    _user_view(_cli("queue", project))
    _user_view(_cli("roadmap", project))
    shown = _cli("show", str(ticket_id))
    _user_view(shown)
    assert CHECK in shown


def test_the_run_list_shows_the_ticket_name_not_the_task(
    ticket_id: int, project: str,
) -> None:
    bot = _discord()
    ticket = tracker.get_backlog_item(ticket_id)
    assert ticket is not None
    # A short name and summary leave room in a cut task for the agent prompt.
    tracker.create_run("Go\n\nOk.\n\nZZPROMPT secret", project, ticket_id=ticket_id)

    interaction = _Interaction()
    asyncio.run(bot.cmd_status.callback(interaction))

    assert NAME in interaction.text
    assert "ZZPROMPT" not in interaction.text


# ── The agent prompt shows only when you ask for it ─────────────────────────


def test_discord_shows_the_agent_prompt_on_request(ticket_id: int) -> None:
    bot = _discord()
    interaction = _Interaction()

    asyncio.run(bot.cmd_ticket.callback(interaction, ticket_id, prompt=True))

    assert PROMPT in interaction.text


def test_a_long_agent_prompt_is_sent_whole_in_parts(db: Path, project: str) -> None:
    bot = _discord()
    prompt = "\n".join(f"step {i}: " + "x" * 60 for i in range(150)) + "\nTHE END"
    long_id = tracker.add_backlog_item(TITLE, prompt, project, "")
    interaction = _Interaction()

    asyncio.run(bot.cmd_ticket.callback(interaction, long_id, prompt=True))

    assert "step 0:" in interaction.text and "THE END" in interaction.text
    assert all(len(part) <= 4200 for part in interaction.followup.sent)


def test_a_ticket_card_shows_the_agent_prompt_on_request(db: Path, project: str) -> None:
    bot = _discord()
    proposal = {"title": TITLE, "description": PROMPT, "acceptance_criteria": []}
    interaction = _Interaction()

    async def press() -> None:
        view = bot.IdeateBuildView({"path": project}, proposal)
        button = next(b for b in view.children if "prompt" in str(b.label).lower())
        await button.callback(interaction)

    asyncio.run(press())

    assert PROMPT in interaction.text
    assert tracker.list_project_tickets(project) == []


def test_mcp_shows_the_agent_prompt_on_request(ticket_id: int) -> None:
    mcp_server = pytest.importorskip("eng_crew.mcp_server")

    assert PROMPT in mcp_server.show_ticket(ticket_id, agent_prompt=True)
    assert PROMPT not in mcp_server.show_ticket(ticket_id)


def test_the_cli_shows_the_agent_prompt_on_request(ticket_id: int, wide: None) -> None:
    assert PROMPT in _cli("show", str(ticket_id), "--prompt")
    assert PROMPT not in _cli("show", str(ticket_id))


# ── Summaries never cost a reply its tickets ────────────────────────────────


def test_a_full_roadmap_keeps_every_card_before_its_summaries(db: Path, project: str) -> None:
    bot = _discord()
    ids = [
        tracker.add_backlog_item(
            f"card {i}", PROMPT, project, "", priority=i, name=f"Card {i}",
            summary="A long summary. ".replace(". ", ", ") * 12,
        )
        for i in range(30)
    ]

    _, body = bot.render_roadmap({"name": "Demo", "path": project})

    assert all(f"`#{i}`" in body for i in ids)
    assert all(f"Card {n}" in body for n in range(30))
    assert len(body) < 4096
