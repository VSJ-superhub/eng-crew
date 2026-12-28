"""Single-agent tier for medium tasks — one capable CLI call that plans, codes,
and tests in a single context. Skips the architect → critic → HITL → dispatcher →
reviewer → executor fan-out, which pays a context tax at every provider hop.

This is the middle tier between `simple_executor` (trivial edits) and the full
graph (genuinely large, parallelizable work). Most everyday "medium" tasks need
one capable agent editing directly, not a multi-agent decomposition.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

from .. import hooks, models, prompts, tickets, tracker
from ..providers import call_llm
from ..state import TeamState
from .base import BaseAgent

# Dependencies that mean a package.json is a web frontend, not a Node backend.
_FRONTEND_DEPS = frozenset({
    "react", "react-dom", "next", "vue", "nuxt", "svelte", "@sveltejs/kit",
    "@angular/core", "solid-js", "preact", "astro", "@remix-run/react",
})
# Directories that never hold a project's own UI: dependencies, build output,
# reports, and eng-crew's own worktrees of the project.
_SKIP_DIRS = frozenset({
    "node_modules", ".git", ".venv", "venv", "__pycache__", "dist", "build",
    "out", ".next", ".nuxt", "coverage", "htmlcov", ".eng-crew-worktrees",
    ".eng-crew", "site-packages", "vendor", "target", ".tox", ".nox",
})
# HTML in tests and documents is data or examples, not the project's UI.
_NOT_UI_DIRS = frozenset({"tests", "test", "__tests__", "docs", "doc"})
_FRONTEND_SCAN_DEPTH = 3
# The most the scan reads: this many files of each kind, this much of each.
_MAX_PACKAGE_READS = 100
_MAX_PYTHON_READS = 400
_MAX_READ_BYTES = 256 * 1024

# A full page in source: it opens a document and closes one. Code that only
# looks for a tag, or builds a fragment, has one half at most.
_PAGE_OPEN = re.compile(rb"<!doctype\s+html|<html[\s>]", re.IGNORECASE)
_PAGE_CLOSE = re.compile(rb"</(?:html|body)\s*>", re.IGNORECASE)

# What a task calls a web UI. "UI" only in capitals: "ui.py" is a file name.
_UI_NOUN = (
    r"(?:web[- ]?(?:pages?|sites?|apps?|ui|interfaces?)|html\s+pages?"
    r"|landing\s+pages?|front[- ]?ends?|dashboards?"
    r"|(?<!command[- ]line )user[- ]interfaces?|(?-i:UI))\b"
)
_UI_ASK = re.compile(rf"\b{_UI_NOUN}", re.IGNORECASE)
_DETERMINER = r"(?:(?:a|an|the|any|each|every|new)\s+)*"
# Mentions that ask for no UI: one that is ruled out, or one that is only read.
_UI_NOT_ASKED = re.compile(
    rf"\b(?:no|without)\s+{_DETERMINER}{_UI_NOUN}"
    rf"(?:\s*(?:,|or|and)\s*{_DETERMINER}{_UI_NOUN})*"
    rf"|\b(?:scrap|crawl|fetch|download|pars)\w*\s+"
    rf"(?:(?:[\w'’]+\s+){{0,3}}?from\s+)?{_DETERMINER}(?:[\w'’]+\s+)?{_UI_NOUN}",
    re.IGNORECASE,
)


def _read(path: Path) -> bytes:
    """The start of a file, or nothing when it cannot be read."""
    try:
        with open(path, "rb") as handle:
            return handle.read(_MAX_READ_BYTES)
    except OSError:
        return b""


def _is_frontend_package(path: Path) -> bool:
    try:
        data = json.loads(_read(path))
    except ValueError:
        return False
    if not isinstance(data, dict):
        return False
    deps: set[str] = set()
    for key in ("dependencies", "devDependencies", "peerDependencies"):
        section = data.get(key)
        if isinstance(section, dict):
            deps.update(section)
    return bool(deps & _FRONTEND_DEPS)


def _holds_a_page(path: Path) -> bool:
    source = _read(path)
    return bool(_PAGE_OPEN.search(source) and _PAGE_CLOSE.search(source))


def _is_test_module(name: str) -> bool:
    return name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py"


def has_web_frontend(project_path: str | os.PathLike) -> bool:
    """Whether the project ships a user-facing web UI.

    Read from the files in the repo: a package.json depending on a frontend
    framework, HTML pages/templates of its own, or a full HTML page written
    inside its Python source. The scan is shallow, skips dependencies and
    build output, and reads a bounded number of bounded files. Python source is
    read only when nothing cheaper has answered.
    """
    root = Path(project_path)
    if not root.is_dir():
        return False
    base_depth = len(root.parts)
    packages_read = 0
    sources: list[tuple[int, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        depth = len(here.parts) - base_depth
        # A virtualenv can have any name; its marker file gives it away.
        if depth and "pyvenv.cfg" in filenames:
            dirnames[:] = []
            continue
        dirnames[:] = [] if depth >= _FRONTEND_SCAN_DEPTH else [
            d for d in dirnames if d not in _SKIP_DIRS
        ]
        if "package.json" in filenames and packages_read < _MAX_PACKAGE_READS:
            packages_read += 1
            if _is_frontend_package(here / "package.json"):
                return True
        if _NOT_UI_DIRS.intersection(here.parts[base_depth:]):
            continue
        if any(name.endswith((".html", ".htm")) for name in filenames):
            return True
        sources.extend(
            (depth, here / name) for name in filenames
            if name.endswith(".py") and not _is_test_module(name)
        )
    # Shallowest first, so the limit is spent on the project's main modules.
    sources.sort()
    return any(_holds_a_page(path) for _, path in sources[:_MAX_PYTHON_READS])


def task_asks_for_ui(task: str) -> bool:
    """Whether the task or its criteria ask for a web page or other web UI.

    This is how a project with no UI yet gets the bar for its first screen.
    """
    return bool(_UI_ASK.search(_UI_NOT_ASKED.sub(" ", str(task or ""))))


def _progress_reporter(run_id: int, label: str):
    """Map CLI stream events onto progress rows and the run's tool-call trace."""
    from ..tracing import run_event_handler

    return run_event_handler(run_id, label)


