"""Worktree isolation: a run must not disturb the checkout you are working in.

Before this, every run called ensure_branch(), which stashed uncommitted changes
and switched the main checkout onto a new branch. These tests pin the guarantee
that a run leaves the developer's branch, working tree, and stash alone.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from eng_crew import git_skill


def _git(*args: str, cwd: str | Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path):
    """A repo with one commit, a .venv, and uncommitted work in progress."""
    root = tmp_path / "proj"
    root.mkdir()
    _git("init", "-q", "-b", "main", cwd=root)
    _git("config", "user.email", "t@example.com", cwd=root)
    _git("config", "user.name", "Test", cwd=root)
    (root / "app.py").write_text("print('v1')\n", encoding="utf-8")
    (root / ".venv").mkdir()
    (root / ".venv" / "marker.txt").write_text("deps", encoding="utf-8")
    _git("add", "app.py", cwd=root)
    _git("commit", "-qm", "init", cwd=root)
    # the developer is mid-edit
    (root / "app.py").write_text("print('UNCOMMITTED WIP')\n", encoding="utf-8")
    return root


def test_worktree_is_created_on_its_own_branch(repo):
    wt = git_skill.create_worktree(repo, "ai-team/test-1")
    assert wt.is_dir()
    assert git_skill.current_branch(wt) == "ai-team/test-1"


def test_main_checkout_keeps_its_branch(repo):
    git_skill.create_worktree(repo, "ai-team/test-2")
    assert git_skill.current_branch(repo) == "main"


def test_uncommitted_work_is_left_alone(repo):
    before = (repo / "app.py").read_text(encoding="utf-8")
    wt = git_skill.create_worktree(repo, "ai-team/test-3")
    (wt / "app.py").write_text("print('agent change')\n", encoding="utf-8")
    assert (repo / "app.py").read_text(encoding="utf-8") == before


def test_nothing_is_stashed(repo):
    git_skill.create_worktree(repo, "ai-team/test-4")
    assert _git("stash", "list", cwd=repo).stdout.strip() == ""


def test_worktree_lives_outside_the_repo(repo):
    # Inside the repo it would appear as untracked files in the main checkout.
    wt = git_skill.create_worktree(repo, "ai-team/test-5")
    assert repo.resolve() not in wt.resolve().parents


def test_edits_in_the_worktree_do_not_reach_the_main_checkout(repo):
    wt = git_skill.create_worktree(repo, "ai-team/test-6")
    (wt / "brand_new.py").write_text("x = 1\n", encoding="utf-8")
    assert not (repo / "brand_new.py").exists()


def test_dependency_dirs_are_linked_in(repo):
    wt = git_skill.create_worktree(repo, "ai-team/test-7")
    linked = git_skill.link_into_worktree(repo, wt, [".venv", "node_modules"])
    assert ".venv" in linked
    # A fresh worktree has no .venv, so tests could not otherwise run there.
    assert (wt / ".venv" / "marker.txt").exists()


def test_linking_skips_absent_directories(repo):
    wt = git_skill.create_worktree(repo, "ai-team/test-8")
    linked = git_skill.link_into_worktree(repo, wt, ["node_modules", "nope"])
    assert linked == []


def test_worktrees_are_listed_and_removable(repo):
    wt = git_skill.create_worktree(repo, "ai-team/test-9")
    branches = {w.get("branch") for w in git_skill.list_worktrees(repo)}
    assert "ai-team/test-9" in branches

    git_skill.remove_worktree(repo, wt, force=True)
    branches = {w.get("branch") for w in git_skill.list_worktrees(repo)}
    assert "ai-team/test-9" not in branches


def test_duplicate_worktree_path_is_refused(repo):
    git_skill.create_worktree(repo, "ai-team/test-10")
    with pytest.raises(git_skill.GitError):
        git_skill.create_worktree(repo, "ai-team/test-10")


# --- pipeline integration (no LLM calls) --------------------------------


def test_pipeline_runs_agents_inside_the_worktree(repo, tmp_path, monkeypatch):
    """run_pipeline must hand agents the worktree path, not the project path."""
    from eng_crew import pipeline, tracker
    from eng_crew.config import Settings

    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "runs.db")
    tracker.close_connection()
    tracker._init_db()

    seen: dict = {}

    class FakeGraph:
        def invoke(self, state):
            seen.update(state)
            return {**state, "final_summary": "done", "verification_passed": True}

    monkeypatch.setattr(pipeline, "_build_graph", lambda settings: FakeGraph())

    settings = Settings()
    settings.worktree_isolation = True
    pipeline.run_pipeline(task="do a thing", project_path=str(repo), settings=settings)

    assert seen["worktree_path"], "no worktree was created"
    assert seen["project_path"] == seen["worktree_path"], "agents got the main checkout"
    assert seen["main_project_path"] == str(repo)
    # and the developer's checkout is still untouched
    assert git_skill.current_branch(repo) == "main"
    assert "UNCOMMITTED WIP" in (repo / "app.py").read_text(encoding="utf-8")


def test_pipeline_falls_back_when_isolation_is_off(repo, tmp_path, monkeypatch):
    from eng_crew import pipeline, tracker
    from eng_crew.config import Settings

    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "runs.db")
    tracker.close_connection()
    tracker._init_db()

    seen: dict = {}

    class FakeGraph:
        def invoke(self, state):
            seen.update(state)
            return {**state, "final_summary": "done", "verification_passed": True}

    monkeypatch.setattr(pipeline, "_build_graph", lambda settings: FakeGraph())

    settings = Settings()
    settings.worktree_isolation = False
    pipeline.run_pipeline(task="do a thing", project_path=str(repo), settings=settings)

    assert seen["worktree_path"] is None
    assert seen["project_path"] == str(repo)


def test_a_run_can_be_based_on_another_branch(repo):
    """Stacking: a run's branch starts from the branch you name, not from HEAD."""
    _git("checkout", "-q", "-b", "ai-team/first", cwd=repo)
    (repo / "first.py").write_text("x = 1\n", encoding="utf-8")
    _git("add", "first.py", cwd=repo)
    _git("commit", "-qm", "first run", cwd=repo)
    _git("checkout", "-q", "main", cwd=repo)

    wt = git_skill.create_worktree(repo, "ai-team/second", base="ai-team/first")
    assert (wt / "first.py").is_file(), "the stacked run did not start from the base branch"


