"""A shared project exchanges nothing with the person's other projects.

A repository that other people also work on must not receive what eng-crew
learned on a private project — and a private project's prompts must not carry
the shared one's lessons either. The switch is per project and off by default,
and with it off everywhere nothing changes.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from eng_crew import config, hooks, retro, tracker, vision
from eng_crew.providers.claude_cli import ClaudeCLIProvider


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "shared.db")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    tracker.close_connection()
    tracker._init_db()
    yield tmp_path
    tracker.close_connection()


def make_project(root: Path, name: str) -> str:
    path = root / name
    path.mkdir(parents=True)
    tracker.add_project(name, str(path), str(path / "CLAUDE.md"))
    return str(path)


def learn(path: str, lesson: str) -> None:
    """One retro in the lessons store, as shipping a ticket writes it."""
    run_id = tracker.create_run("build it", path)
    tracker.add_memory(run_id, path, "2026-01-01", f"Retro — {lesson}", "add a page",
                       "", "", lesson, f"{lesson}.py", lesson)


def lessons(memories: list[dict[str, Any]]) -> list[str]:
    return [m["lesson"] for m in memories]


def registered(path: str) -> dict[str, Any]:
    project = tracker.get_project_by_path(path)
    assert project is not None, f"{path} is not registered"
    return project


def is_shared(path: str) -> int:
    return int(registered(path)["shared"])


# --- the switch ---------------------------------------------------------------


def test_the_switch_is_off_for_existing_and_new_projects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = tmp_path / "old.db"
    con = sqlite3.connect(old)
    con.execute(
        "CREATE TABLE projects (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,"
        " project_path TEXT NOT NULL UNIQUE, claude_md_path TEXT NOT NULL,"
        " repo_url TEXT DEFAULT '', default_branch TEXT DEFAULT 'main',"
        " tech_stack TEXT DEFAULT '[]', test_command TEXT DEFAULT 'pytest',"
        " description TEXT DEFAULT '', active INTEGER DEFAULT 1, created_at TEXT)"
    )
    con.execute("INSERT INTO projects (name, project_path, claude_md_path)"
                " VALUES ('before', '/before', '')")
    con.commit()
    con.close()

    monkeypatch.setattr(tracker, "DB_PATH", old)
    tracker.close_connection()
    tracker._init_db()
    try:
        assert is_shared("/before") == 0
        assert is_shared(make_project(tmp_path, "added")) == 0
        (tmp_path / "first-run").mkdir()
        tracker.ensure_project(str(tmp_path / "first-run"))
        assert is_shared(str(tmp_path / "first-run")) == 0
    finally:
        tracker.close_connection()


def test_the_cli_turns_the_switch_on_and_off(db: Path) -> None:
    from typer.testing import CliRunner

    from eng_crew.cli import app

    project = db / "repo"
    project.mkdir()  # never built yet: it must be markable before the first run

    on = CliRunner().invoke(app, ["shared", str(project), "on"])
    assert on.exit_code == 0, on.output
    assert is_shared(str(project)) == 1
    assert "is shared" in CliRunner().invoke(app, ["shared", str(project)]).output

    off = CliRunner().invoke(app, ["shared", str(project), "off"])
    assert off.exit_code == 0, off.output
    assert is_shared(str(project)) == 0
    assert CliRunner().invoke(app, ["shared", str(project), "maybe"]).exit_code != 0


def test_the_dashboard_turns_the_switch_on_and_off(db: Path) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from eng_crew.dashboard.app import app

    path = make_project(db, "repo")
    project_id = registered(path)["id"]
    with TestClient(app) as client:
        assert client.put(f"/api/projects/{project_id}", json={"shared": True}).status_code == 200
        assert client.get(f"/api/projects/{project_id}").json()["shared"] == 1
        # Saving another field leaves the switch alone.
        client.put(f"/api/projects/{project_id}", json={"description": "x"})
        assert client.get(f"/api/projects/{project_id}").json()["shared"] == 1
        client.put(f"/api/projects/{project_id}", json={"shared": False})
        assert client.get(f"/api/projects/{project_id}").json()["shared"] == 0


# --- the lessons --------------------------------------------------------------


def test_a_shared_build_gets_lessons_from_that_project_only(db: Path) -> None:
    repo, private = make_project(db, "repo"), make_project(db, "private")
    learn(repo, "from-the-shared-repo")
    learn(private, "private-secret")
    tracker.set_project_shared(repo, True)

    for spelling in (repo, repo.replace("\\", "/").upper()):
        assert lessons(tracker.get_memories(spelling)) == ["from-the-shared-repo"]
    block = retro.lessons_block(repo, "add a page")
    assert "from-the-shared-repo" in block
    assert "private-secret" not in block


def test_no_other_project_gets_a_shared_projects_lessons(db: Path) -> None:
    repo, private = make_project(db, "repo"), make_project(db, "private")
    learn(repo, "from-the-shared-repo")
    learn(private, "private-secret")
    tracker.set_project_shared(repo, True)

    assert lessons(retro.lessons_for(private, "add a page")) == ["private-secret"]
    assert "from-the-shared-repo" not in retro.lessons_block(private, "add a page")
    # A read that names no project belongs to no shared project either.
    assert lessons(tracker.get_memories()) == ["private-secret"]
    assert lessons(tracker.get_memories("")) == ["private-secret"]


def test_unshared_projects_get_the_same_lessons_as_before(db: Path) -> None:
    one, two = make_project(db, "one"), make_project(db, "two")
    for n in range(3):
        learn(one, f"one-{n}")
        learn(two, f"two-{n}")
    def read_all() -> list[list[dict[str, Any]]]:
        return [tracker.get_memories(one, 2, 2), tracker.get_memories(two, 2, 2),
                tracker.get_memories(None, 2, 2), retro.lessons_for(one, "add a page")]

    before = read_all()

    repo = make_project(db, "repo")
    tracker.set_project_shared(repo, True)
    for n in range(5):  # newer than everything: they must not use up the limits
        learn(repo, f"shared-{n}")

    assert read_all() == before


def test_a_folder_inside_a_shared_project_is_shared_too(db: Path) -> None:
    repo, private = make_project(db, "repo"), make_project(db, "private")
    sibling = make_project(db, "repo-notes")
    inside = make_project(db, "repo/web")
    learn(private, "private-secret")
    learn(inside, "from-the-subfolder")
    learn(sibling, "from-the-sibling")
    tracker.set_project_shared(repo, True)

    assert lessons(tracker.get_memories(inside)) == ["from-the-subfolder"]
    assert "from-the-subfolder" not in lessons(tracker.get_memories(private))
    # A folder that only starts with the same letters is a different project.
    assert "private-secret" in lessons(tracker.get_memories(sibling))


def test_removing_a_shared_project_does_not_release_its_lessons(db: Path) -> None:
    repo, private = make_project(db, "repo"), make_project(db, "private")
    learn(repo, "from-the-shared-repo")
    tracker.set_project_shared(repo, True)
    tracker.delete_project(registered(repo)["id"])

    assert tracker.get_memories(private) == []
    # Registered again (the next run does that), it is still shared.
    tracker.ensure_project(repo)
    assert is_shared(repo) == 1


# --- the other context an agent session can be handed --------------------------


def session(cwd: str | None, **kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """The settings document and MCP servers one CLI session is launched with."""
    if cwd is not None:
        kwargs["cwd"] = cwd
    cmd = ClaudeCLIProvider()._build_cmd("claude-haiku-5-5", "hi", kwargs)
    settings = json.loads(Path(cmd[cmd.index("--settings") + 1]).read_text(encoding="utf-8"))
    servers = json.loads(cmd[cmd.index("--mcp-config") + 1])["mcpServers"]
    return settings, servers


@pytest.fixture
def memory_server(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENG_CREW_AGENT_MCP_SERVERS", '{"memory": {"command": "memory"}}')
    monkeypatch.delenv("ENTROLY_ENABLED", raising=False)


def test_a_shared_session_loads_nothing_from_outside_the_project(
    db: Path, memory_server: None
) -> None:
    repo, private = make_project(db, "repo"), make_project(db, "private")
    tracker.set_project_shared(repo, True)

    settings, servers = session(repo)
    excluded = settings["claudeMdExcludes"]
    outer = db.resolve().as_posix()
    home = Path.home().resolve().as_posix()
    assert f"{outer}/CLAUDE.md" in excluded
    assert f"{home}/.claude/CLAUDE.md" in excluded
    assert f"{home}/.claude/rules/**" in excluded
    own = Path(repo).resolve().as_posix()
    assert not [p for p in excluded if p.startswith(own + "/")]
    assert settings["autoMemoryEnabled"] is False
    assert servers == {}

    settings, servers = session(private)
    assert "claudeMdExcludes" not in settings and "autoMemoryEnabled" not in settings
    assert "memory" in servers


def test_a_run_worktree_of_a_shared_project_is_shared(db: Path, memory_server: None) -> None:
    repo = make_project(db, "repo")
    tracker.set_project_shared(repo, True)
    gitdir = Path(repo) / ".git" / "worktrees" / "run"
    gitdir.mkdir(parents=True)
    worktree = db / "worktrees" / "run"
    worktree.mkdir(parents=True)
    (worktree / ".git").write_text(f"gitdir: {gitdir.as_posix()}\n", encoding="utf-8")

    settings, servers = session(str(worktree))
    assert settings["autoMemoryEnabled"] is False and servers == {}


def test_a_session_of_no_project_loads_no_instructions_while_one_is_shared(
    db: Path, memory_server: None
) -> None:
    """The reviewer, the planner and the graph's agents run wherever eng-crew
    was started, which may be a private project's folder."""
    repo = make_project(db, "repo")
    plain, _ = session(None)
    assert "claudeMdExcludes" not in plain

    tracker.set_project_shared(repo, True)
    for settings, servers in (session(None), session(str(db), no_mcp=True)):
        assert "**/CLAUDE.md" in settings["claudeMdExcludes"]
        assert settings["autoMemoryEnabled"] is False
        assert servers == {}


