"""eng-crew's MCP tools over streamable HTTP, at the dashboard's ``/mcp``.

The same server object Claude Code launches over stdio (``eng_crew.mcp_server``)
is served here, so a remote Claude connector reaching the dashboard through a
public hostname gets exactly the same tools. Nothing about the stdio server
changes.

Every request must carry ``Authorization: Bearer <ENG_CREW_MCP_TOKEN>``. That
check is the endpoint's own and does not rely on whatever sits in front of the
dashboard (Cloudflare Access, a tunnel, nothing). With no token configured the
endpoint refuses everyone — it fails closed. The rest of the dashboard is not
behind this check.

The transport is stateless with JSON responses: each POST stands alone, so a
dashboard restart does not strand a connector's session. The SDK's DNS
rebinding protection is left off because it would refuse the public Host header
a tunnel forwards; a rebinding page cannot supply the bearer token, which is
what protects this endpoint.
"""
from __future__ import annotations

import hmac
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

TOKEN_ENV = "ENG_CREW_MCP_TOKEN"
PATH = "/mcp"


def configured_token() -> str:
    """The bearer token /mcp accepts, or "" when none is configured."""
    return os.environ.get(TOKEN_ENV, "").strip()


def authorized(scope: Scope) -> bool:
    """True when the request carries the configured bearer token."""
    expected = configured_token()
    if not expected:
        return False
    header = ""
    for name, value in scope.get("headers") or []:
        if name.lower() == b"authorization":
            header = value.decode("latin-1")
            break
    scheme, _, token = header.strip().partition(" ")
    if scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(token.strip().encode(), expected.encode())


def _unauthorized() -> JSONResponse:
    return JSONResponse(
        {"error": "unauthorized",
         "detail": f"/mcp needs 'Authorization: Bearer <token>' matching {TOKEN_ENV}."},
        status_code=401,
        headers={"WWW-Authenticate": 'Bearer realm="eng-crew"'},
    )


def _low_level_server(server: Any) -> Any:
    # FastMCP (mcp 1.x) and MCPServer (2.x) both wrap a low-level server, which
    # is what the session manager drives.
    return getattr(server, "_mcp_server", None) or getattr(server, "_lowlevel_server")


class MCPEndpoint:
    """An ASGI app: the bearer check in front of the SDK's session manager."""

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
        if not authorized(scope):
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
