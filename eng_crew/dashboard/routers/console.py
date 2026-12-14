"""Dashboard API for the Console — a live Claude Code session driven from the
browser (eng_crew/console.py).

Every endpoint answers 404 and starts nothing while the Console is off
(ENG_CREW_CONSOLE_ENABLED is not true); the body says how to switch it on, which
is what the Console page shows.

The browser is a reader, never a party the session depends on: the event stream
replays the transcript from any sequence number (``after`` or the SSE
``Last-Event-ID``), so a reload or a reconnect finds every message and every
pending permission card, and a disconnect answers nothing.
"""
from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

from ... import console

router = APIRouter(prefix="/api/console", tags=["console"])

#: How long one wait for new events lasts before a keep-alive comment is sent.
KEEPALIVE_SECONDS = 15.0


def _off() -> JSONResponse:
    return JSONResponse({"enabled": False, "error": console.ENABLE_HINT}, status_code=404)


def _missing(session_id: str) -> JSONResponse:
    return JSONResponse({"error": f"No Console session {session_id}."}, status_code=404)


class NewSessionPayload(BaseModel):
    project_id: int


class MessagePayload(BaseModel):
    text: str


class DecisionPayload(BaseModel):
    decision: str
    reason: str = ""


@router.get("/status")
async def api_console_status() -> Response:
    if not console.enabled():
        return _off()
    return JSONResponse(console.settings_summary())


@router.get("/sessions")
async def api_console_sessions() -> Response:
    if not console.enabled():
        return _off()
    return JSONResponse({"sessions": console.get_manager().all()})


@router.post("/sessions")
async def api_console_new_session(payload: NewSessionPayload) -> Response:
    """A new session in a registered project. Nothing runs until a message."""
    if not console.enabled():
        return _off()
    from ...tracker import get_project

    project = get_project(payload.project_id)
    if not project:
        return JSONResponse({"error": "Pick a registered project."}, status_code=404)
    path = str(project.get("project_path") or "")
    if not path or not os.path.isdir(path):
        return JSONResponse(
            {"error": f"The project's folder ({path or 'none'}) does not exist on this machine."},
            status_code=400,
        )
    try:
        session = console.get_manager().create(path, str(project.get("name") or ""))
    except console.ConsoleDisabled:
        return _off()
    return JSONResponse(session.info())


@router.get("/sessions/{session_id}")
async def api_console_session(session_id: str) -> Response:
    """Everything a reloaded page needs: the session, its whole transcript, and
    the permission cards still waiting on an answer."""
    if not console.enabled():
        return _off()
    session = console.get_manager().get(session_id)
    if session is None:
        return _missing(session_id)
    return JSONResponse({
        "session": session.info(),
        "events": session.events_after(0),
        "pending": session.pending(),
    })


@router.post("/sessions/{session_id}/messages")
async def api_console_message(session_id: str, payload: MessagePayload) -> Response:
    """Start a turn. Returns at once; the work arrives on the event stream."""
    if not console.enabled():
        return _off()
    session = console.get_manager().get(session_id)
    if session is None:
        return _missing(session_id)
    try:
        await asyncio.to_thread(session.send, payload.text)
    except console.ConsoleDisabled:
        return _off()
    except (console.ConsoleBusy, console.SpendCapReached) as exc:
        return JSONResponse({"error": str(exc), "session": session.info()}, status_code=409)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "session": session.info()})


@router.post("/sessions/{session_id}/permissions/{request_id}")
async def api_console_decide(session_id: str, request_id: str,
                             payload: DecisionPayload) -> Response:
    if not console.enabled():
        return _off()
    session = console.get_manager().get(session_id)
    if session is None:
        return _missing(session_id)
    try:
        entry = await asyncio.to_thread(session.decide, request_id, payload.decision,
                                        payload.reason)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except KeyError:
        return JSONResponse(
            {"error": "That request is no longer waiting — it was answered, timed out, "
                      "or its turn ended."},
            status_code=409,
        )
    return JSONResponse({"ok": True, "entry": entry})


@router.post("/sessions/{session_id}/interrupt")
async def api_console_interrupt(session_id: str) -> Response:
    if not console.enabled():
        return _off()
    session = console.get_manager().get(session_id)
    if session is None:
        return _missing(session_id)
    stopped = await asyncio.to_thread(session.interrupt)
    return JSONResponse({"ok": True, "interrupted": stopped, "session": session.info()})


@router.get("/permission-log")
async def api_console_permission_log(limit: int = 200) -> Response:
    if not console.enabled():
        return _off()
    limit = max(1, min(int(limit), 1000))
    return JSONResponse({"entries": console.get_manager().permission_log(limit)})


async def event_stream(session: console.ConsoleSession, after: int,
                       request: Any) -> AsyncIterator[str]:
    """The transcript from ``after`` on, then each new event as it happens.

    Ends when the browser goes. Ending is all a disconnect does: nothing here
    answers a permission request.
    """
    seq = max(int(after or 0), 0)
    events = session.events_after(seq)
    while True:
        for event in events:
            seq = max(seq, int(event["seq"]))
            yield f"id: {event['seq']}\ndata: {json.dumps(event, default=str)}\n\n"
        if not events:
            yield ": keep-alive\n\n"
        if await request.is_disconnected():
            return
        events = await asyncio.to_thread(session.wait_events, seq, KEEPALIVE_SECONDS)


@router.get("/sessions/{session_id}/events")
async def api_console_events(session_id: str, request: Request,
                             after: int = 0) -> Response:
    if not console.enabled():
        return _off()
    session = console.get_manager().get(session_id)
    if session is None:
        return _missing(session_id)
    last = request.headers.get("last-event-id")
    if last and last.isdigit():
        after = max(after, int(last))
    return StreamingResponse(
        event_stream(session, after, request),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