def test_branch_exists_distinguishes_real_refs(repo):
    assert git_skill.branch_exists(repo, "main") is True
    assert git_skill.branch_exists(repo, "no-such-branch") is False


def test_ensure_branch_honours_a_base(repo):
    """The in-place fallback path stacks too."""
    _git("stash", "push", "-q", "-u", "-m", "wip", cwd=repo)
    _git("checkout", "-q", "-b", "ai-team/base-branch", cwd=repo)
    (repo / "based.py").write_text("y = 2\n", encoding="utf-8")
    _git("add", "based.py", cwd=repo)
    _git("commit", "-qm", "base work", cwd=repo)
    _git("checkout", "-q", "main", cwd=repo)

    branch = git_skill.ensure_branch(
        repo, "ai-team", "stacked", base="ai-team/base-branch"
    )
    assert git_skill.current_branch(repo) == branch
    assert (repo / "based.py").is_file()


def test_branch_diff_reads_non_ascii_changes(repo):
    """Git emits UTF-8. Decoded with the Windows locale (cp1252), a curly quote
    or em-dash made the diff unreadable, so the ticket reviewer judged nothing."""
    wt = git_skill.create_worktree(repo, "ai-team/test-utf8")
    (wt / "app.py").write_text("print(“v2 — done”)\n", encoding="utf-8")
    _git("commit", "-qam", "utf8 change", cwd=wt)

    diff = git_skill.branch_diff(repo, "ai-team/test-utf8", base="main")
    assert "“v2 — done”" in diff


def test_branch_diff_still_reads_the_change_after_the_branch_is_merged(repo: Path) -> None:
    """A review can run after somebody merges the run's branch. By then
    base...branch is empty, and the reviewer was handed nothing to judge. The
    branch's work is read off the merge commit's first parent instead."""
    wt = git_skill.create_worktree(repo, "ai-team/merged")
    (wt / "feature.py").write_text("FEATURE = 1\n", encoding="utf-8")
    _git("add", "-A", cwd=wt)
    _git("commit", "-qm", "feat", cwd=wt)

    assert "FEATURE = 1" in git_skill.branch_diff(repo, "ai-team/merged", base="main")

    _git("merge", "-q", "--no-ff", "--no-edit", "ai-team/merged", cwd=repo)

    diff = git_skill.branch_diff(repo, "ai-team/merged", base="main")
    assert "FEATURE = 1" in diff, "a merged branch's diff came back empty"
    assert "feature.py" in diff