class SingleAgentEngineer(BaseAgent):
    agent_type = "single_agent"

    # Budget for the project-context orientation block (kept lean on purpose).
    CONTEXT_TOKEN_BUDGET = 1200
    # Long-horizon agentic runs need room; a low cap silently truncates the
    # implementation (see claude_cli's max-turns soft-stop). These are the
    # fallbacks when settings do not say (see Settings.builder_*max_turns).
    MAX_TURNS = 60
    TEST_FIRST_MAX_TURNS = 100

    # Budget for the past-ticket retros carried into the build. Small: they are
    # hints from finished work, and must not crowd out the task or the code.
    LESSONS_TOKEN_BUDGET = 600

    # Budget for the acceptance criteria quoted back into the test-first block.
    # Generous — criteria are the definition of done and truncating one loses a
    # test; a runaway description still cannot swamp the prompt.
    CRITERIA_TOKEN_BUDGET = 1500

    def _test_first_block(self, task: str) -> str:
        """The test-first directive, when the task carries acceptance criteria.

        Criteria are a definition of done written before the code exists, which
        is exactly what a test is. Tickets carry them, so ticket-driven runs get
        told to encode them as failing tests first; a bare task string has no
        such definition and gets the ordinary approach.
        """
        criteria = tickets.acceptance_criteria_of(task)
        if not criteria:
            return ""
        criteria = self.truncate_to_tokens(criteria, self.CRITERIA_TOKEN_BUDGET)
        print("[single_agent] acceptance criteria present — test-first mode", file=sys.stderr)
        return "\n" + prompts.render("test-first", criteria=criteria) + "\n"

    def _ui_quality_block(self, project_path: str, task: str = "") -> str:
        """The UI quality bar, when there is web UI in the project or the task.

        Left to its defaults a builder ships UI that works and looks
        unfinished: the system font, flat bordered boxes, raw enum values,
        blank image slots. The bar is what it is held to instead. A project
        with no UI, on a task that asks for none, is not handed it.
        """
        if has_web_frontend(project_path):
            reason = "web frontend detected"
        elif task_asks_for_ui(task):
            reason = "task asks for a web UI"
        else:
            return ""
        print(f"[single_agent] {reason} — UI quality bar attached", file=sys.stderr)
        return "\n" + prompts.render("ui-quality") + "\n"

    def _lessons_block(self, state: TeamState) -> str:
        """Retros from tickets this project already shipped.

        The lessons store only pays for itself if what is in it reaches the
        agent that could act on it, so the builder is where it is spent — one
        bounded block, below the task and the project context.
        """
        lessons = (state.get("retro_lessons") or "").strip()
        if not lessons:
            return ""
        lessons = self.truncate_to_tokens(lessons, self.LESSONS_TOKEN_BUDGET)
        print("[single_agent] carrying past ticket retros into context", file=sys.stderr)
        return "\n" + lessons + "\n"

    def _max_turns(self, *, test_first: bool) -> int:
        """The turn budget for this build. Test-first work spends turns on the
        red phase before implementing, so it gets the larger budget."""
        if test_first:
            return int(getattr(self.settings, "builder_test_first_max_turns",
                               self.TEST_FIRST_MAX_TURNS))
        return int(getattr(self.settings, "builder_max_turns", self.MAX_TURNS))

    def _effort(self, state: TeamState, *, test_first: bool) -> str:
        """How hard this build thinks.

        The complexity tier sets it. Acceptance criteria raise it, because a
        test-first build has to write tests that genuinely fail before the
        change and pass after it, and a shallow pass writes tests that prove
        nothing. A security area raises it too.
        """
        level = models.effort_for(
            state.get("complexity_tier"),
            test_first=test_first,
            area=state.get("ticket_area"),
        )
        print(f"[single_agent] effort={level}", file=sys.stderr)
        return level

    def run(self, state: TeamState) -> dict:
        task = state.get("raw_task", "")
        project_path = state.get("project_path", ".")
        run_id = state.get("run_id", 0)
        project_context = state.get("project_context") or ""

        print(f"[single_agent] Single-context implement for: {task[:80]!r}", file=sys.stderr)

        context_block = ""
        if project_context:
            oriented = self.truncate_to_tokens(project_context, self.CONTEXT_TOKEN_BUDGET)
            context_block = f"\n=== PROJECT CONTEXT (orientation only) ===\n{oriented}\n"

        test_first_block = self._test_first_block(task)
        prompt = prompts.render(
            "single-agent-implement",
            task=task,
            test_first_block=test_first_block,
            ui_quality_block=self._ui_quality_block(project_path, task),
            context_block=context_block,
            lessons_block=self._lessons_block(state),
        )

        cfg = self.settings.get_agent_config("single_agent")
        result = call_llm(
            cfg["provider"], cfg["model"], prompt,
            allowed_tools="Glob,Grep,Read,Edit,Write,Bash,Task,TodoWrite,WebSearch,WebFetch",
            max_turns=self._max_turns(test_first=bool(test_first_block)),
            effort=self._effort(state, test_first=bool(test_first_block)),
            cwd=project_path,
            on_event=_progress_reporter(run_id, "single-agent"),
            # What the session's own hooks need: the checkout a run must not
            # touch, and the ticket to put back after a compaction.
            main_project_path=state.get("main_project_path"),
            ticket_brief=hooks.ticket_brief(task, state.get("base_branch")),
        )

        if run_id:
            try:
                tracker.log_event(run_id, -1, "single_agent", result)
            except Exception as e:
                print(f"[tracker] log_event error: {e}", file=sys.stderr)

        text = (result.text or "Done").strip()
        summary = f"[single-agent] {text[:400]}"
        print(f"[single_agent] Done: {summary[:120]}", file=sys.stderr)

        return {
            **state,
            "execution_results": [summary],
            "final_summary": summary,
            # Lets the verification gate resume this session for repairs
            # instead of re-deriving the change from a cold start.
            "cli_session_id": getattr(result, "session_id", "") or "",
            # What that session has spent so far: resuming it reports a running
            # total, which the verifier turns back into each repair's own cost.
            "cli_session_cost_usd": getattr(result, "cost_usd", 0.0) or 0.0,
        }
