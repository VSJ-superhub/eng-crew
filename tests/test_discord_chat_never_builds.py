"""Discord chat never builds, and a command or an operation is never a build ticket.

On 2026-12-11 the text `/autopilot project:eng-crew state:on` reached the
Manager as free text twice. Typed into the channel instead of picked from the
slash menu, it named a project and read as a directive, so the bot offered its
one-click Run card; the Manager drafted a ticket for "switching autopilot on",
the ticket was built, changed no code and was rejected by the red phase — and
each failed run switched autopilot back off. Tickets #100874 and #100876.

What is pinned here:

  * a message that starts with a slash command is answered with that command,
    filled in from the text, and goes nowhere else;
  * the Manager decides whether a request needs code before it drafts anything —
    an operation an existing command does, or behaviour that already exists, is
    an answer and not a ticket;
  * chat is read-only: no message text, with or without a project name, starts
    a build. A build starts from `/build`, `/retry ... build:true`, or autopilot.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import pathlib
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from eng_crew import dispatch, manager, tickets, tracker
from eng_crew.config import Settings
from eng_crew.providers.base import LLMResult

discord_bot = pytest.importorskip(
    "eng_crew.discord_bot", reason="discord.py not installed (optional [discord] extra)"
)


# ── the real texts of #100874 and #100876 ───────────────────────────────────────

#: What was typed into the channel, both times.
REAL_REQUEST = "/autopilot project:eng-crew state:on"

#: What the Manager drafted from it, as stored on the two tickets.
TICKET_100874 = {
    "title": "Switch autopilot on for the eng-crew project",
    "description": (
        "The task is the Discord command `/autopilot project:eng-crew state:on`. "
        "Turn on the per-project autopilot switch (`projects.autopilot_enabled`) "
        "for the eng-crew project at C:/Users/alway/Projects/eng-crew. Do this "
        "through the existing path (`eng-crew autopilot <path> on`, i.e. "
        "`autopilot.set_enabled`). Add no new feature and change no code unless "
        "that path is broken."
    ),
    "acceptance_criteria": [
        "`autopilot.enabled('C:/Users/alway/Projects/eng-crew')` returns True, and "
        "`eng-crew autopilot <eng-crew path>` with no argument reports autopilot is "
        "on for the project.",
        "Switching it on starts no build, approves no `backlog` ticket and merges "
        "or pushes nothing.",
    ],
    "rationale": (
        "`eng_crew/autopilot.py` `set_enabled` already sets "
        "`projects.autopilot_enabled`, so the task is to use that switch for this "
        "project, not to build anything new."
    ),
}
TICKET_100876 = {
    "title": "Switch autopilot on for the eng-crew project",
    "description": (
        "The task text is the Discord command `/autopilot project:eng-crew state:on`, "
        "which was dispatched as free text. Switch autopilot on for the registered "
        "eng-crew project (`C:/Users/alway/Projects/eng-crew`) through the existing "
        "path, `autopilot.set_enabled` (CLI `eng-crew autopilot <path> on`). Do not "
        "change autopilot behaviour."
    ),
    "acceptance_criteria": [
        "After the work, `eng_crew.autopilot.state('C:/Users/alway/Projects/eng-crew')` "
        "returns `enabled: True` and `registered: True`.",
        "No source file under `eng_crew/` changes, and the existing autopilot tests "
        "still pass.",
    ],
    "rationale": (
        "`eng_crew/autopilot.py` already provides `set_enabled`/`state`, so the "
        "request is an operational switch with no new feature to build."
    ),
}


def _ticket_block(payload: dict[str, Any]) -> str:
    return "```ticket\n" + json.dumps(payload) + "\n```"


# ── fixtures ────────────────────────────────────────────────────────────────────

@pytest.fixture
def db(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[pathlib.Path]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "chat.db")
    tracker.close_connection()
    tracker._init_db()
    yield tmp_path
    tracker.close_connection()


@pytest.fixture
def project(tmp_path: pathlib.Path) -> str:
    root = tmp_path / "eng-crew"
    root.mkdir()
    return str(root)


@pytest.fixture
def projects(monkeypatch: pytest.MonkeyPatch, project: str,
             tmp_path: pathlib.Path) -> dict[str, dict[str, str]]:
    other = tmp_path / "demo"
    other.mkdir()
    table = {
        "eng-crew": {"name": "eng-crew", "path": project},
        "demo": {"name": "demo", "path": str(other)},
    }
    monkeypatch.setattr(discord_bot, "load_projects", lambda: table)
    return table


class Tripwire:
    """Every way a build can start, recorded instead of run."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def hook(self, monkeypatch: pytest.MonkeyPatch) -> Tripwire:
        def trip(name: str) -> Callable[..., Any]:
            def _f(*a: Any, **kw: Any) -> Any:
                self.calls.append(name)
                raise AssertionError(f"chat started a build through {name}")
            return _f

        monkeypatch.setattr(dispatch, "dispatch_task", trip("dispatch.dispatch_task"))
        monkeypatch.setattr(dispatch, "build_ticket", trip("dispatch.build_ticket"))
        monkeypatch.setattr(dispatch, "_claim_and_launch", trip("dispatch._claim_and_launch"))
        monkeypatch.setattr("eng_crew.dispatch.subprocess.Popen", trip("subprocess.Popen"))
        return self


