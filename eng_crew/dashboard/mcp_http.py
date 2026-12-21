"""eng-crew's MCP tools over streamable HTTP, at the dashboard's ``/mcp``.

The same server object Claude Code launches over stdio (``eng_crew.mcp_server``)
is served here, so a remote Claude connector reaching the dashboard through a
public hostname gets exactly the same tools. Nothing about the stdio server
changes.

A request is admitted by either of two credentials, each checked here and not
left to whatever sits in front of the dashboard:

* ``Authorization: Bearer <ENG_CREW_MCP_TOKEN>``, compared in constant time.
* A ``Cf-Access-Jwt-Assertion`` header that Cloudflare Access added after it
  signed the user in — for a connector that signs in through Access OAuth. It
  is admitted only when all three of ``ENG_CREW_CF_ACCESS_TEAM_DOMAIN``,
  ``ENG_CREW_CF_ACCESS_AUD`` and ``ENG_CREW_CF_ACCESS_ALLOWED_EMAILS`` are set,
  and the JWT is RS256, signed by a key from the team domain's
  ``/cdn-cgi/access/certs``, issued by that team domain, for that audience,
  not expired, and carries an ``email`` in the allow list (case-insensitive).
  With any of the three unset the header is ignored and no key is fetched.

The rule for a request that carries both: each credential stands on its own and
either one admits, so a wrong bearer does not cancel a valid Access JWT —
Cloudflare may forward the connector's own Authorization header (its Access
OAuth token) to the origin. A request with neither valid credential gets the
same 401, whichever check failed. With no token and no Access settings the
endpoint refuses everyone — it fails closed — and so does any error while the
signing keys are fetched or a JWT is verified. The keys are cached for
``KEY_CACHE_SECONDS``; an unknown key id, or a failed fetch, is retried at most
once per ``KEY_REFRESH_SECONDS``, so forged tokens cannot drive the outbound
fetches. Neither a JWT nor a key is ever logged. The rest of the dashboard is
not behind this check.

The transport is stateless with JSON responses: each POST stands alone, so a
dashboard restart does not strand a connector's session. The SDK's DNS
rebinding protection is left off because it would refuse the public Host header
a tunnel forwards; a rebinding page cannot supply the bearer token or an Access
JWT, which are what protect this endpoint.
"""
from __future__ import annotations

import asyncio
import hmac
import os
import re
import sys
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

TOKEN_ENV = "ENG_CREW_MCP_TOKEN"
TEAM_DOMAIN_ENV = "ENG_CREW_CF_ACCESS_TEAM_DOMAIN"
AUD_ENV = "ENG_CREW_CF_ACCESS_AUD"
ALLOWED_EMAILS_ENV = "ENG_CREW_CF_ACCESS_ALLOWED_EMAILS"
PATH = "/mcp"

JWT_HEADER = b"cf-access-jwt-assertion"
JWT_ALGORITHM = "RS256"
MAX_JWT_BYTES = 16 * 1024
KEY_CACHE_SECONDS = 600.0
"""How long fetched signing keys are trusted before they are fetched again."""
KEY_REFRESH_SECONDS = 60.0
"""The least time between two fetches, whatever the requests ask for."""
FETCH_TIMEOUT_SECONDS = 5.0
MIN_RSA_BITS = 2048


def configured_token() -> str:
    """The bearer token /mcp accepts, or "" when none is configured."""
    return os.environ.get(TOKEN_ENV, "").strip()


def _header(scope: Scope, wanted: bytes) -> str:
    for name, value in scope.get("headers") or []:
        if name.lower() == wanted:
            return str(value.decode("latin-1"))
    return ""


def authorized(scope: Scope) -> bool:
    """True when the request carries the configured bearer token."""
    expected = configured_token()
    if not expected:
        return False
    header = _header(scope, b"authorization")
    scheme, _, token = header.strip().partition(" ")
    if scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(token.strip().encode(), expected.encode())


# --- Cloudflare Access -----------------------------------------------------


class AccessConfig:
    """The three Access settings, all present, or no Access path at all."""

    def __init__(self, issuer: str, audience: str, emails: frozenset[str]) -> None:
        self.issuer = issuer
        self.audience = audience
        self.emails = emails

    @property
    def certs_url(self) -> str:
        return f"{self.issuer}/cdn-cgi/access/certs"


def access_config() -> AccessConfig | None:
    """The Access settings, or None when any of them is unset or empty."""
    domain = os.environ.get(TEAM_DOMAIN_ENV, "").strip()
    audience = os.environ.get(AUD_ENV, "").strip()
    emails = frozenset(
        e.strip().lower()
        for e in re.split(r"[,\s]+", os.environ.get(ALLOWED_EMAILS_ENV, ""))
        if e.strip()
    )
    domain = re.sub(r"^https?://", "", domain, flags=re.IGNORECASE).strip("/")
    if not domain or not audience or not emails:
        return None
    return AccessConfig(f"https://{domain.lower()}", audience, emails)


async def fetch_jwks(url: str) -> Any:
    """GET the team domain's signing keys, without blocking the event loop."""
    async with httpx.AsyncClient(timeout=FETCH_TIMEOUT_SECONDS,
                                 follow_redirects=False) as client:
        response = await client.get(url)
        response.raise_for_status()
        return response.json()


