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
from collections.abc import Callable, Iterator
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
    "list_tickets",
    "new_project",
    "show_ticket",
    "show_roadmap",
    "set_autopilot",
    "draft_issues",
    "show_issue_draft",
    "edit_issue_draft",
    "publish_issues",
    "preview_issue_update",
    "apply_issue_update",
    "list_pull_requests",
    "check_pull_request",
    "merge_pull_request",
    "request_pull_request_changes",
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


def _rpc_result(response: Any) -> dict[str, Any]:
    """The JSON-RPC result, whether the server answered in JSON or one SSE event.

    ``response`` is whatever TestClient returns: an httpx-shaped Response whose
    class comes from the httpx generation Starlette's TestClient was built on,
    which need not be the ``httpx`` module imported here.
    """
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


# --- a remote connector can act, not only read -----------------------------


def _http_call(client: TestClient, name: str, arguments: dict[str, Any]) -> str:
    """Initialize over /mcp, call one tool, and return its text reply."""
    init = client.post("/mcp", headers=_auth(), json=INITIALIZE)
    _rpc_result(init)
    headers = _auth()
    session = init.headers.get("mcp-session-id")
    if session:
        headers["mcp-session-id"] = session
    client.post("/mcp", headers=headers,
                json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    call = {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": name, "arguments": arguments}}
    result = _rpc_result(client.post("/mcp", headers=headers, json=call))
    assert not result.get("isError"), result
    return "".join(part.get("text", "") for part in result["content"])


def test_run_task_is_callable_over_http(client: TestClient,
                                        monkeypatch: pytest.MonkeyPatch) -> None:
    from eng_crew import dispatch

    seen: dict[str, Any] = {}

    def fake_dispatch(project_path: str, task: str, acceptance_criteria: str = "",
                      **kwargs: Any) -> dispatch.Dispatch:
        seen.update(project_path=project_path, task=task,
                    criteria=acceptance_criteria, actor=kwargs.get("actor"))
        return dispatch.Dispatch(True, "building ticket 11", ticket_id=11,
                                 started=True, criteria_source="given")

    monkeypatch.setattr(dispatch, "dispatch_task", fake_dispatch)

    out = _http_call(client, "run_task", {
        "project_path": str(ROOT), "task": "add pagination",
        "acceptance_criteria": "- 20 rows",
    })

    assert seen == {"project_path": str(ROOT), "task": "add pagination",
                    "criteria": "- 20 rows", "actor": "user"}
    assert "Task dispatched" in out and "#11" in out


def test_set_autopilot_is_callable_over_http(client: TestClient,
                                             tmp_path: pathlib.Path) -> None:
    from eng_crew import autopilot

    proj = tmp_path / "proj"
    proj.mkdir()
    tracker.ensure_project(str(proj))

    out = _http_call(client, "set_autopilot", {"project_path": str(proj), "state": "on"})
    assert autopilot.enabled(str(proj))
    assert "autopilot is on" in out.lower()

    out = _http_call(client, "set_autopilot", {"project_path": str(proj), "state": "off"})
    assert not autopilot.enabled(str(proj))
    assert "autopilot is off" in out.lower()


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


# === Cloudflare Access JWT as an alternative to the bearer token ===========
#
# Every key is generated here and the certs fetch is stubbed, so none of these
# tests reaches the network. The stub fails the test if the real fetch is used.

import base64  # noqa: E402
import hashlib  # noqa: E402
import hmac as _hmac  # noqa: E402
import inspect  # noqa: E402
import time  # noqa: E402

jwt = pytest.importorskip("jwt")
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402

TEAM = "eng-crew-test.cloudflareaccess.com"
ISSUER = f"https://{TEAM}"
CERTS_URL = f"{ISSUER}/cdn-cgi/access/certs"
AUD = "0123456789abcdef-test-audience-tag"
ALLOWED = "Alice@Example.com, bob@example.org"
KID = "test-kid-1"

_PRIVATE = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_PRIVATE = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwk(private: Any, kid: str) -> dict[str, Any]:
    from jwt.algorithms import RSAAlgorithm

    key: dict[str, Any] = json.loads(RSAAlgorithm.to_jwk(private.public_key()))
    key.update({"kid": kid, "alg": "RS256", "use": "sig"})
    return key


JWKS = {"keys": [_jwk(_PRIVATE, KID)]}


def _claims(**over: Any) -> dict[str, Any]:
    now = int(time.time())
    claims: dict[str, Any] = {
        "aud": [AUD], "iss": ISSUER, "email": "alice@example.com",
        "iat": now - 10, "nbf": now - 10, "exp": now + 600,
        "sub": "user-id", "type": "app",
    }
    claims.update(over)
    return {k: v for k, v in claims.items() if v is not None}


def _token(private: Any = _PRIVATE, kid: str = KID, **over: Any) -> str:
    return str(jwt.encode(_claims(**over), private, algorithm="RS256",
                          headers={"kid": kid}))


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unsigned_token(alg: str, **over: Any) -> str:
    head = _b64(json.dumps({"alg": alg, "kid": KID, "typ": "JWT"}).encode())
    body = _b64(json.dumps(_claims(**over)).encode())
    return f"{head}.{body}."


def _hs256_with_public_key_token() -> str:
    """The classic confusion attack: HMAC keyed with the published RSA key."""
    head = _b64(json.dumps({"alg": "HS256", "kid": KID, "typ": "JWT"}).encode())
    body = _b64(json.dumps(_claims()).encode())
    secret = _PRIVATE.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    sig = _hmac.new(secret, f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{_b64(sig)}"


def _jwt_headers(token: str) -> dict[str, str]:
    return {**HEADERS, "Cf-Access-Jwt-Assertion": token}


class FakeCerts:
    """Stands in for the certs fetch: counts calls, records the URL, can fail."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.reply: Any = JWKS
        self.error: Exception | None = None

    async def __call__(self, url: str) -> Any:
        self.calls.append(url)
        if self.error is not None:
            raise self.error
        return self.reply


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def certs(monkeypatch: pytest.MonkeyPatch) -> FakeCerts:
    """Access configured, the certs fetch stubbed and the key cache emptied."""
    from eng_crew.dashboard import mcp_http

    monkeypatch.setenv("ENG_CREW_CF_ACCESS_TEAM_DOMAIN", TEAM)
    monkeypatch.setenv("ENG_CREW_CF_ACCESS_AUD", AUD)
    monkeypatch.setenv("ENG_CREW_CF_ACCESS_ALLOWED_EMAILS", ALLOWED)
    fake = FakeCerts()
    monkeypatch.setattr(mcp_http, "fetch_jwks", fake)

    def no_network(*a: Any, **k: Any) -> Any:
        raise AssertionError("a test reached the network")

    monkeypatch.setattr(httpx.AsyncClient, "send", no_network)
    mcp_http.KEYS.reset()
    return fake


@pytest.fixture
def clock(certs: FakeCerts, monkeypatch: pytest.MonkeyPatch) -> Clock:
    from eng_crew.dashboard import mcp_http

    fake = Clock()
    monkeypatch.setattr(mcp_http.KEYS, "clock", fake)
    return fake


# --- AC1: a valid Access JWT is served with no Authorization header --------


def test_a_valid_access_jwt_is_served_without_a_bearer(
        client: TestClient, certs: FakeCerts) -> None:
    response: Any = client.post("/mcp", headers=_jwt_headers(_token()), json=INITIALIZE)
    result = _rpc_result(response)
    assert result["serverInfo"]["name"] == "project-starter"
    # The keys came from the configured team domain's certs endpoint.
    assert certs.calls == [CERTS_URL]


def test_the_allow_list_is_compared_case_insensitively(
        client: TestClient, certs: FakeCerts) -> None:
    for email in ("ALICE@example.COM", "Bob@Example.org"):
        response = client.post("/mcp", headers=_jwt_headers(_token(email=email)),
                               json=INITIALIZE)
        assert response.status_code == 200, (email, response.text)


def test_the_team_domain_may_be_given_as_a_url(
        client: TestClient, certs: FakeCerts,
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENG_CREW_CF_ACCESS_TEAM_DOMAIN", f"https://{TEAM}/")
    assert client.post("/mcp", headers=_jwt_headers(_token()),
                       json=INITIALIZE).status_code == 200
    assert certs.calls == [CERTS_URL]


# --- AC2: each bad JWT is refused with 401 and never reaches the tools -----

BAD_TOKENS: dict[str, Callable[[], str]] = {
    "bad signature": lambda: _token(private=_OTHER_PRIVATE),
    "expired": lambda: _token(exp=int(time.time()) - 60, iat=int(time.time()) - 700,
                              nbf=int(time.time()) - 700),
    "wrong audience": lambda: _token(aud=["some-other-application"]),
    "wrong issuer": lambda: _token(iss="https://attacker.cloudflareaccess.com"),
    "email not allowed": lambda: _token(email="mallory@example.com"),
    "email missing": lambda: _token(email=None),
    "alg none": lambda: _unsigned_token("none"),
    "alg None": lambda: _unsigned_token("None"),
    "alg HS256 keyed with the public key": _hs256_with_public_key_token,
    "unknown signing key": lambda: _token(private=_OTHER_PRIVATE, kid="unknown-kid"),
    "not a jwt": lambda: "not-a-jwt",
}


@pytest.mark.parametrize("case", sorted(BAD_TOKENS))
def test_a_bad_access_jwt_is_401_and_never_reaches_the_tools(
        client: TestClient, certs: FakeCerts, case: str,
        monkeypatch: pytest.MonkeyPatch) -> None:
    from eng_crew.dashboard import mcp_http

    reached: list[bool] = []
    manager = mcp_http.endpoint._manager
    assert manager is not None

    async def spy(*a: Any, **k: Any) -> None:
        reached.append(True)

    monkeypatch.setattr(manager, "handle_request", spy)
    response = client.post("/mcp", headers=_jwt_headers(BAD_TOKENS[case]()),
                           json=INITIALIZE)
    assert response.status_code == 401, (case, response.text)
    assert reached == [], case


def test_the_401_body_is_the_same_whichever_check_failed(
        client: TestClient, certs: FakeCerts) -> None:
    bodies = {client.post("/mcp", headers=_jwt_headers(make()), json=INITIALIZE).text
              for make in BAD_TOKENS.values()}
    bodies.add(client.post("/mcp", headers=HEADERS, json=INITIALIZE).text)
    bodies.add(client.post("/mcp", headers=_auth("wrong"), json=INITIALIZE).text)
    assert len(bodies) == 1, bodies
    body = bodies.pop().lower()
    for word in ("signature", "expired", "audience", "issuer", "email", "alg", "kid"):
        assert word not in body, word


# --- AC3: the bearer path is unchanged; one rule for JWT + wrong bearer ----


def test_the_bearer_still_decides_alone_when_access_is_configured(
        client: TestClient, certs: FakeCerts) -> None:
    assert _http_tools(client) == EXPECTED_TOOLS
    assert client.post("/mcp", headers=_auth("wrong"), json=INITIALIZE).status_code == 401
    # Neither bearer check needed a key fetch.
    assert certs.calls == []


def test_a_valid_jwt_admits_even_beside_a_wrong_bearer(
        client: TestClient, certs: FakeCerts) -> None:
    """The stated rule: each credential stands on its own, and either admits.

    A wrong bearer does not cancel a valid Access JWT, because Cloudflare may
    forward the connector's own Authorization header (its Access OAuth token)
    to the origin. A wrong bearer with a bad JWT is still refused.
    """
    headers = {**_jwt_headers(_token()), "Authorization": "Bearer wrong"}
    assert client.post("/mcp", headers=headers, json=INITIALIZE).status_code == 200
    headers = {**_jwt_headers(_token(email="mallory@example.com")),
               "Authorization": "Bearer wrong"}
    assert client.post("/mcp", headers=headers, json=INITIALIZE).status_code == 401


# --- AC4: any Access setting missing turns the Access path off -------------


@pytest.mark.parametrize("unset", ["ENG_CREW_CF_ACCESS_TEAM_DOMAIN",
                                   "ENG_CREW_CF_ACCESS_AUD",
                                   "ENG_CREW_CF_ACCESS_ALLOWED_EMAILS"])
@pytest.mark.parametrize("how", ["unset", "empty"])
def test_access_is_off_unless_all_three_settings_are_set(
        client: TestClient, certs: FakeCerts, monkeypatch: pytest.MonkeyPatch,
        unset: str, how: str) -> None:
    if how == "unset":
        monkeypatch.delenv(unset)
    else:
        monkeypatch.setenv(unset, "  ")
    response = client.post("/mcp", headers=_jwt_headers(_token()), json=INITIALIZE)
    assert response.status_code == 401
    assert certs.calls == []
    # The bearer path is exactly as it was.
    assert _http_tools(client) == EXPECTED_TOOLS


def test_an_allow_list_of_only_separators_admits_nobody(
        client: TestClient, certs: FakeCerts,
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENG_CREW_CF_ACCESS_ALLOWED_EMAILS", " , ,, ")
    for email in ("", "alice@example.com"):
        response = client.post("/mcp", headers=_jwt_headers(_token(email=email)),
                               json=INITIALIZE)
        assert response.status_code == 401
    assert certs.calls == []


# --- AC5: fails closed; a key or verify failure is 401, never 200 or 500 ---


def test_neither_token_nor_access_configured_refuses_a_jwt_too(
        client: TestClient, certs: FakeCerts,
        monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ENG_CREW_MCP_TOKEN", "ENG_CREW_CF_ACCESS_TEAM_DOMAIN",
                 "ENG_CREW_CF_ACCESS_AUD", "ENG_CREW_CF_ACCESS_ALLOWED_EMAILS"):
        monkeypatch.delenv(name)
    assert client.post("/mcp", headers=_jwt_headers(_token()),
                       json=INITIALIZE).status_code == 401
    assert client.post("/mcp", headers=_auth(TOKEN), json=INITIALIZE).status_code == 401
    assert certs.calls == []


def test_only_access_configured_admits_a_jwt_and_refuses_a_bearer(
        client: TestClient, certs: FakeCerts,
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ENG_CREW_MCP_TOKEN")
    assert client.post("/mcp", headers=_jwt_headers(_token()),
                       json=INITIALIZE).status_code == 200
    assert client.post("/mcp", headers=_auth(TOKEN), json=INITIALIZE).status_code == 401
    assert client.post("/mcp", headers=_auth(""), json=INITIALIZE).status_code == 401


@pytest.mark.parametrize("failure", ["network error", "not json keys", "no keys",
                                     "garbage key", "not a dict"])
def test_a_key_fetch_or_parse_failure_is_401_not_500(
        client: TestClient, certs: FakeCerts, failure: str) -> None:
    if failure == "network error":
        certs.error = httpx.ConnectError("boom")
    else:
        certs.reply = {
            "not json keys": {"keys": "nope"},
            "no keys": {"keys": []},
            "garbage key": {"keys": [{"kty": "RSA", "kid": KID, "n": "!!", "e": "??"}]},
            "not a dict": ["keys"],
        }[failure]
    response = client.post("/mcp", headers=_jwt_headers(_token()), json=INITIALIZE)
    assert response.status_code == 401, response.text


def test_an_error_inside_verification_is_401_not_500(
        client: TestClient, certs: FakeCerts,
        monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(*a: Any, **k: Any) -> Any:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(jwt, "decode", explode)
    response = client.post("/mcp", headers=_jwt_headers(_token()), json=INITIALIZE)
    assert response.status_code == 401


# --- AC6: keys cached for a bounded time; unknown kid refresh is limited ---


def test_a_burst_of_requests_fetches_the_keys_once(
        client: TestClient, certs: FakeCerts, clock: Clock) -> None:
    for _ in range(5):
        assert client.post("/mcp", headers=_jwt_headers(_token()),
                           json=INITIALIZE).status_code == 200
    assert len(certs.calls) == 1


def test_the_key_cache_expires_after_a_bounded_time(
        client: TestClient, certs: FakeCerts, clock: Clock) -> None:
    from eng_crew.dashboard import mcp_http

    assert client.post("/mcp", headers=_jwt_headers(_token()),
                       json=INITIALIZE).status_code == 200
    assert 0 < mcp_http.KEY_CACHE_SECONDS <= 24 * 3600
    clock.now += mcp_http.KEY_CACHE_SECONDS + 1
    assert client.post("/mcp", headers=_jwt_headers(_token()),
                       json=INITIALIZE).status_code == 200
    assert len(certs.calls) == 2


def test_a_flood_of_unknown_key_ids_drives_at_most_one_refresh(
        client: TestClient, certs: FakeCerts, clock: Clock) -> None:
    from eng_crew.dashboard import mcp_http

    assert client.post("/mcp", headers=_jwt_headers(_token()),
                       json=INITIALIZE).status_code == 200
    assert len(certs.calls) == 1
    clock.now += mcp_http.KEY_REFRESH_SECONDS + 1
    for i in range(20):
        forged = _token(private=_OTHER_PRIVATE, kid=f"forged-{i}")
        assert client.post("/mcp", headers=_jwt_headers(forged),
                           json=INITIALIZE).status_code == 401
    assert len(certs.calls) == 2  # one refresh, not twenty
    # A rotated key that appears after the refresh window is picked up.
    rotated = "rotated-kid"
    certs.reply = {"keys": [_jwk(_PRIVATE, KID), _jwk(_OTHER_PRIVATE, rotated)]}
    clock.now += mcp_http.KEY_REFRESH_SECONDS + 1
    token = _token(private=_OTHER_PRIVATE, kid=rotated)
    assert client.post("/mcp", headers=_jwt_headers(token),
                       json=INITIALIZE).status_code == 200
    assert len(certs.calls) == 3


def test_a_failing_key_fetch_is_not_retried_on_every_request(
        client: TestClient, certs: FakeCerts, clock: Clock) -> None:
    certs.error = httpx.ConnectError("down")
    for _ in range(10):
        assert client.post("/mcp", headers=_jwt_headers(_token()),
                           json=INITIALIZE).status_code == 401
    assert len(certs.calls) == 1


def test_the_key_fetch_does_not_block_the_event_loop() -> None:
    from eng_crew.dashboard import mcp_http

    assert inspect.iscoroutinefunction(mcp_http.fetch_jwks)
    source = inspect.getsource(mcp_http.fetch_jwks)
    assert "AsyncClient" in source


def test_the_real_fetch_reads_the_certs_url_through_an_async_client(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """fetch_jwks itself, with httpx's mock transport: still no network."""
    from eng_crew.dashboard import mcp_http

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json=JWKS)

    real = httpx.AsyncClient

    def mocked(*a: Any, **k: Any) -> httpx.AsyncClient:
        k["transport"] = httpx.MockTransport(handler)
        return real(*a, **k)

    monkeypatch.setattr(httpx, "AsyncClient", mocked)
    assert asyncio.run(mcp_http.fetch_jwks(CERTS_URL)) == JWKS
    assert seen == [CERTS_URL]


# --- AC7: documented with empty values; nothing secret is logged -----------


@pytest.mark.parametrize("name", ["ENG_CREW_CF_ACCESS_TEAM_DOMAIN",
                                  "ENG_CREW_CF_ACCESS_AUD",
                                  "ENG_CREW_CF_ACCESS_ALLOWED_EMAILS"])
def test_the_access_settings_are_documented_without_values(name: str) -> None:
    lines = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    entries = [ln.lstrip("# ").strip() for ln in lines if f"{name}=" in ln]
    assert entries, f".env.example does not document {name}"
    assert all(e == f"{name}=" for e in entries), entries
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"| `{name}` |" in readme, f"README env table lacks {name}"


def test_neither_the_jwt_nor_the_keys_are_logged(
        client: TestClient, certs: FakeCerts,
        capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture) -> None:
    import logging

    caplog.set_level(logging.DEBUG)
    good = _token()
    client.post("/mcp", headers=_jwt_headers(good), json=INITIALIZE)
    bad = [make() for make in BAD_TOKENS.values()]
    for token in bad:
        client.post("/mcp", headers=_jwt_headers(token), json=INITIALIZE)
    from eng_crew.dashboard import mcp_http

    mcp_http.KEYS.reset()
    certs.reply = {"keys": [{"kty": "RSA", "kid": KID, "n": "secret-n", "e": "AQAB"}]}
    client.post("/mcp", headers=_jwt_headers(good), json=INITIALIZE)
    captured = capsys.readouterr()
    logged = captured.out + captured.err + caplog.text
    for token in [good, *bad]:
        for part in token.split("."):
            if len(part) > 8:
                assert part not in logged
    assert JWKS["keys"][0]["n"] not in logged
    assert "secret-n" not in logged
