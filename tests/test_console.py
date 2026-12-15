"""The dashboard Console: a live Claude Code session driven from the browser.

The CLI is replaced by a scripted fake that speaks the same stream-json control
protocol (``--permission-prompt-tool stdio``): it asks before a tool runs with a
``can_use_tool`` control request and does nothing until eng-crew answers on its
stdin. So what these tests hold is exactly the promise the Console makes — a
tool does not run until the person answers, silence is a denial, and a closed
browser tab is never a yes.
"""
from __future__ import annotations

import json
import queue
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, TypeVar

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from eng_crew import console, tracker  # noqa: E402

#: A JSON object, as the CLI and eng-crew exchange them.
Json = dict[str, Any]
T = TypeVar("T")

SECRET = "sk-ant-api03-TOPSECRETVALUE0123456789abcdef"


# --- a fake Claude CLI speaking the control protocol --------------------------


class FakeCLI:
    """One turn's `claude -p --input-format stream-json` process.

    On the user's message it starts the turn and asks permission for each tool
    in its script. It runs the tool — reports a tool_result — only once an
    ``allow`` control_response arrives; a ``deny`` becomes an error result.
    Every line eng-crew writes is kept in ``written``.
    """

    def __init__(self, script: list[Json], cost: float, cmd: list[str]) -> None:
        self.cmd = cmd
        self.script = list(script)
        self.cost = cost
        self.written: list[Json] = []
        self._out: queue.Queue[str | None] = queue.Queue()
        self.stdin = _Stdin(self)
        self.stdout = self._lines()
        self.returncode: int | None = None
        self.killed = False
        self._pending: dict[str, Json] = {}

    # the subprocess surface eng-crew uses
    def _lines(self) -> Iterator[str]:
        while True:
            line = self._out.get()
            if line is None:
                self.returncode = 0
                return
            yield line

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode or 0

    def kill(self) -> None:
        self.killed = True
        self._out.put(None)

    terminate = kill

    # what the fake CLI does with each line written to it
    def _emit(self, evt: Json) -> None:
        self._out.put(json.dumps(evt) + "\n")

    def received(self, line: str) -> None:
        msg = json.loads(line)
        self.written.append(msg)
        kind = msg.get("type")
        if kind == "user":
            self._emit({"type": "system", "subtype": "init", "session_id": "sess-1",
                        "model": "claude-sonnet-5-5"})
            self._next_tool()
        elif kind == "control_response":
            resp = msg["response"]
            tool = self._pending.pop(resp["request_id"], None)
            if tool is None:
                return
            answer = resp["response"]
            if answer["behavior"] == "allow":
                self._emit({"type": "user", "message": {"content": [{
                    "type": "tool_result", "tool_use_id": tool["id"],
                    "content": f"ran {tool['name']} with {json.dumps(answer['updatedInput'])}",
                }]}})
            else:
                self._emit({"type": "user", "message": {"content": [{
                    "type": "tool_result", "tool_use_id": tool["id"], "is_error": True,
                    "content": answer.get("message", ""),
                }]}})
            self._next_tool()
        elif kind == "control_request" and msg["request"].get("subtype") == "interrupt":
            self._emit({"type": "result", "subtype": "error_during_execution",
                        "is_error": True, "total_cost_usd": self.cost, "num_turns": 1,
                        "result": "interrupted"})

    def _next_tool(self) -> None:
        if not self.script:
            self._emit({"type": "assistant", "message": {"content": [
                {"type": "text", "text": "All done."}]}})
            self._emit({"type": "result", "subtype": "success", "is_error": False,
                        "total_cost_usd": self.cost, "num_turns": 2, "result": "All done."})
            return
        tool = self.script.pop(0)
        self._emit({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": tool["id"], "name": tool["name"], "input": tool["input"]}]}})
        request_id = f"req-{tool['id']}"
        self._pending[request_id] = tool
        self._emit({"type": "control_request", "request_id": request_id, "request": {
            "subtype": "can_use_tool", "tool_name": tool["name"], "input": tool["input"],
            "tool_use_id": tool["id"]}})

    def responses(self) -> list[Json]:
        return [m["response"]["response"] for m in self.written
                if m.get("type") == "control_response"]


class _Stdin:
    def __init__(self, cli: FakeCLI) -> None:
        self.cli = cli
        self.closed = False
        self._buf = ""

    def write(self, text: str) -> int:
        if self.closed:
            raise ValueError("write to closed stdin")
        self._buf += text
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line.strip():
                self.cli.received(line)
        return len(text)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.cli._out.put(None)


class Spawner:
    """Hands out FakeCLI processes, one per turn, and remembers them."""

    def __init__(self, *scripts: list[Json], cost: float = 0.02) -> None:
        self.scripts = list(scripts)
        self.cost = cost
        self.procs: list[FakeCLI] = []
        self.envs: list[dict[str, str]] = []

    def __call__(self, cmd: list[str], cwd: str, env: dict[str, str]) -> FakeCLI:
        self.envs.append(dict(env))
        script = self.scripts.pop(0) if self.scripts else []
        proc = FakeCLI(script, self.cost, cmd)
        self.procs.append(proc)
        return proc


BASH = {"id": "tu1", "name": "Bash", "input": {"command": "pytest -q tests/test_api.py"}}
EDIT = {"id": "tu2", "name": "Edit", "input": {
    "file_path": "src/app.py", "old_string": "x = 1\n", "new_string": "x = 2\n"}}


def wait_for(predicate: Callable[[], T], timeout: float = 5.0) -> T:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError("condition not met in time")


def kinds(session: console.ConsoleSession) -> list[str]:
    return [e["kind"] for e in session.events_after(0)]


# --- fixtures ----------------------------------------------------------------


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".env").write_text(f"SERVICE_API_KEY={SECRET}\nDEBUG=true\n", encoding="utf-8")
    return root


@pytest.fixture
def enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENG_CREW_CONSOLE_ENABLED", "true")
    monkeypatch.setenv("ENG_CREW_CONSOLE_PERMISSION_TIMEOUT_SECONDS", "30")
    monkeypatch.setenv("ENG_CREW_CONSOLE_SESSION_CAP_USD", "5")


def make_manager(tmp_path: Path, spawner: Spawner) -> console.ConsoleManager:
    return console.ConsoleManager(store_dir=tmp_path / "console", spawn=spawner)


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "dash.db")
    tracker.close_connection()
    tracker._init_db()
    from eng_crew.dashboard.app import app

    with TestClient(app) as c:
        yield c
    tracker.close_connection()