def _parse_jwks(data: Any) -> dict[str, Any]:
    """kid -> RSA public key, for every usable RS256 key in a JWKS document."""
    from jwt import PyJWK

    entries = data.get("keys") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise ValueError("not a JWKS document")
    keys: dict[str, Any] = {}
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("kty") != "RSA":
            continue
        kid = entry.get("kid")
        if not isinstance(kid, str) or not kid:
            continue
        try:
            key = PyJWK(entry, algorithm=JWT_ALGORITHM).key
        except Exception:
            continue
        if getattr(key, "key_size", 0) >= MIN_RSA_BITS:
            keys[kid] = key
    if not keys:
        raise ValueError("no usable RS256 signing key")
    return keys


class KeyCache:
    """Signing keys for one certs URL, cached and refreshed at a bounded rate."""

    def __init__(self) -> None:
        self.clock: Callable[[], float] = time.monotonic
        self.reset()

    def reset(self) -> None:
        self._url = ""
        self._keys: dict[str, Any] = {}
        self._fetched_at: float | None = None
        self._attempted_at: float | None = None
        self._lock: asyncio.Lock | None = None
        self._lock_loop: asyncio.AbstractEventLoop | None = None

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock, self._lock_loop = asyncio.Lock(), loop
        return self._lock

    async def key(self, url: str, kid: str) -> Any:
        """The public key for ``kid``, or None when it is unknown or unfetchable."""
        async with self._get_lock():
            if url != self._url:
                self.reset_keys(url)
            now = self.clock()
            stale = (self._fetched_at is None
                     or now - self._fetched_at >= KEY_CACHE_SECONDS)
            if stale:
                self._keys = {}
            may_fetch = (self._attempted_at is None
                         or now - self._attempted_at >= KEY_REFRESH_SECONDS)
            if (stale or kid not in self._keys) and may_fetch:
                self._attempted_at = now
                try:
                    keys = _parse_jwks(await fetch_jwks(url))
                except Exception as exc:
                    # The type only: a message could quote the response body.
                    print(f"[dashboard] /mcp could not load the Cloudflare Access "
                          f"signing keys ({type(exc).__name__})", file=sys.stderr)
                else:
                    self._keys, self._fetched_at = keys, now
            return self._keys.get(kid)

    def reset_keys(self, url: str) -> None:
        self._url, self._keys = url, {}
        self._fetched_at = self._attempted_at = None


KEYS = KeyCache()


async def access_authorized(scope: Scope) -> bool:
    """True when the request carries a valid Cloudflare Access JWT.

    Every failure — Access not configured, a malformed or forged token, a key
    that cannot be fetched, an error inside the JWT library — is False, never
    an exception, and never says which check failed.
    """
    config = access_config()
    if config is None:
        return False
    token = _header(scope, JWT_HEADER).strip()
    if not token or len(token) > MAX_JWT_BYTES:
        return False
    try:
        import jwt

        header = jwt.get_unverified_header(token)
        kid = header.get("kid")
        if header.get("alg") != JWT_ALGORITHM or not isinstance(kid, str) or not kid:
            return False
        key = await KEYS.key(config.certs_url, kid)
        if key is None:
            return False
        claims = jwt.decode(
            token, key, algorithms=[JWT_ALGORITHM],
            audience=config.audience, issuer=config.issuer,
            options={"require": ["exp", "iss", "aud"]},
        )
        email = claims.get("email")
        if not isinstance(email, str):
            return False
        return email.strip().lower() in config.emails
    except Exception:
        return False


async def admitted(scope: Scope) -> bool:
    """True when either credential is valid; see the module docstring's rule."""
    return authorized(scope) or await access_authorized(scope)


def _unauthorized() -> JSONResponse:
    return JSONResponse(
        {"error": "unauthorized",
         "detail": f"/mcp needs 'Authorization: Bearer <token>' matching {TOKEN_ENV}, "
                   "or a Cloudflare Access sign-in this server accepts."},
        status_code=401,
        headers={"WWW-Authenticate": 'Bearer realm="eng-crew"'},
    )


def _low_level_server(server: Any) -> Any:
    # FastMCP (mcp 1.x) and MCPServer (2.x) both wrap a low-level server, which
    # is what the session manager drives.
    return getattr(server, "_mcp_server", None) or getattr(server, "_lowlevel_server")


class MCPEndpoint:
    """An ASGI app: the credential check in front of the SDK's session manager."""

    def __init__(self) -> None:
        self._manager: Any = None
        self.unavailable = ""

    @asynccontextmanager
    async def lifespan(self) -> AsyncIterator[None]:
        # A session manager runs once, so every app start builds a fresh one.
        try:
            from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

            from eng_crew import mcp_server

            manager = StreamableHTTPSessionManager(
                app=_low_level_server(mcp_server.mcp),
                stateless=True,
                json_response=True,
                security_settings=None,
            )
        except Exception as exc:
            self.unavailable = f"MCP over HTTP is unavailable: {exc}"
            print(f"[dashboard] {self.unavailable}", file=sys.stderr)
            yield
            return
        async with manager.run():
            self._manager, self.unavailable = manager, ""
            try:
                yield
            finally:
                self._manager = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not await admitted(scope):
            await _unauthorized()(scope, receive, send)
            return
        if self._manager is None:
            await JSONResponse(
                {"error": "unavailable",
                 "detail": self.unavailable or "the MCP endpoint is not running"},
                status_code=503,
            )(scope, receive, send)
            return
        await self._manager.handle_request(scope, receive, send)


endpoint = MCPEndpoint()