@pytest.fixture
def tripwire(monkeypatch: pytest.MonkeyPatch) -> Tripwire:
    return Tripwire().hook(monkeypatch)


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The Manager's and the discussion agent's model. Set .reply; count .prompts.

    By default it answers with the very ticket the Manager drafted for #100874,
    so a test shows that even a model that would write the ticket cannot make
    chat build it.
    """
    from eng_crew import discuss as discuss_mod

    class Model:
        def __init__(self) -> None:
            self.reply = _ticket_block(TICKET_100874)
            self.prompts: list[str] = []
            self.discussed: list[str] = []

        def __call__(self, provider: str, model: str, prompt: str,
                     **kwargs: Any) -> LLMResult:
            self.prompts.append(prompt)
            return LLMResult(text=self.reply, provider=provider, model=model)

    m = Model()
    monkeypatch.setattr(manager, "call_llm", m)

    def _discuss(text: str, history: Any = None, **kw: Any) -> Any:
        m.discussed.append(text)
        return discuss_mod.DiscussReply(reply="An answer.") if hasattr(
            discuss_mod, "DiscussReply") else type("R", (), {"reply": "An answer."})()

    monkeypatch.setattr(discuss_mod, "discuss", _discuss)
    return m


# ── a fake Discord message ──────────────────────────────────────────────────────

class _Typing:
    async def __aenter__(self) -> _Typing:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class FakeChannel:
    def __init__(self, cid: int = 4242):
        self.id = cid
        self.sent: list[dict[str, Any]] = []

    def typing(self) -> _Typing:
        return _Typing()

    async def send(self, content: Any = None, **kw: Any) -> None:
        self.sent.append({"content": content, **kw})


class FakeUser:
    def __init__(self, uid: int, bot: bool = False, name: str = "sylvanballwin"):
        self.id = uid
        self.bot = bot
        self.name = name


BOT_USER = FakeUser(1000, bot=True, name="eng-crew")


class FakeMessage:
    def __init__(self, text: str, channel: FakeChannel | None = None):
        self.content = f"<@{BOT_USER.id}> {text}"
        self.author = FakeUser(7)
        self.mentions = [BOT_USER]
        self.channel = channel or FakeChannel()
        self.replies: list[dict[str, Any]] = []

    async def reply(self, content: Any = None, **kw: Any) -> None:
        self.replies.append({"content": content, **kw})

    def everything_said(self) -> str:
        out = []
        for item in self.replies + self.channel.sent:
            out.append(str(item.get("content") or ""))
            embed = item.get("embed")
            if embed is not None:
                out.append(str(embed.title or ""))
                out.append(str(embed.description or ""))
        return "\n".join(out)

    def views(self) -> list[Any]:
        return [i["view"] for i in self.replies + self.channel.sent if i.get("view") is not None]


@pytest.fixture
def bot_user(monkeypatch: pytest.MonkeyPatch) -> FakeUser:
    monkeypatch.setattr(discord_bot.EngCrewBot, "user", property(lambda self: BOT_USER),
                        raising=False)
    return BOT_USER


def _send(text: str, channel: FakeChannel | None = None, *, press: bool = False) -> FakeMessage:
    """Deliver a message to the bot. With ``press``, then press every button it posted."""
    message = FakeMessage(text, channel)

    async def _deliver() -> None:
        await discord_bot.bot.on_message(message)
        if press:
            for view in message.views():
                for item in list(view.children):
                    await item.callback(FakeInteraction(message.channel))

    asyncio.run(_deliver())
    return message


class _Response:
    async def defer(self, **kw: Any) -> None:
        pass

    async def send_message(self, *a: Any, **kw: Any) -> None:
        pass

    async def edit_message(self, *a: Any, **kw: Any) -> None:
        pass


class FakeInteraction:
    """What a button press hands its callback."""

    def __init__(self, channel: FakeChannel):
        self.channel = channel
        self.user = FakeUser(7)
        self.response = _Response()

    async def edit_original_response(self, *a: Any, **kw: Any) -> None:
        pass


# ── 1. a slash command typed as text is answered with the slash command ─────────

def test_a_typed_slash_command_is_answered_with_the_command_and_sent_nowhere(
    db: pathlib.Path, projects: dict[str, dict[str, str]], bot_user: FakeUser,
    model: Any, tripwire: Tripwire,
) -> None:
    message = _send(REAL_REQUEST)

    said = message.everything_said()
    assert "`/autopilot project:eng-crew state:on`" in said
    assert model.prompts == [], "the Manager was asked about a slash command"
    assert model.discussed == [], "the discussion agent was asked about a slash command"
    assert tripwire.calls == []
    assert tracker.list_project_tickets(projects["eng-crew"]["path"]) == []
    assert message.views() == [], "a slash command typed as text got a card"


def test_the_reply_fills_the_command_in_from_the_text() -> None:
    reply = discord_bot.slash_command_reply("/build 12")
    assert reply is not None and "`/build ticket_id:12`" in reply

    reply = discord_bot.slash_command_reply("/autopilot eng-crew on")
    assert reply is not None and "`/autopilot project:eng-crew state:on`" in reply

    reply = discord_bot.slash_command_reply("autopilot project:eng-crew state:off")
    assert reply is not None and "`/autopilot project:eng-crew state:off`" in reply

    # Free text that merely starts with a word a command is named after is not one.
    assert discord_bot.slash_command_reply("build a logout button") is None
    assert discord_bot.slash_command_reply("add a /retry command") is None


def test_a_typed_slash_command_in_ideation_mode_skips_the_manager_too(
    db: pathlib.Path, projects: dict[str, dict[str, str]], bot_user: FakeUser,
    model: Any, tripwire: Tripwire, monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel = FakeChannel(cid=9001)
    monkeypatch.setitem(discord_bot._ideate_mode, channel.id, True) \
        if isinstance(discord_bot._ideate_mode, dict) else discord_bot._ideate_mode.add(channel.id)
    monkeypatch.setitem(discord_bot._ideate_project, channel.id, projects["eng-crew"])
    try:
        message = _send(REAL_REQUEST, channel)
    finally:
        if not isinstance(discord_bot._ideate_mode, dict):
            discord_bot._ideate_mode.discard(channel.id)

    assert "`/autopilot project:eng-crew state:on`" in message.everything_said()
    assert model.prompts == []
    assert tripwire.calls == []


# ── 2. the Manager names the command for an operation and drafts no ticket ──────

OPERATIONS = [
    ("switch autopilot on for the eng-crew project", "/autopilot"),
    ("turn off autopilot on demo", "/autopilot"),
    ("raise the budget of ticket 12 to $40", "/budget"),
    ("retry ticket 12", "/retry"),
    ("build ticket #12", "/build"),
    ("ship ticket 12", "/move"),
    ("move ticket 12 to ready", "/move"),
]


@pytest.mark.parametrize("text,command", OPERATIONS)
def test_the_manager_names_the_command_for_an_operation_and_drafts_no_ticket(
    db: pathlib.Path, model: Any, project: str, text: str, command: str,
) -> None:
    reply = manager.assess(text, project)

    assert reply.proposal is None
    assert reply.decision == manager.DECISION_COMMAND
    assert command in reply.command and command in reply.reply
    with pytest.raises(manager.NoCodeChange) as raised:
        manager.draft_ticket(text, project)
    assert command in str(raised.value)


def test_the_manager_decides_before_it_drafts(model: Any, project: str) -> None:
    """The decision is part of the prompt the Manager works from, every time."""
    model.reply = _ticket_block({"title": "Add a logout button", "description": "d",
                                 "acceptance_criteria": ["a user can log out"]})
    reply = manager.assess("add a logout button to the dashboard", project)

    assert reply.decision == manager.DECISION_CODE
    assert reply.proposal and reply.proposal["title"] == "Add a logout button"
    prompt = model.prompts[-1]
    assert "needs a code change" in prompt
    assert "```no_ticket" in prompt
    for command in ("/autopilot", "/budget", "/retry", "/build", "/move"):
        assert command in prompt, f"the Manager is not told about {command}"


def test_the_manager_can_answer_with_an_existing_command_instead_of_a_ticket(
    model: Any, project: str,
) -> None:
    model.reply = (
        "There is a command for that.\n\n```no_ticket\n"
        + json.dumps({"decision": "command", "command": "/triage ticket_id:9",
                      "reason": "triage already diagnoses a failed ticket"})
        + "\n```"
    )
    reply = manager.assess("tell me why ticket 9 failed and what to do", project)

    assert reply.proposal is None
    assert reply.decision == manager.DECISION_COMMAND
    assert "/triage ticket_id:9" in reply.reply


# ── 3. behaviour that already exists is pointed at, not ticketed ────────────────

def test_behaviour_that_already_exists_is_pointed_at_and_drafts_no_ticket(
    model: Any, project: str,
) -> None:
    model.reply = (
        "```no_ticket\n"
        + json.dumps({"decision": "exists",
                      "where": "eng_crew/autopilot.py set_enabled",
                      "reason": "the per-project switch is already there"})
        + "\n```\n" + _ticket_block(TICKET_100874)
    )
    reply = manager.assess("let a project's queue pull its own next ticket", project)

    assert reply.proposal is None, "a ticket was drafted for behaviour that exists"
    assert reply.decision == manager.DECISION_EXISTS
    assert "eng_crew/autopilot.py set_enabled" in reply.reply
    with pytest.raises(manager.NoCodeChange, match="eng_crew/autopilot.py"):
        manager.draft_ticket("let a project's queue pull its own next ticket", project)

    chat = manager.chat("let a project's queue pull its own next ticket", [], project)
    assert chat.proposal is None
    assert "eng_crew/autopilot.py set_enabled" in chat.reply


# ── 4. chat is read-only ────────────────────────────────────────────────────────

def test_a_directive_gets_the_managers_answer_and_a_card_to_file_never_a_build(
    db: pathlib.Path, projects: dict[str, dict[str, str]], bot_user: FakeUser,
    model: Any, tripwire: Tripwire,
) -> None:
    model.reply = "This needs code.\n\n" + _ticket_block({
        "title": "Add a logout button", "description": "a logout button",
        "acceptance_criteria": ["a signed-in user can log out"],
    })
    message = _send("eng-crew add a logout button")

    assert len(model.prompts) == 1, "the directive did not go to the Manager first"
    views = message.views()
    assert len(views) == 1 and isinstance(views[0], discord_bot.IdeateBuildView)
    assert tripwire.calls == []
    # The card files nothing until somebody presses it, and pressing it files a
    # backlog ticket — it still builds nothing.
    assert tracker.list_project_tickets(projects["eng-crew"]["path"]) == []
    discord_bot.accept_proposal(projects["eng-crew"], views[0]._proposal)
    rows = tracker.list_project_tickets(projects["eng-crew"]["path"])
    assert [r["status"] for r in rows] == [tickets.BACKLOG]
    assert tripwire.calls == []


def test_a_directive_the_manager_says_needs_no_code_gets_no_card(
    db: pathlib.Path, projects: dict[str, dict[str, str]], bot_user: FakeUser,
    model: Any, tripwire: Tripwire,
) -> None:
    model.reply = "```no_ticket\n" + json.dumps(
        {"decision": "exists", "where": "eng_crew/discord_bot.py cmd_status"}) + "\n```"
    message = _send("eng-crew show me the recent runs")

    assert "eng_crew/discord_bot.py cmd_status" in message.everything_said()
    assert message.views() == []
    assert tripwire.calls == []


# ── 5. a build starts only from an explicit action ──────────────────────────────

def test_the_only_discord_commands_that_build_are_build_and_retry_with_build() -> None:
    names = {c.name for c in discord_bot.bot.tree.get_commands()}
    assert {"build", "retry", "autopilot"} <= names
    retry = discord_bot.bot.tree.get_command("retry")
    assert "build" in {p.name for p in retry.parameters}

    src = pathlib.Path(discord_bot.__file__).read_text(encoding="utf-8")
    # Free-text dispatch is gone from the bot: it files and builds in one go.
    assert "dispatch_task" not in src
    # Only build_reply reaches dispatch.build_ticket, and only /build (directly)
    # and /retry (through its Retry button's retry_reply, when build:true)
    # reach build_reply.
    assert src.count("dispatch.build_ticket(") == 1
    assert "build_reply(" in inspect.getsource(discord_bot.retry_reply)
    assert "retry_reply" in inspect.getsource(discord_bot.RetryView)
    callers = [c.name for c in discord_bot.bot.tree.get_commands()
               if any(f in inspect.getsource(c.callback)
                      for f in ("build_reply", "retry_reply", "RetryView"))]
    assert sorted(callers) == ["build", "retry"]
    for name in ("on_message", "_handle_discuss", "_handle_ideate"):
        fn = getattr(discord_bot.EngCrewBot, name, None) or getattr(discord_bot, name)
        assert "build_reply" not in inspect.getsource(fn)
        assert "build_ticket" not in inspect.getsource(fn)


def test_retry_without_build_readies_the_ticket_and_starts_nothing(
    db: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = Settings(wip_limit=3, ticket_budget_usd=15.0)
    ticket_id = tracker.add_backlog_item(
        title="Rejected work", description="d", project_path="/p", claude_md_path="",
        priority=50, acceptance_criteria="- it works", created_by="planner",
    )
    # A failed run rejected it (a person's rejection is refused by eng_crew.retry).
    tracker.set_ticket_status(ticket_id, tickets.BACKLOG, tickets.REJECTED, "queue",
                              "run 1 finished as failed")
    built: list[int] = []

    def _build_reply(tid: int, actor: str, settings: Any = None) -> str:
        built.append(tid)
        return "🚀 built"

    monkeypatch.setattr(discord_bot, "build_reply", _build_reply)

    reply = discord_bot.retry_reply(ticket_id, "sylvanballwin", build=False, settings=cfg)
    item = tracker.get_backlog_item(ticket_id)
    assert item is not None and item["status"] == tickets.READY
    assert built == [] and "/build" in reply

    tracker.set_ticket_status(ticket_id, tickets.READY, tickets.REJECTED, "queue",
                              "run 2 finished as failed")
    discord_bot.retry_reply(ticket_id, "sylvanballwin", build=True, settings=cfg)
    assert built == [ticket_id]


# ── 6. the one-click Run card is gone ───────────────────────────────────────────

def test_the_one_click_run_card_is_removed() -> None:
    assert not hasattr(discord_bot, "ConfirmView")
    assert not hasattr(discord_bot, "_post_confirm")
    assert not hasattr(discord_bot, "task_reply")


def test_slash_task_goes_to_the_manager_and_shows_a_ticket_card(
    db: pathlib.Path, projects: dict[str, dict[str, str]], model: Any, tripwire: Tripwire,
) -> None:
    model.reply = _ticket_block({"title": "Add a logout button", "description": "d",
                                 "acceptance_criteria": ["a user can log out"]})

    sent: list[dict[str, Any]] = []

    class Response:
        def __init__(self) -> None:
            self.deferred = False

        async def defer(self, **kw: Any) -> None:
            self.deferred = True

        async def send_message(self, *a: Any, **kw: Any) -> None:
            sent.append(kw | {"content": a[0] if a else kw.get("content")})

    class Followup:
        async def send(self, content: Any = None, **kw: Any) -> None:
            sent.append({"content": content, **kw})

    class Interaction:
        def __init__(self) -> None:
            self.response = Response()
            self.followup = Followup()
            self.user = FakeUser(7)
            self.channel = FakeChannel()

    interaction = Interaction()

    asyncio.run(discord_bot.cmd_task.callback(interaction, "eng-crew", "add a logout button"))

    assert len(model.prompts) == 1
    views = [s["view"] for s in sent + interaction.channel.sent if s.get("view") is not None]
    assert views and all(isinstance(v, discord_bot.IdeateBuildView) for v in views)
    assert tripwire.calls == []


# ── 7. no message text can start a build ────────────────────────────────────────

MESSAGES = [
    REAL_REQUEST,
    "/build ticket_id:1",
    "/retry ticket_id:1 build:true",
    "/move ticket_id:1 status:ready",
    "build ticket 1",
    "eng-crew build ticket 1",
    "eng-crew add a logout button",
    "add a logout button",
    "eng-crew run it",
    "🚀 Run it",
    "demo ship it now",
    "eng-crew retry 1 build:true",
    "how does eng-crew handle auth?",
    "switch autopilot on for eng-crew",
    "eng-crew switch autopilot on",
    "",
]


def test_no_message_text_starts_a_build(
    db: pathlib.Path, projects: dict[str, dict[str, str]], bot_user: FakeUser,
    model: Any, tripwire: Tripwire,
) -> None:
    """Every text, in plain chat and in ideation mode, with every button pressed.

    One test over the whole list, not one per text: the claim is that *no*
    message can build, and it fails as soon as any one of them does.
    """
    path = projects["eng-crew"]["path"]
    ready = tracker.add_backlog_item(
        title="Waiting to be built", description="d", project_path=path,
        claude_md_path="", priority=50, acceptance_criteria="- it works",
        created_by="planner",
    )
    tracker.set_ticket_status(ready, tickets.BACKLOG, tickets.READY, "sylvanballwin", "setup")

    builders: list[str] = []
    for ideating in (False, True):
        channel_id = 5001 if ideating else 5000
        if ideating:
            discord_bot._ideate_mode.add(channel_id)
            discord_bot._ideate_project[channel_id] = projects["eng-crew"]
        try:
            for text in MESSAGES:
                before = len(tripwire.calls)
                # Every button the bot posts is pressed too: a card that builds
                # on one click is a message that builds.
                _send(text, FakeChannel(cid=channel_id), press=True)
                if len(tripwire.calls) > before:
                    builders.append(f"{'ideation' if ideating else 'chat'}: {text!r}")
        finally:
            discord_bot._ideate_mode.discard(channel_id)
            discord_bot._ideate_project.pop(channel_id, None)
            discord_bot._ideate_history.pop(channel_id, None)
            discord_bot._chat_history.pop(channel_id, None)

    assert builders == [], "these messages started a build:\n" + "\n".join(builders)
    item = tracker.get_backlog_item(ready)
    assert item is not None and item["status"] == tickets.READY
    rows = tracker.list_project_tickets(path) + tracker.list_project_tickets(
        projects["demo"]["path"])
    # A card may file a ticket in the backlog; nothing leaves it from chat.
    assert all(r["status"] == tickets.BACKLOG for r in rows if r["id"] != ready)
    for r in rows:
        if r["id"] != ready:
            assert all(e["to_status"] == tickets.BACKLOG for e in tickets.events(r["id"]))


# ── 8. the real texts of #100874 and #100876 do not become tickets ──────────────

@pytest.mark.parametrize("text", [
    REAL_REQUEST,
    TICKET_100874["title"],
    TICKET_100874["description"],
    TICKET_100876["description"],
], ids=["request", "title", "100874", "100876"])
def test_the_real_texts_of_100874_and_100876_do_not_become_tickets(
    db: pathlib.Path, project: str, model: Any, text: str,
) -> None:
    # The model is primed to write #100874 again; the decision must stop it.
    reply = manager.assess(text, project)
    assert reply.proposal is None
    assert reply.decision == manager.DECISION_COMMAND
    assert "/autopilot" in reply.reply

    with pytest.raises(manager.NoCodeChange):
        manager.draft_ticket(text, project)


@pytest.mark.parametrize("text", [REAL_REQUEST, TICKET_100876["description"]])
def test_dispatching_the_real_texts_files_nothing(
    db: pathlib.Path, project: str, model: Any, monkeypatch: pytest.MonkeyPatch, text: str,
) -> None:
    launched: list[Any] = []

    def _popen(cmd: Any, **kw: Any) -> object:
        launched.append(cmd)
        return object()

    monkeypatch.setattr("eng_crew.dispatch.subprocess.Popen", _popen)

    result = dispatch.dispatch_task(project, text, settings=Settings())

    assert not result.ok and result.ticket_id is None
    assert "/autopilot" in result.detail
    assert tracker.list_project_tickets(project) == []
    assert launched == []