def register(client: TestClient, project: Path) -> int:
    """Register ``project`` through the dashboard API and return its id."""
    body = {"name": "proj", "project_path": str(project)}
    return int(client.post("/api/projects", json=body).json()["id"])


def live(session_id: str) -> console.ConsoleSession:
    """The dashboard manager's session ``session_id``, which must exist."""
    session = console.manager.get(session_id)
    assert session is not None, f"no session {session_id}"
    return session


# --- a tool waits for, and honours, the person's answer ------------------------


def test_tool_waits_for_allow_and_runs_with_the_exact_input(
    tmp_path: Path, project: Path, enabled: None,
) -> None:
    spawner = Spawner([BASH])
    session = make_manager(tmp_path, spawner).create(str(project))
    session.send("run the api tests")

    card = wait_for(lambda: session.pending())[0]
    assert card["tool"] == "Bash"
    assert card["input"]["command"] == "pytest -q tests/test_api.py"
    # The tool has not run: no answer went back and no result came out.
    time.sleep(0.2)
    proc = spawner.procs[0]
    assert proc.responses() == []
    assert "tool_result" not in kinds(session)

    session.decide(card["request_id"], "allow")
    wait_for(lambda: "turn_end" in kinds(session))
    assert proc.responses() == [{"behavior": "allow", "updatedInput": BASH["input"]}]
    assert "tool_result" in kinds(session)
    assert session.pending() == []


def test_deny_reaches_the_agent_with_the_reason(
    tmp_path: Path, project: Path, enabled: None,
) -> None:
    spawner = Spawner([BASH])
    session = make_manager(tmp_path, spawner).create(str(project))
    session.send("run the tests")
    card = wait_for(lambda: session.pending())[0]

    session.decide(card["request_id"], "deny", reason="use make test instead")
    wait_for(lambda: "turn_end" in kinds(session))
    [answer] = spawner.procs[0].responses()
    assert answer["behavior"] == "deny"
    assert "use make test instead" in answer["message"]
    result = [e for e in session.events_after(0) if e["kind"] == "tool_result"][0]
    assert result["is_error"] is True


