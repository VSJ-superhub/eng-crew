"""The `new_project` MCP tool: from a brief to a project with a planned backlog.

The calling Claude does the interview; the tool prepares the folder (git
repository, CLAUDE.md), registers the project and starts the existing planner in
the background. These assert that:

  - an incomplete brief or a relative path changes nothing;
  - a new folder gets a repository, an initial commit and the brief;
  - existing files and existing repositories are left as they are;
  - one project is registered and one plan runs at a time;
  - the tool returns before the planner finishes, and only files backlog tickets;
  - a planner failure is recorded and `list_tickets` shows why.

The planner's model call is faked in every test. Everything else — the tool, the
planner worker, the planning code and git — is real.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

mcp_server = pytest.importorskip(
    "eng_crew.mcp_server", reason="mcp SDK not installed (optional [mcp] extra)"
)

from eng_crew import console, tickets, tracker  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
GOAL = "A booking page where a dog walker's clients reserve a walk."
BRIEF = {
    "goal": GOAL,
    "users": "Dog owners on their phones",
    "tech_stack": "FastAPI and SQLite",
    "constraints": "No paid services",
}
PLAN: dict[str, Any] = {
    "areas": ["Website"],
    "tickets": [
        {"title": "Show free walk times", "name": "Show free walk times",
         "summary": "Clients see the free times.", "description": "list free slots",
         "acceptance_criteria": ["The page lists free times."], "area": "Website"},
        {"title": "Reserve a walk", "name": "Reserve a walk",
         "summary": "Clients reserve a time.", "description": "book a slot",
         "acceptance_criteria": ["A client can reserve a time."], "area": "Website",
         "depends_on": [1]},
    ],
}


class FakePlanner:
    """Stands in for the planner's model call, and for the process it runs in.

    The real tool asks for a planner to be started; this runs the real worker on
    a thread, and holds the model call until `release` when `hold` is set.
    """

    def __init__(self) -> None:
        self.started: list[int] = []
        self.prompts: list[str] = []
        self.threads: list[threading.Thread] = []
        self.release = threading.Event()
        self.release.set()
        self.error: Exception | None = None

    def hold(self) -> None:
        self.release.clear()

    def call(self, agent: Any, prompt: str, **kwargs: Any) -> SimpleNamespace:
        self.prompts.append(prompt)
        assert self.release.wait(30), "the test never released the planner"
        if self.error:
            raise self.error
        return SimpleNamespace(text=json.dumps(PLAN))

    def start(self, plan_id: int, **kwargs: Any) -> str:
        from eng_crew import project_intake

        self.started.append(plan_id)
        thread = threading.Thread(target=project_intake.run_plan, args=(plan_id,), daemon=True)
        self.threads.append(thread)
        thread.start()
        return "planner.log"

    def finish(self) -> None:
        self.release.set()
        for thread in self.threads:
            thread.join(30)
            assert not thread.is_alive()


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "new_project.db")
    # A machine with no git identity and no global config: a fresh install.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME",
                 "GIT_COMMITTER_EMAIL", "GIT_DIR", "GIT_WORK_TREE"):
        monkeypatch.delenv(name, raising=False)
    tracker.close_connection()
    tracker._init_db()
    yield tmp_path
    tracker.close_connection()


@pytest.fixture
def planner(db: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakePlanner]:
    from eng_crew import project_intake
    from eng_crew.agents.base import BaseAgent

    fake = FakePlanner()
    monkeypatch.setattr(project_intake, "start_planner", fake.start)
    monkeypatch.setattr(BaseAgent, "call",
                        lambda self, prompt, **kw: fake.call(self, prompt, **kw))
    yield fake
    fake.finish()


def call(path: Path | str, name: str = "Walkies", **brief: str) -> str:
    return str(mcp_server.new_project(name=name, project_path=str(path), **(brief or BRIEF)))


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          check=True, stdin=subprocess.DEVNULL).stdout.strip()


def commit_count(cwd: Path) -> int:
    return int(git(cwd, "rev-list", "--count", "HEAD"))


def nothing_happened(planner: FakePlanner) -> None:
    assert tracker.list_projects(active_only=False) == []
    assert planner.started == []


# --- criterion 1: listed (stdio and /mcp are covered by test_mcp_http.py) -------


def test_new_project_is_listed_and_its_docstring_carries_the_interview() -> None:
    listed = mcp_server.mcp.list_tools()
    if asyncio.iscoroutine(listed):
        listed = asyncio.run(listed)
    tool = next(t for t in listed if t.name == "new_project")
    schema = getattr(tool, "input_schema", None) or tool.inputSchema  # 2.x / 1.x
    assert set(schema["properties"]) == {
        "name", "project_path", "goal", "users", "tech_stack", "constraints",
    }
    # An incomplete call must reach the tool, so it can answer with questions.
    assert not schema.get("required")
    text = tool.description.lower()
    for topic in ("ask the user", "name", "folder", "goal", "users", "tech stack",
                  "constraints"):
        assert topic in text


# --- criterion 2: an incomplete brief ---------------------------------------------


@pytest.mark.parametrize("missing", ["name", "project_path", "goal"])
def test_an_incomplete_brief_changes_nothing_and_asks(
    planner: FakePlanner, tmp_path: Path, missing: str,
) -> None:
    target = tmp_path / "walkies"
    args = {"name": "Walkies", "project_path": str(target), "goal": GOAL}
    args[missing] = "   "
    before = sorted(tmp_path.iterdir())

    out = mcp_server.new_project(**args)

    assert "?" in out and "ask the user" in out.lower()
    expected = {"name": "name", "project_path": "folder", "goal": "goal"}[missing]
    assert expected in out.lower()
    assert not target.exists()
    assert sorted(tmp_path.iterdir()) == before
    nothing_happened(planner)


def test_an_empty_call_asks_every_required_question(planner: FakePlanner) -> None:
    out = mcp_server.new_project()
    assert out.count("?") >= 3
    nothing_happened(planner)


# --- criterion 3: a relative path -------------------------------------------------


@pytest.mark.parametrize("path", ["walkies", "./walkies", "../walkies"])
def test_a_relative_path_is_an_error_and_creates_nothing(
    planner: FakePlanner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str,
) -> None:
    here = tmp_path / "cwd"
    here.mkdir()
    monkeypatch.chdir(here)

    out = call(path)

    assert out.startswith("Error:") and "absolute" in out
    assert list(here.iterdir()) == []
    assert not (tmp_path / "walkies").exists()
    nothing_happened(planner)


@pytest.mark.parametrize("path", [Path.home(), Path(Path.home().anchor)])
def test_the_home_folder_and_a_drive_root_are_refused(
    planner: FakePlanner, path: Path,
) -> None:
    assert call(path).startswith("Error:")
    nothing_happened(planner)


# --- criterion 4: a complete brief for a new path ---------------------------------


def test_a_new_path_gets_a_repository_a_commit_and_the_brief(
    planner: FakePlanner, tmp_path: Path,
) -> None:
    target = tmp_path / "deep" / "walkies"

    out = call(target)

    assert not out.startswith("Error:"), out
    assert commit_count(target) == 1
    text = (target / "CLAUDE.md").read_text(encoding="utf-8")
    for value in ("Walkies", *BRIEF.values()):
        assert value in text
    assert git(target, "show", "--name-only", "--format=", "HEAD") == "CLAUDE.md"
    assert git(target, "status", "--porcelain") == ""


# --- criterion 5: a folder that has files ------------------------------------------


def test_a_folder_with_files_keeps_them_and_commits_no_secret(
    planner: FakePlanner, tmp_path: Path,
) -> None:
    target = tmp_path / "walkies"
    (target / "node_modules" / "dep").mkdir(parents=True)
    files = {
        "CLAUDE.md": b"# Mine\r\nkeep me\r\n",
        "app.py": b"print('hi')\n",
        ".env": b"SECRET=1\n",
        "node_modules/dep/index.js": b"x\n",
    }
    for name, data in files.items():
        (target / name).write_bytes(data)

    out = call(target)

    assert not out.startswith("Error:"), out
    for name, data in files.items():
        assert (target / name).read_bytes() == data
    assert commit_count(target) == 1
    committed = git(target, "ls-files").splitlines()
    assert sorted(committed) == ["CLAUDE.md", "app.py"]
    assert "kept" in out


def test_an_existing_repository_gets_no_commit(
    planner: FakePlanner, tmp_path: Path,
) -> None:
    target = tmp_path / "walkies"
    target.mkdir()
    (target / "app.py").write_bytes(b"one\n")
    git(target, "init")
    git(target, "add", "-A")
    git(target, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "first")
    head = git(target, "rev-parse", "HEAD")
    (target / "app.py").write_bytes(b"uncommitted\n")

    out = call(target)

    assert git(target, "rev-parse", "HEAD") == head
    assert (target / "app.py").read_bytes() == b"uncommitted\n"
    assert git(target, "diff", "--cached", "--name-only") == ""
    assert (target / "CLAUDE.md").exists()   # it had none
    assert "commit" in out.lower()           # and the user is told it is not committed


def test_a_subfolder_of_a_repository_is_not_made_into_its_own(
    planner: FakePlanner, tmp_path: Path,
) -> None:
    repo = tmp_path / "mono"
    target = repo / "service"
    target.mkdir(parents=True)
    (target / "app.py").write_bytes(b"one\n")
    git(repo, "init")

    call(target)

    assert not (target / ".git").exists()
    assert subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                          capture_output=True).returncode != 0


# --- criterion 6: a second call ----------------------------------------------------


def test_a_second_call_adds_no_project_and_no_plan_while_one_is_in_progress(
    planner: FakePlanner, tmp_path: Path,
) -> None:
    target = tmp_path / "walkies"
    planner.hold()
    call(target)
    [project] = tracker.list_projects(active_only=False)

    out = call(str(target) + os.sep, name="Walkies again")

    assert "in progress" in out
    assert f"#{project['id']}" in out
    assert len(tracker.list_projects(active_only=False)) == 1
    assert len(planner.started) == 1
    assert commit_count(target) == 1

    planner.finish()
    # Planned now: calling again does not buy the same tickets twice.
    again = call(target)
    assert "already" in again
    assert len(planner.started) == 1
    assert len(tickets.queue(str(target), include_blocked=True)) == 0
    assert len(tracker.list_project_tickets(str(target))) == len(PLAN["tickets"])


def test_a_project_registered_without_a_plan_is_planned_not_duplicated(
    planner: FakePlanner, tmp_path: Path,
) -> None:
    target = tmp_path / "walkies"
    target.mkdir()
    project_id = tracker.ensure_project(str(target))

    out = call(target)

    assert f"#{project_id}" in out
    assert len(tracker.list_projects(active_only=False)) == 1
    assert len(planner.started) == 1


# --- criterion 7: returns before the planner finishes ------------------------------


def test_the_call_returns_before_the_planner_finishes(
    planner: FakePlanner, tmp_path: Path,
) -> None:
    target = tmp_path / "walkies"
    planner.hold()

    out = call(target)

    assert not planner.release.is_set()
    [project] = tracker.list_projects(active_only=False)
    assert project["name"] == "Walkies"
    assert f"#{project['id']}" in out
    assert "list_tickets" in out and "http://localhost:" in out
    assert tracker.list_project_tickets(str(target)) == []
    assert "Planning in progress" in mcp_server.list_tickets(str(target))


def test_the_planner_process_is_started_and_not_waited_on(
    db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from eng_crew import project_intake

    seen: dict[str, Any] = {}

    class NoWait:
        def __init__(self, cmd: list[str], **kwargs: Any) -> None:
            seen.update(cmd=cmd, **kwargs)

    monkeypatch.setattr("eng_crew.project_intake.subprocess.Popen", NoWait)
    monkeypatch.setattr("eng_crew.config.DATA_DIR", db / "data")

    log = project_intake.start_planner(7, python_exe="py")

    assert seen["cmd"] == ["py", "-u", "-m", "eng_crew.project_intake", "7"]
    # The stdio server's pipes carry the MCP protocol: the planner gets neither.
    assert seen["stdin"] == subprocess.DEVNULL
    assert seen["stdout"].name == log == seen["stderr"].name


# --- criterion 8: backlog only -----------------------------------------------------


def test_the_tickets_go_to_backlog_and_nothing_is_built(
    planner: FakePlanner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from eng_crew import dispatch

    def refuse(*a: Any, **k: Any) -> None:
        raise AssertionError("new_project must not build")

    monkeypatch.setattr(dispatch, "_claim_and_launch", refuse)
    monkeypatch.setattr(dispatch, "build_ticket", refuse)
    target = tmp_path / "walkies"

    call(target)
    planner.finish()

    filed = tracker.list_project_tickets(str(target))
    assert sorted(t["title"] for t in filed) == ["Reserve a walk", "Show free walk times"]
    assert {t["status"] for t in filed} == {tickets.BACKLOG}
    assert tracker.get_active_runs_for_project(str(target)) == []
    # The planner was given the whole brief.
    for value in BRIEF.values():
        assert value in planner.prompts[0]


# --- criterion 9: a planner failure ------------------------------------------------


def test_a_planner_failure_is_on_the_plan_and_list_tickets_says_why(
    planner: FakePlanner, tmp_path: Path,
) -> None:
    target = tmp_path / "walkies"
    planner.error = RuntimeError("the model is not signed in")

    call(target)
    planner.finish()

    [project] = tracker.list_projects(active_only=False)
    plan = tracker.get_active_plan(project["id"])
    assert plan and "planning failed: the model is not signed in" in plan["review_result"]
    out = mcp_server.list_tickets(str(target))
    assert "Planning failed" in out and "the model is not signed in" in out

    # A failed plan is not in progress: the next call plans again.
    planner.error = None
    call(target)
    planner.finish()
    assert len(planner.started) == 2
    assert "Planning failed" not in mcp_server.list_tickets(str(target))


def test_a_planner_that_cannot_start_is_recorded_too(
    planner: FakePlanner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from eng_crew import project_intake

    def broken(plan_id: int, **kwargs: Any) -> str:
        raise OSError("no interpreter")

    monkeypatch.setattr(project_intake, "start_planner", broken)
    target = tmp_path / "walkies"

    out = call(target)

    assert "no interpreter" in out
    assert "no interpreter" in mcp_server.list_tickets(str(target))


def test_a_planner_that_died_does_not_block_the_project_for_ever(
    planner: FakePlanner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from eng_crew import project_intake

    monkeypatch.setattr(project_intake, "start_planner", lambda plan_id, **k: "x.log")
    target = tmp_path / "walkies"
    call(target)
    [project] = tracker.list_projects(active_only=False)
    plan = tracker.get_active_plan(project["id"])
    assert plan
    tracker.update_project_plan(plan["id"], created_at="2020-01-01 00:00:00")

    assert "did not finish" in mcp_server.list_tickets(str(target))
    monkeypatch.setattr(project_intake, "start_planner", planner.start)
    call(target)
    assert len(planner.started) == 1


# --- criterion 10: the Console -----------------------------------------------------


def test_in_the_console_new_project_offers_only_allow_once_and_deny(
    tmp_path: Path,
) -> None:
    tool = "mcp__project-starter__new_project"
    args = {"name": "Walkies", "project_path": str(tmp_path), **BRIEF}
    assert console.always_rules(tool, args) == (frozenset(), None)
    assert not console.session_allows(tool, args, {tool})

    card = console.preview(tool, args, str(tmp_path))
    assert card["action"] == "Set up a new project"
    assert "starts no build" in card["note"]
    assert [f["label"] for f in card["fields"]] == [
        "Name", "Goal", "Users", "Tech stack", "Constraints", "Project",
    ]


# --- criterion 12: the documentation -----------------------------------------------


@pytest.mark.parametrize("document", ["README.md", "CLAUDE.md"])
def test_the_documentation_describes_the_tool(document: str) -> None:
    text = (ROOT / document).read_text(encoding="utf-8")
    assert "new_project" in text and "backlog" in text
