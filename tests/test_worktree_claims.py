"""A build must never delete the worktree another active run works in.

A worktree a run has only just made is clean and fully merged — to git it looks
exactly like a spent one, and a run that finished used to sweep it away with the
files the other run was about to write.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from eng_crew import git_skill, pipeline, tracker
from eng_crew.config import Settings
from eng_crew.state import TeamState


def _git(*args: str, cwd: str | Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    _git("init", "-q", "-b", "main", cwd=root)
    _git("config", "user.email", "t@example.com", cwd=root)
    _git("config", "user.name", "Test", cwd=root)
    (root / "app.py").write_text("print('v1')\n", encoding="utf-8")
    _git("add", "-A", cwd=root)
    _git("commit", "-qm", "init", cwd=root)

    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "runs.db")
    tracker.close_connection()
    tracker._init_db()
    return root


def _settings(**changes: Any) -> Settings:
    settings = Settings()
    settings.worktree_isolation = True
    settings.worktree_dir = ""
    settings.worktree_auto_prune = True
    settings.worktree_prune_on_finish = True
    for name, value in changes.items():
        setattr(settings, name, value)
    return settings


def _run(repo: Path, task: str, monkeypatch: pytest.MonkeyPatch,
         agent: Callable[[TeamState], object], settings: Settings | None = None) -> TeamState:
    """run_pipeline with ``agent(state)`` standing in for the whole graph."""

    class FakeGraph:
        def invoke(self, state: TeamState) -> dict[str, Any]:
            agent(state)
            return {**state, "final_summary": "done", "verification_passed": True}

    monkeypatch.setattr(pipeline, "_build_graph", lambda settings: FakeGraph())
    return pipeline.run_pipeline(
        task=task, project_path=str(repo), settings=settings or _settings()
    )


def _mine(state: TeamState) -> Path:
    path = state["worktree_path"]
    assert path, "the run has no worktree"
    return Path(path)


def _worktrees(repo: Path) -> list[Path]:
    root = Path(repo).resolve()
    return [Path(w["path"]).resolve() for w in git_skill.list_worktrees(repo)
            if Path(w["path"]).resolve() != root]


# --- two active runs -----------------------------------------------------


def test_a_finishing_run_keeps_the_files_of_another_active_run(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    def second(state: TeamState) -> None:
        seen["second"] = _mine(state)

    def first(state: TeamState) -> None:
        mine = _mine(state)
        _run(repo, "second run", monkeypatch, second)
        assert (mine / "app.py").is_file(), "the other run's files were deleted"
        seen["first_survived"] = True

    _run(repo, "first run", monkeypatch, first)

    assert seen["first_survived"]
    # ...and the finished run's own spent worktree still went away.
    assert not seen["second"].exists()


def test_a_starting_run_keeps_the_worktree_of_another_active_run(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Retention rules that make the start-of-run prune take anything spent, and
    # no sweep on finish, so only the start of the second run can delete.
    eager = _settings(worktree_keep_last=0, worktree_retention_days=0.0,
                      worktree_prune_on_finish=False)
    seen: dict[str, Any] = {}

    def first(state: TeamState) -> None:
        mine = _mine(state)
        _run(repo, "second run", monkeypatch, lambda s: None, eager)
        assert (mine / "app.py").is_file(), "the start of a run deleted an active worktree"
        seen["survived"] = True

    _run(repo, "first run", monkeypatch, first, eager)

    assert seen["survived"]


def test_a_worktree_is_safe_from_the_moment_it_is_made(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another run sweeps right after `git worktree add`, before anything else."""
    real_link = git_skill.link_into_worktree
    seen: dict[str, Any] = {}

    def sweep_then_link(main_root: Path, worktree: Path, names: list[str]) -> list[str]:
        git_skill.prune_spent_worktrees(repo)
        seen["survived"] = Path(worktree).is_dir()
        return real_link(main_root, worktree, names)

    monkeypatch.setattr(git_skill, "link_into_worktree", sweep_then_link)
    _run(repo, "starting run", monkeypatch, lambda s: None)

    assert seen["survived"], "a starting run's worktree was deleted"


# --- every prune path ----------------------------------------------------