def test_the_session_settings_keep_the_safety_guard(db: Path) -> None:
    repo = make_project(db, "repo")
    tracker.set_project_shared(repo, True)
    args = hooks.cli_args(repo)
    settings = json.loads(Path(args[args.index("--settings") + 1]).read_text(encoding="utf-8"))
    assert settings["hooks"]["PreToolUse"] and settings["claudeMdExcludes"]


def test_a_shared_projects_vision_is_not_mirrored_to_the_memory_palace(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, private = make_project(db, "repo"), make_project(db, "private")
    tracker.set_project_shared(repo, True)
    mirrored: list[str] = []
    monkeypatch.setattr(vision, "_VISION_DIR", db / "visions")
    monkeypatch.setattr(vision, "distill", lambda *a, **k: "the vision")
    monkeypatch.setattr(vision, "sync_to_palace", lambda path, *a: mirrored.append(path))

    for path in (repo, private):
        vision.remember(path, [{"role": "user", "content": "hello"}])
    assert mirrored == [private]
    assert vision.get_vision(repo) == "the vision"


def test_chat_history_does_not_cross_a_shared_project(db: Path) -> None:
    from eng_crew import discuss

    repo, private = make_project(db, "repo"), make_project(db, "private")
    history = [{"role": "user", "content": "about private", "project": private},
               {"role": "user", "content": "about nothing", "project": ""},
               {"role": "user", "content": "about repo", "project": repo}]

    def said(path: str) -> list[str]:
        return [t["content"] for t in discuss.visible_history(history, path)]

    assert said(repo) == ["about private", "about nothing", "about repo"]

    tracker.set_project_shared(repo, True)
    assert said(repo) == ["about repo"]
    assert said(private) == ["about private", "about nothing"]
    assert said("") == ["about private", "about nothing"]


@pytest.mark.parametrize("shared", [True, False])
def test_the_dashboards_architecture_writer_is_isolated_when_shared(
    db: Path, monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    """It writes a file into the repository, so it is held to the same rule."""
    pytest.importorskip("fastapi")
    from eng_crew.dashboard.routers import intake

    repo = make_project(db, "repo")
    tracker.set_project_shared(repo, shared)
    command, cwd = intake._claude_command("prompt", repo)
    assert ("--settings" in command) is shared
    assert ("--strict-mcp-config" in command) is shared
    assert cwd == (repo if shared else None)
