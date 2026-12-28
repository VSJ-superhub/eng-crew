import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.routing import Route

# Mark this process as the dashboard so runs launched here use dashboard HITL
# (in-process events).
os.environ["_DASHBOARD_PROCESS"] = "1"

from . import mcp_http
from .routers import console, intake, manager, projects, runs, system

# ── Periodic checks ───────────────────────────────────────────────────────────
#
# The dashboard is the process that is usually up, so the sweep that catches a
# lost freed-slot signal runs here. Every project's autopilot is off by default,
# so this costs nothing until somebody switches one on. The daily removal of
# spent build worktrees runs here too, on a thread of its own.

@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    try:
        from .. import autopilot

        autopilot.start_poller()
    except Exception as exc:                                   # pragma: no cover
        print(f"[dashboard] autopilot poller not started: {exc}",
              file=sys.stderr)
    try:
        from .. import worktree_cleanup

        worktree_cleanup.start_poller()
    except Exception as exc:                                   # pragma: no cover
        print(f"[dashboard] worktree cleanup not started: {exc}",
              file=sys.stderr)
    try:
        # /mcp's session manager lives as long as the app does.
        async with mcp_http.endpoint.lifespan():
            yield
    finally:
        try:
            from .. import autopilot

            autopilot.stop_poller()
        except Exception:                                      # pragma: no cover
            pass
        try:
            from .. import worktree_cleanup

            worktree_cleanup.stop_poller()
        except Exception:                                      # pragma: no cover
            pass


app = FastAPI(title="eng-crew Dashboard", docs_url=None, redoc_url=None,
              lifespan=lifespan)

# Mount static assets if they exist (Vite build output)
_static_dir = os.path.join(os.path.dirname(__file__), "static")
_assets_dir = os.path.join(_static_dir, "assets")
if os.path.isdir(_assets_dir):
    app.mount("/assets", StaticFiles(directory=_assets_dir), name="assets")

_SPA_INDEX = Path(os.path.dirname(__file__)) / "static" / "index.html"

def _spa() -> Response:
    if _SPA_INDEX.exists():
        return FileResponse(str(_SPA_INDEX))
    return HTMLResponse("<h1>Dashboard not built. Run: cd eng_crew/dashboard/frontend && npm run build</h1>", status_code=404)

# ── Routers ───────────────────────────────────────────────────────────────────

app.include_router(system.router)
app.include_router(intake.router)
app.include_router(manager.router)
app.include_router(projects.router)
app.include_router(runs.router)
app.include_router(console.router)

# eng-crew's MCP tools over streamable HTTP, for a remote Claude connector.
# Bearer token (ENG_CREW_MCP_TOKEN) or a Cloudflare Access JWT
# (ENG_CREW_CF_ACCESS_*); nothing else here is behind it.
app.router.routes.append(Route(mcp_http.PATH, endpoint=mcp_http.endpoint))

# ── Pages (SPA catch-all) ─────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return _spa()

@app.get("/run/{run_id}", response_class=HTMLResponse)
async def run_detail_page(request: Request, run_id: int):
    return _spa()

@app.get("/backlog", response_class=HTMLResponse)
async def backlog_page(request: Request):
    return _spa()

@app.get("/projects", response_class=HTMLResponse)
async def projects_page(request: Request):
    return _spa()

@app.get("/console", response_class=HTMLResponse)
async def console_page(request: Request) -> Response:
    # Served whether or not the Console is on: while it is off, the page is
    # what tells you how to switch it on. Its API answers 404 until then.
    return _spa()

@app.get("/intake", response_class=HTMLResponse)
async def intake_page(request: Request):
    return _spa()

@app.get("/projects/{project_id}/tasks", response_class=HTMLResponse)
async def project_tasks_page(request: Request, project_id: int):
    return _spa()

# SPA catch-all for any other non-API routes
@app.get("/{full_path:path}", include_in_schema=False)
async def spa_catch_all(full_path: str):
    if full_path.startswith("api/"):
        return HTMLResponse("Not Found", status_code=404)
    return _spa()