def test_always_allow_skips_the_card_for_the_rest_of_the_session(
    tmp_path: Path, project: Path, enabled: None,
) -> None:
    again = {"id": "tu9", "name": "Bash", "input": {"command": "pytest -q tests/test_db.py"}}
    spawner = Spawner([BASH, again])
    session = make_manager(tmp_path, spawner).create(str(project))
    session.send("run both")
    card = wait_for(lambda: session.pending())[0]
    session.decide(card["request_id"], "always")

    wait_for(lambda: "turn_end" in kinds(session))
    answers = spawner.procs[0].responses()
    assert [a["behavior"] for a in answers] == ["allow", "allow"]
    cards = [e for e in session.events_after(0) if e["kind"] == "permission"]
    assert len(cards) == 1, "the second pytest call should not have asked again"


def test_permission_card_shows_the_file_path_and_diff_of_an_edit(
    tmp_path: Path, project: Path, enabled: None,
) -> None:
    session = make_manager(tmp_path, Spawner([EDIT])).create(str(project))
    session.send("bump x")
    card = wait_for(lambda: session.pending())[0]
    assert card["tool"] == "Edit"
    assert card["preview"]["path"] == "src/app.py"
    assert "-x = 1" in card["preview"]["diff"] and "+x = 2" in card["preview"]["diff"]


# --- silence is a denial; a closed tab is never a yes -------------------------