def test_branch_diff_on_an_unmerged_branch_reads_what_it_always_did(repo: Path) -> None:
    """The contrast case: nothing about the ordinary path changes."""
    wt = git_skill.create_worktree(repo, "ai-team/unmerged")
    (wt / "feature.py").write_text("FEATURE = 2\n", encoding="utf-8")
    _git("add", "-A", cwd=wt)
    _git("commit", "-qm", "feat", cwd=wt)
    # main moves on without the branch, the way a checkout does during a run.
    _git("commit", "-qam", "unrelated work on main", cwd=repo)

    expected = _git("diff", "main...ai-team/unmerged", cwd=repo).stdout.strip()
    assert "FEATURE = 2" in expected

    assert git_skill.branch_diff(repo, "ai-team/unmerged", base="main") == expected


def test_leftover_directory_from_a_failed_removal_is_discarded(repo):
    # A removal that dies part-way leaves the dir with git no longer tracking it.
    wt = git_skill.create_worktree(repo, "eng-crew/resolved/ticket-1")
    git_skill.link_into_worktree(repo, wt, [".venv"])
    _git("worktree", "remove", "--force", str(wt), cwd=repo)
    wt.mkdir()
    (wt / "debris.txt").write_text("x", encoding="utf-8")
    _git("branch", "-D", "eng-crew/resolved/ticket-1", cwd=repo)

    assert git_skill.discard_stale_worktree_path(repo, "eng-crew/resolved/ticket-1")
    assert not wt.exists()
    assert git_skill.create_worktree(repo, "eng-crew/resolved/ticket-1") == wt


def test_a_live_worktree_is_never_discarded(repo):
    wt = git_skill.create_worktree(repo, "eng-crew/resolved/ticket-2")
    git_skill.link_into_worktree(repo, wt, [".venv"])
    assert not git_skill.discard_stale_worktree_path(repo, "eng-crew/resolved/ticket-2")
    assert wt.is_dir()
    assert (repo / ".venv" / "marker.txt").exists()


def test_pnpm_workspace_gets_a_real_install_not_a_link(repo, monkeypatch):
    # pnpm 12 refuses a linked root node_modules (ERR_PNPM_UNSAFE_TASK_RUN_STATE_PATH).
    (repo / "node_modules").mkdir()
    (repo / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    _git("add", "pnpm-lock.yaml", cwd=repo)
    _git("commit", "-qm", "pnpm", cwd=repo)
    installed = []

    def fake_install(wt, **_):
        installed.append(wt)
        (wt / "node_modules").mkdir()
        return True

    monkeypatch.setattr(git_skill, "pnpm_install", fake_install)
    wt = git_skill.create_worktree(repo, "ai-team/pnpm-1")
    linked = git_skill.link_into_worktree(repo, wt, [".venv", "node_modules"])
    assert "node_modules" in linked
    assert installed == [wt]
    assert not git_skill.is_directory_link(wt / "node_modules")
    assert git_skill.is_directory_link(wt / ".venv")


def test_failed_pnpm_install_falls_back_to_the_link(repo, monkeypatch):
    (repo / "node_modules").mkdir()
    (repo / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    _git("add", "pnpm-lock.yaml", cwd=repo)
    _git("commit", "-qm", "pnpm", cwd=repo)
    monkeypatch.setattr(git_skill, "pnpm_install", lambda wt, **_: False)
    wt = git_skill.create_worktree(repo, "ai-team/pnpm-2")
    git_skill.link_into_worktree(repo, wt, ["node_modules"])
    assert git_skill.is_directory_link(wt / "node_modules")


def test_a_nested_venv_is_linked_and_removal_leaves_the_original(repo):
    (repo / "api").mkdir()
    (repo / "api" / "main.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "api" / ".venv").mkdir()
    (repo / "api" / ".venv" / "engine.pyd").write_text("bin", encoding="utf-8")
    _git("add", "api/main.py", cwd=repo)
    _git("commit", "-qm", "api", cwd=repo)

    wt = git_skill.create_worktree(repo, "ai-team/nested-1")
    linked = git_skill.link_into_worktree(repo, wt, [".venv", "node_modules"])
    assert "api/.venv" in linked
    assert (wt / "api" / ".venv" / "engine.pyd").is_file()

    git_skill.remove_worktree(repo, wt, force=True)
    assert (repo / "api" / ".venv" / "engine.pyd").is_file()
    assert (repo / ".venv" / "marker.txt").is_file()
