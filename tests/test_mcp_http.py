"""The eng-crew MCP tools are served over streamable HTTP at the dashboard's /mcp.

A remote Claude connector reaches the dashboard through a public hostname, so
/mcp answers only a request that carries the bearer token from
``ENG_CREW_MCP_TOKEN`` — whatever sits in front of it (Cloudflare Access or
nothing). The stdio server Claude Code launches keeps working beside it, with
the same tools.
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import subprocess
import sys
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

pytest.importorskip("fastapi")
pytest.importorskip("mcp")
from fastapi.testclient import TestClient  # noqa: E402

from eng_crew import tracker  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
TOKEN = "test-token-not-a-real-secret-0123456789"

EXPECTED_TOOLS = {
    "run_task",
    "list_projects",
    "resume_run",
    "start_services",
    "services_status",
    "stop_services",
}

HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "0"},
    },
}
TOOLS_LIST = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}


@pytest.fixture
def client(tmp_path: pathlib.Path,
           monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """The real app, with a token configured, pointed at an empty database."""
    monkeypatch.setenv("ENG_CREW_MCP_TOKEN", TOKEN)
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "dash.db")
    tracker.close_connection()
    tracker._init_db()

    from eng_crew.dashboard.app import app

    with TestClient(app) as c:
        yield c
    tracker.close_connection()


def _auth(token: str = TOKEN) -> dict[str, str]:
    return {**HEADERS, "Authorization": f"Bearer {token}"}


def _rpc_result(response: httpx.Response) -> dict[str, Any]:
    """The JSON-RPC result, whether the server answered in JSON or one SSE event."""
    assert response.status_code == 200, response.text
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        data = [line[5:].strip() for line in response.text.splitlines()
                if line.startswith("data:")]
        body: dict[str, Any] = json.loads(data[-1])
    else:
        body = response.json()
    assert "error" not in body, body
    result: dict[str, Any] = body["result"]
    return result


def _http_tools(client: TestClient) -> set[str]:
    init = client.post("/mcp", headers=_auth(), json=INITIALIZE)
    result = _rpc_result(init)
    assert result["serverInfo"]["name"] == "project-starter"
    headers = _auth()
    session = init.headers.get("mcp-session-id")
    if session:
        headers["mcp-session-id"] = session
    client.post("/mcp", headers=headers,
                json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    tools = _rpc_result(client.post("/mcp", headers=headers, json=TOOLS_LIST))
    return {t["name"] for t in tools["tools"]}


# --- criterion 1 + 4: /mcp lists the same tools, initialize then tools/list --


def test_mcp_endpoint_initializes_and_lists_every_tool_with_a_valid_token(
        client: TestClient) -> None:
    assert _http_tools(client) == EXPECTED_TOOLS


def test_mcp_endpoint_answers_through_the_public_hostname(client: TestClient) -> None:
    """Cloudflare's tunnel forwards the public Host; /mcp must not refuse it."""
    headers = {**_auth(), "Host": "crew.example.com"}
    result = _rpc_result(client.post("/mcp", headers=headers, json=INITIALIZE))
    assert result["serverInfo"]["name"] == "project-starter"


# --- criterion 2: stdio still works, with the same tools -------------------


def test_stdio_server_still_lists_the_same_tools_as_http(client: TestClient) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def stdio_tools() -> set[str]:
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "eng_crew.mcp_server"],
            cwd=str(ROOT),
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await asyncio.wait_for(session.initialize(), 60)
                listed = await asyncio.wait_for(session.list_tools(), 60)
                return {t.name for t in listed.tools}

    over_stdio = asyncio.run(stdio_tools())
    assert over_stdio == EXPECTED_TOOLS
    assert over_stdio == _http_tools(client)


# --- criterion 3 + 4: 401 without a valid token; the rest is unaffected ----


def test_mcp_without_a_token_is_401(client: TestClient) -> None:
    response = client.post("/mcp", headers=HEADERS, json=INITIALIZE)
    assert response.status_code == 401
    assert response.headers.get("www-authenticate", "").lower().startswith("bearer")


def test_mcp_with_a_wrong_token_is_401(client: TestClient) -> None:
    assert client.post("/mcp", headers=_auth("wrong"), json=INITIALIZE).status_code == 401
    assert client.get("/mcp", headers=_auth("wrong")).status_code == 401


def test_mcp_with_a_non_bearer_scheme_is_401(client: TestClient) -> None:
    headers = {**HEADERS, "Authorization": f"Basic {TOKEN}"}
    assert client.post("/mcp", headers=headers, json=INITIALIZE).status_code == 401


def test_mcp_is_401_for_everyone_when_no_token_is_configured(client: TestClient,
        monkeypatch: pytest.MonkeyPatch) -> None:
    """No token configured fails closed — an empty bearer must not match it."""
    monkeypatch.delenv("ENG_CREW_MCP_TOKEN", raising=False)
    assert client.post("/mcp", headers=HEADERS, json=INITIALIZE).status_code == 401
    assert client.post("/mcp", headers=_auth(""), json=INITIALIZE).status_code == 401
    assert client.post("/mcp", headers=_auth(TOKEN), json=INITIALIZE).status_code == 401


def test_dashboard_pages_and_api_need_no_mcp_token(client: TestClient) -> None:
    # /mcp now answers 401 without a token ...
    assert client.post("/mcp", headers=HEADERS, json=INITIALIZE).status_code == 401
    # ... while the pages and the API answer as before, with no token at all.
    assert client.get("/api/projects").status_code == 200
    assert client.get("/api/providers").status_code == 200
    assert client.get("/").status_code in (200, 404)  # 404 = frontend not built
    assert client.get("/backlog").status_code in (200, 404)
    assert client.get("/api/definitely-not-a-route").status_code == 404


# --- criterion 5: no token or secret is committed --------------------------


def _tracked_files() -> list[str]:
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True,
                         text=True, check=True).stdout
    return out.splitlines()


def test_the_token_is_documented_without_a_value_and_env_is_untracked() -> None:
    lines = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    entries = [ln.lstrip("# ").strip() for ln in lines if "ENG_CREW_MCP_TOKEN=" in ln]
    assert entries, ".env.example does not document ENG_CREW_MCP_TOKEN"
    assert all(e == "ENG_CREW_MCP_TOKEN=" for e in entries), entries
    # The real token lives in .env, which git must never carry.
    tracked = _tracked_files()
    assert ".env" not in tracked
    assert not [f for f in tracked if f.endswith("/.env")]