@pytest.mark.parametrize("dry_run", [False, True])
def test_the_manual_prune_command_leaves_an_active_run_alone(
    repo: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    from eng_crew.cli import app

    args = ["prune-worktrees", str(repo), "--keep", "0", "--days", "0"]
    seen: dict[str, Any] = {}

    def agent(state: TeamState) -> None:
        result = CliRunner().invoke(app, args + (["--dry-run"] if dry_run else []))
        assert result.exit_code == 0, result.output
        seen["output"] = result.output
        seen["survived"] = (_mine(state) / "app.py").is_file()

    _run(repo, "active run", monkeypatch, agent)

    assert seen["survived"]
    assert "Nothing to prune" in seen["output"]


def test_a_scratch_worktree_in_use_is_not_swept(repo: Path) -> None:
    """The verification gate's replay checkout belongs to an active run too."""
    wt = git_skill.create_detached_worktree(repo, claim=True)
    try:
        assert git_skill.prune_spent_worktrees(repo) == []
        assert wt.is_dir()
    finally:
        git_skill.remove_worktree(repo, wt, force=True)
    assert not wt.exists()


def test_a_merge_worktree_is_not_swept_mid_merge(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _git("branch", "side", cwd=repo)
    real_run = subprocess.run
    seen: dict[str, Any] = {}

    def sweep_before_merge(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
        if list(cmd[:2]) == ["git", "merge"] and "side" in cmd:
            git_skill.prune_spent_worktrees(repo)
            seen["survived"] = Path(kwargs["cwd"]).is_dir()
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", sweep_before_merge)
    git_skill.merge_branches(repo, "ai-team/merged", ["side"])

    assert seen["survived"]


def test_leftover_cleanup_leaves_a_directory_in_use(repo: Path) -> None:
    from eng_crew import worktree_claims

    target = git_skill.default_worktree_dir(repo) / "ai-team_half-made"
    target.mkdir(parents=True)
    (target / "work.txt").write_text("mine", encoding="utf-8")

    assert worktree_claims.hold(repo, target)
    try:
        assert git_skill.discard_stale_worktree_path(repo, "ai-team/half-made") is False
        assert (target / "work.txt").is_file()
    finally:
        worktree_claims.release(target)
    assert git_skill.discard_stale_worktree_path(repo, "ai-team/half-made") is True
    assert not target.exists()


def test_a_resolution_does_not_clear_a_worktree_in_use(repo: Path) -> None:
    """Two processes resolving one ticket: the second must not delete the first's."""
    from eng_crew import resolve

    wt = git_skill.create_worktree(repo, "eng-crew/resolved/ticket-1", claim=True)
    try:
        with pytest.raises(resolve.ResolveRefused):
            resolve._clear(str(repo), "eng-crew/resolved/ticket-1")
        assert (wt / "app.py").is_file()
    finally:
        git_skill.remove_worktree(repo, wt, force=True)


# --- crashed runs, other processes ---------------------------------------


_HOLDER = """
import sys, time
from pathlib import Path
from eng_crew import git_skill
wt = git_skill.create_worktree(sys.argv[1], "ai-team/other-process", claim=True)
Path(sys.argv[2]).write_text(str(wt), encoding="utf-8")
time.sleep(120)
"""


def test_a_crashed_runs_worktree_goes_only_once_its_process_is_gone(
    repo: Path, tmp_path: Path
) -> None:
    ready = tmp_path / "ready.txt"
    source_root = str(Path(git_skill.__file__).resolve().parent.parent)
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(repo), str(ready)],
        env={**os.environ, "PYTHONPATH": source_root},
    )
    try:
        deadline = time.time() + 60
        while not (ready.is_file() and ready.read_text(encoding="utf-8")):
            assert holder.poll() is None, "the holding process exited early"
            assert time.time() < deadline, "the holding process never got ready"
            time.sleep(0.05)
        wt = Path(ready.read_text(encoding="utf-8"))

        assert git_skill.prune_spent_worktrees(repo) == []
        assert wt.is_dir(), "another process's active worktree was deleted"
    finally:
        holder.kill()          # no chance to release anything: a crash
        holder.wait()

    assert wt.resolve() in [Path(p).resolve() for p in git_skill.prune_spent_worktrees(repo)]
    assert not wt.exists()


def test_a_worktree_is_kept_when_use_cannot_be_checked(repo: Path) -> None:
    wt = git_skill.create_worktree(repo, "ai-team/unknown")
    # A file where the claims directory belongs: no claim can be read or taken.
    claims = repo / ".git" / "eng-crew-claims"
    claims.write_text("not a directory", encoding="utf-8")

    assert git_skill.prune_spent_worktrees(repo) == []
    assert wt.is_dir()


def test_releasing_a_claim_keeps_uncommitted_and_unmerged_work(repo: Path) -> None:
    from eng_crew import worktree_claims

    dirty = git_skill.create_worktree(repo, "ai-team/dirty", claim=True)
    (dirty / "app.py").write_text("unsaved work\n", encoding="utf-8")
    committed = git_skill.create_worktree(repo, "ai-team/committed", claim=True)
    (committed / "feature.py").write_text("x = 1\n", encoding="utf-8")
    _git("add", "-A", cwd=committed)
    _git("commit", "-qm", "agent work", cwd=committed)
    spent = git_skill.create_worktree(repo, "ai-team/spent", claim=True)
    for wt in (dirty, committed, spent):
        worktree_claims.release(wt)

    git_skill.prune_spent_worktrees(repo)

    assert _worktrees(repo) and set(_worktrees(repo)) == {dirty.resolve(), committed.resolve()}