def test_unanswered_request_is_denied_after_the_timeout(
    tmp_path: Path, project: Path, enabled: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENG_CREW_CONSOLE_PERMISSION_TIMEOUT_SECONDS", "0.3")
    spawner = Spawner([BASH])
    manager = make_manager(tmp_path, spawner)
    session = manager.create(str(project))
    session.send("run the tests")
    wait_for(lambda: session.pending())

    wait_for(lambda: "turn_end" in kinds(session))
    [answer] = spawner.procs[0].responses()
    assert answer["behavior"] == "deny"
    decision = [e for e in session.events_after(0) if e["kind"] == "permission_decision"][0]
    assert decision["decision"] == "deny" and decision["by"] == "timeout"
    assert manager.permission_log()[0]["by"] == "timeout"


def test_browser_disconnect_never_allows(
    tmp_path: Path, project: Path, enabled: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The SSE stream sees the card, then the browser goes away. The request
    stays pending, and its only way out without a person is the timeout's deny."""
    import asyncio

    from eng_crew.dashboard.routers import console as console_router

    monkeypatch.setenv("ENG_CREW_CONSOLE_PERMISSION_TIMEOUT_SECONDS", "0.8")
    spawner = Spawner([BASH])
    session = make_manager(tmp_path, spawner).create(str(project))
    session.send("run the tests")
    wait_for(lambda: session.pending())

    class GoneAfterFirstRead:
        """The browser reads what is there, then its tab closes."""

        async def is_disconnected(self) -> bool:
            return True

    async def read_until_disconnect() -> str:
        chunks: list[str] = []
        async for chunk in console_router.event_stream(session, 0, GoneAfterFirstRead()):
            chunks.append(chunk)
        return "".join(chunks)

    seen = asyncio.run(read_until_disconnect())
    assert '"kind": "permission"' in seen
    # Disconnected — and still nothing has been answered for the person.
    assert spawner.procs[0].responses() == []
    assert session.pending(), "a disconnect must leave the card pending"

    wait_for(lambda: "turn_end" in kinds(session))
    assert [a["behavior"] for a in spawner.procs[0].responses()] == ["deny"]


# --- reload, reconnect, interrupt, new session ---------------------------------


def test_reload_keeps_the_transcript_and_the_pending_card(
    client: TestClient,
    tmp_path: Path,
    project: Path,
    enabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawner = Spawner([BASH])
    monkeypatch.setattr(console, "manager", make_manager(tmp_path, spawner))
    pid = register(client, project)

    sid = client.post("/api/console/sessions", json={"project_id": pid}).json()["id"]
    assert client.post(f"/api/console/sessions/{sid}/messages",
                       json={"text": "run the tests"}).status_code == 200
    wait_for(lambda: live(sid).pending())

    snap = client.get(f"/api/console/sessions/{sid}").json()   # a page reload
    assert [e["kind"] for e in snap["events"]][:1] == ["user"]
    assert snap["pending"][0]["tool"] == "Bash"
    rid = snap["pending"][0]["request_id"]

    assert client.post(f"/api/console/sessions/{sid}/permissions/{rid}",
                       json={"decision": "allow"}).status_code == 200
    wait_for(lambda: live(sid).state == "idle")

    # The dashboard restarts: the transcript and its cost come back from disk.
    monkeypatch.setattr(console, "manager", make_manager(tmp_path, Spawner()))
    snap = client.get(f"/api/console/sessions/{sid}").json()
    assert "tool_result" in [e["kind"] for e in snap["events"]]
    assert snap["session"]["total_cost_usd"] == pytest.approx(0.02)


def test_a_card_left_waiting_by_a_restart_is_closed_as_denied(
    tmp_path: Path, project: Path, enabled: None,
) -> None:
    """The CLI that asked died with the old dashboard process, so the card
    cannot be answered — it must not come back offering buttons, nor as an allow."""
    spawner = Spawner([BASH])
    session = make_manager(tmp_path, spawner).create(str(project))
    session.send("run the tests")
    rid = wait_for(lambda: session.pending())[0]["request_id"]

    restarted = make_manager(tmp_path, Spawner())
    reloaded = restarted.get(session.id)
    assert reloaded is not None
    assert reloaded.pending() == []
    closing = [e for e in reloaded.events_after(0)
               if e["kind"] == "permission_decision" and e["request_id"] == rid]
    assert closing and closing[0]["decision"] == "deny" and closing[0]["by"] == "ended"
    assert restarted.permission_log()[0]["decision"] == "deny"
    # Loading it again does not close it twice.
    again = make_manager(tmp_path, Spawner()).get(session.id)
    assert again is not None
    assert [e["kind"] for e in again.events_after(0)].count("permission_decision") == 1
    session.interrupt()


def test_interrupt_stops_the_turn_and_denies_what_was_waiting(
    tmp_path: Path, project: Path, enabled: None,
) -> None:
    spawner = Spawner([BASH])
    session = make_manager(tmp_path, spawner).create(str(project))
    session.send("run the tests")
    wait_for(lambda: session.pending())

    session.interrupt()
    wait_for(lambda: session.state == "idle")
    written = spawner.procs[0].written
    assert any(m.get("type") == "control_request"
               and m["request"].get("subtype") == "interrupt" for m in written)
    assert [a["behavior"] for a in spawner.procs[0].responses()] == ["deny"]
    assert session.pending() == []


def test_new_session_starts_fresh_and_a_message_continues_the_old_one(
    tmp_path: Path, project: Path, enabled: None,
) -> None:
    spawner = Spawner([], [], [])
    manager = make_manager(tmp_path, spawner)
    first = manager.create(str(project))
    first.send("hello")
    wait_for(lambda: first.state == "idle" and first.turns == 1)
    first.send("again")
    wait_for(lambda: first.turns == 2 and first.state == "idle")
    # The second turn resumes the CLI session the first one started.
    assert "--resume" in spawner.procs[1].cmd
    assert spawner.procs[1].cmd[spawner.procs[1].cmd.index("--resume") + 1] == "sess-1"

    second = manager.create(str(project))
    second.send("fresh start")
    wait_for(lambda: second.state == "idle" and second.turns == 1)
    assert "--resume" not in spawner.procs[2].cmd
    assert second.id != first.id


# --- off unless switched on -----------------------------------------------------


def test_console_disabled_refuses_and_starts_nothing(
    client: TestClient, tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from eng_crew import config

    monkeypatch.delenv("ENG_CREW_CONSOLE_ENABLED", raising=False)
    monkeypatch.setattr(config.settings, "console_enabled", False, raising=False)
    spawner = Spawner([BASH])
    monkeypatch.setattr(console, "manager", make_manager(tmp_path, spawner))
    pid = register(client, project)

    status = client.get("/api/console/status")
    assert status.status_code == 404
    assert "ENG_CREW_CONSOLE_ENABLED=true" in status.json()["error"]

    created = client.post("/api/console/sessions", json={"project_id": pid})
    assert created.status_code in (403, 404)
    sent = client.post("/api/console/sessions/abc/messages", json={"text": "hi"})
    assert sent.status_code in (403, 404)
    assert client.get("/api/console/permission-log").status_code in (403, 404)
    assert spawner.procs == []
    with pytest.raises(console.ConsoleDisabled):
        console.manager.create(str(project))

    # The page itself still loads, so it can say how to switch the Console on.
    assert client.get("/console").status_code == 200 or not console_page_built()


def console_page_built() -> bool:
    from eng_crew.dashboard import app as app_module

    return app_module._SPA_INDEX.exists()


# --- money ---------------------------------------------------------------------


def test_each_turn_records_its_cost_and_the_running_total(
    tmp_path: Path, project: Path, enabled: None,
) -> None:
    spawner = Spawner([], [], cost=0.03)
    session = make_manager(tmp_path, spawner).create(str(project))
    session.send("one")
    wait_for(lambda: session.state == "idle" and session.turns == 1)
    session.send("two")
    wait_for(lambda: session.state == "idle" and session.turns == 2)

    ends = [e for e in session.events_after(0) if e["kind"] == "turn_end"]
    assert [e["cost_usd"] for e in ends] == [pytest.approx(0.03), pytest.approx(0.03)]
    assert ends[-1]["total_cost_usd"] == pytest.approx(0.06)
    assert session.total_cost_usd == pytest.approx(0.06)


def test_spend_cap_stops_a_new_turn(
    client: TestClient,
    tmp_path: Path,
    project: Path,
    enabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENG_CREW_CONSOLE_SESSION_CAP_USD", "0.05")
    spawner = Spawner([], [], cost=0.06)
    monkeypatch.setattr(console, "manager", make_manager(tmp_path, spawner))
    pid = register(client, project)
    sid = client.post("/api/console/sessions", json={"project_id": pid}).json()["id"]

    first = client.post(f"/api/console/sessions/{sid}/messages", json={"text": "one"})
    assert first.status_code == 200
    wait_for(lambda: live(sid).state == "idle")
    # The first turn is capped at what the session had left.
    cmd = spawner.procs[0].cmd
    assert float(cmd[cmd.index("--max-budget-usd") + 1]) == pytest.approx(0.05)

    refused = client.post(f"/api/console/sessions/{sid}/messages", json={"text": "two"})
    assert refused.status_code == 409
    assert "cap" in refused.json()["error"].lower()
    assert len(spawner.procs) == 1, "no second turn may start past the cap"
    with pytest.raises(console.SpendCapReached):
        live(sid).send("three")


# --- agent policy ----------------------------------------------------------------


def test_session_follows_the_agent_policy(
    tmp_path: Path, project: Path, enabled: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENG_CREW_AGENT_MCP_SERVERS", json.dumps({"mcpServers": {
        "project-starter": {"command": "x"}, "docs": {"command": "y"}}}))
    monkeypatch.setenv("ENG_CREW_CONSOLE_EFFORT", "high")
    spawner = Spawner([])
    session = make_manager(tmp_path, spawner).create(str(project))
    session.send("hi")
    wait_for(lambda: session.state == "idle" and session.turns == 1)
    cmd = spawner.procs[0].cmd

    assert "--strict-mcp-config" in cmd
    mcp = json.loads(cmd[cmd.index("--mcp-config") + 1])["mcpServers"]
    assert "docs" in mcp and "project-starter" not in mcp
    assert cmd[cmd.index("--setting-sources") + 1] == "project"
    settings = json.loads(Path(cmd[cmd.index("--settings") + 1]).read_text(encoding="utf-8"))
    guard = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert "hooks.py" in guard and " guard " in guard
    assert cmd[cmd.index("--effort") + 1] == "high"
    # Asks rather than skips: the permission prompt is the whole point.
    assert cmd[cmd.index("--permission-prompt-tool") + 1] == "stdio"
    assert "--dangerously-skip-permissions" not in cmd
    assert cmd[cmd.index("--input-format") + 1] == "stream-json"


# --- the decision log, and no secrets anywhere --------------------------------------


def test_every_decision_is_logged_and_readable_on_the_dashboard(
    client: TestClient,
    tmp_path: Path,
    project: Path,
    enabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawner = Spawner([BASH])
    monkeypatch.setattr(console, "manager", make_manager(tmp_path, spawner))
    pid = register(client, project)
    sid = client.post("/api/console/sessions", json={"project_id": pid}).json()["id"]
    client.post(f"/api/console/sessions/{sid}/messages", json={"text": "go"})
    rid = wait_for(lambda: live(sid).pending())[0]["request_id"]
    client.post(f"/api/console/sessions/{sid}/permissions/{rid}",
                json={"decision": "deny", "reason": "not now"})

    log = client.get("/api/console/permission-log").json()["entries"]
    assert len(log) == 1
    entry = log[0]
    assert entry["tool"] == "Bash"
    assert "pytest -q tests/test_api.py" in entry["summary"]
    assert entry["decision"] == "deny" and entry["by"] == "user"
    assert entry["reason"] == "not now"
    assert entry["at"]


def test_secrets_from_env_never_reach_the_chat_or_the_log(
    tmp_path: Path, project: Path, enabled: None,
) -> None:
    leaky = {"id": "tu5", "name": "Bash", "input": {"command": f"curl -H 'x-api-key: {SECRET}' https://api.example.com"}}
    spawner = Spawner([leaky])
    manager = make_manager(tmp_path, spawner)
    session = manager.create(str(project))
    session.send(f"use the key {SECRET}")
    card = wait_for(lambda: session.pending())[0]
    session.decide(card["request_id"], "allow")
    wait_for(lambda: "turn_end" in kinds(session))

    # The CLI still got the real input: redaction is for display, not for the tool.
    assert SECRET in spawner.procs[0].responses()[0]["updatedInput"]["command"]

    transcript = json.dumps(session.events_after(0))
    assert SECRET not in transcript
    assert SECRET not in json.dumps(manager.permission_log())
    for path in (tmp_path / "console").rglob("*"):
        if path.is_file():
            assert SECRET not in path.read_text(encoding="utf-8"), path


# --- the session's environment carries none of eng-crew's secrets -------------------

#: What the dashboard process holds and a Console session must never see.
DASHBOARD_SECRETS = {
    "ENG_CREW_DASHBOARD_PASSWORD": "hunter2-dashboard-password",
    "ENG_CREW_DASHBOARD_SECRET": "cookie-signing-secret-0123456789",
    "DISCORD_BOT_TOKEN": "MTA0.discord.bot.token.value.0123456789",
    "ENG_CREW_DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/1/abcdef",
}


@pytest.fixture
def env_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """eng-crew's three .env locations, each defining one variable of its own."""
    from eng_crew import config

    root, home, cwd = (tmp_path / "checkout", tmp_path / "home", tmp_path / "cwd")
    for path, line in ((root, "CHECKOUT_ONLY_SETTING=from-checkout\n"),
                       (home, "HOME_DOTENV_SETTING=from-home\n"),
                       (cwd, "CWD_DOTENV_SETTING=from-cwd\n")):
        path.mkdir()
        (path / ".env").write_text(line, encoding="utf-8")
    monkeypatch.setattr(config, "_ENG_CREW_ROOT", root)
    monkeypatch.setenv("ENG_CREW_HOME", str(home))
    monkeypatch.chdir(cwd)
    for name in ("CHECKOUT_ONLY_SETTING", "HOME_DOTENV_SETTING", "CWD_DOTENV_SETTING"):
        monkeypatch.setenv(name, "loaded-into-the-dashboard")
    for name, value in DASHBOARD_SECRETS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("ENG_CREW_CONSOLE_ENV_ALLOWLIST", raising=False)
    return {"checkout": root, "home": home, "cwd": cwd}


def spawned_env(tmp_path: Path, project: Path) -> dict[str, str]:
    """The environment the Console handed the Claude process it spawned."""
    spawner = Spawner([])
    session = make_manager(tmp_path, spawner).create(str(project))
    session.send("hi")
    wait_for(lambda: session.state == "idle" and session.turns == 1)
    return spawner.envs[0]


def test_session_env_has_no_dashboard_password_discord_token_or_webhook(
    tmp_path: Path, project: Path, enabled: None, env_files: dict[str, Path],
) -> None:
    env = spawned_env(tmp_path, project)
    for name in DASHBOARD_SECRETS:
        assert name not in env, f"{name} reached the Console session"
    for value in DASHBOARD_SECRETS.values():
        assert value not in env.values()


def test_session_env_has_nothing_defined_in_eng_crews_env_files(
    tmp_path: Path, project: Path, enabled: None, env_files: dict[str, Path],
) -> None:
    env = spawned_env(tmp_path, project)
    for name in ("CHECKOUT_ONLY_SETTING", "HOME_DOTENV_SETTING", "CWD_DOTENV_SETTING"):
        assert name not in env, f"{name}, defined in an eng-crew .env, reached the session"


def test_credential_named_variable_from_no_env_file_is_stripped(
    tmp_path: Path, project: Path, enabled: None, env_files: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("STRIPE_API_KEY", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY",
                 "DB_PASSWORD", "SLACK_WEBHOOK", "GOOGLE_APPLICATION_CREDENTIALS"):
        monkeypatch.setenv(name, "shell-exported-value-0123456789")
    monkeypatch.setenv("PLAIN_SETTING_FROM_SHELL", "kept")
    env = spawned_env(tmp_path, project)
    for name in ("STRIPE_API_KEY", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY",
                 "DB_PASSWORD", "SLACK_WEBHOOK", "GOOGLE_APPLICATION_CREDENTIALS"):
        assert name not in env, f"{name} reached the Console session"
    assert env.get("PLAIN_SETTING_FROM_SHELL") == "kept"


def test_session_env_keeps_what_the_cli_needs_to_run(
    tmp_path: Path, project: Path, enabled: None, env_files: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kept = {"PATH": "/usr/bin", "HOME": "/home/me", "USERPROFILE": "C:\\Users\\me",
            "APPDATA": "C:\\Users\\me\\AppData\\Roaming", "TEMP": "C:\\Temp",
            "TMPDIR": "/tmp", "SYSTEMROOT": "C:\\Windows", "SHELL": "/bin/bash",
            "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    for name, value in kept.items():
        monkeypatch.setenv(name, value)
    # Even a .env that happens to mention one of them does not take it away.
    (env_files["cwd"] / ".env").write_text("PATH=/opt/bin\nCWD_DOTENV_SETTING=x\n",
                                           encoding="utf-8")
    env = spawned_env(tmp_path, project)
    # The filter is at work — what it must remove is gone...
    assert "CWD_DOTENV_SETTING" not in env and "DISCORD_BOT_TOKEN" not in env
    # ...and what the CLI needs to start and to find its own login is not.
    for name, value in kept.items():
        assert env.get(name) == value, f"{name} was removed"


def test_allowlist_passes_a_named_variable_through(
    tmp_path: Path, project: Path, enabled: None, env_files: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp-console-may-use-this-0123456789")
    monkeypatch.setenv("ENG_CREW_CONSOLE_ENV_ALLOWLIST", "GITHUB_TOKEN, HOME_DOTENV_SETTING")
    env = spawned_env(tmp_path, project)
    assert env["GITHUB_TOKEN"] == "ghp-console-may-use-this-0123456789"
    assert env["HOME_DOTENV_SETTING"] == "loaded-into-the-dashboard"
    # Allowing one name allows only that name.
    assert "DISCORD_BOT_TOKEN" not in env
    assert "ENG_CREW_DASHBOARD_PASSWORD" not in env


def test_allowlist_is_empty_by_default(
    tmp_path: Path, project: Path, enabled: None, env_files: dict[str, Path],
) -> None:
    assert console.env_allowlist() == set()
    assert "GITHUB_TOKEN" not in console.session_env()


def test_builder_env_is_unchanged_by_the_console_filter(
    env_files: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from eng_crew.providers import claude_cli

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-shadowing-key-0123456789")
    builder = claude_cli._cli_env()
    import os

    # A builder still gets the parent environment minus only the auth vars
    # that shadow the CLI's login, exactly as before...
    assert builder == {k: v for k, v in os.environ.items()
                       if k not in claude_cli._AUTH_VARS_TO_STRIP}
    for name, value in DASHBOARD_SECRETS.items():
        assert builder[name] == value
    assert builder["CWD_DOTENV_SETTING"] == "loaded-into-the-dashboard"
    # ...while the Console's filter, built from the same environment, drops them.
    session = console.session_env()
    assert not set(DASHBOARD_SECRETS) & set(session)
    assert "ANTHROPIC_API_KEY" not in session
