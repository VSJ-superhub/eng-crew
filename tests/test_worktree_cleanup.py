"""The daily job that removes spent build worktrees.

It removes a worktree only when every condition is shown to hold: no active,
starting or paused run uses it, it has no uncommitted files, it is more than 24
hours old, and its work is on the default branch or its run finished with no
changes. Anything it cannot check keeps the worktree.
"""
from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from eng_crew import config, git_skill, pipeline, tracker, worktree_claims, worktree_cleanup
from eng_crew.config import Settings, load_settings
from eng_crew.state import TeamState

_ROOT = Path(__file__).resolve().parent.parent


def _git(*args: str, cwd: str | Path) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return done.stdout.strip()


def _make_repo(root: Path) -> Path:
    root.mkdir(parents=True)
    _git("init", "-q", "-b", "main", cwd=root)
    _git("config", "user.email", "t@example.com", cwd=root)
    _git("config", "user.name", "Test", cwd=root)
    _commit(root, "app.py", "print('v1')\n")
    tracker.ensure_project(str(root))
    return root


def _commit(tree: Path, name: str, text: str) -> None:
    (tree / name).write_text(text, encoding="utf-8")
    _git("add", "-A", cwd=tree)
    _git("commit", "-qm", f"add {name}", cwd=tree)


@pytest.fixture(autouse=True)
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "runs.db")
    tracker.close_connection()
    tracker._init_db()
    monkeypatch.setattr(config.settings, "data_dir", tmp_path / "data")
    yield
    worktree_cleanup.stop_poller()
    tracker.close_connection()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _make_repo(tmp_path / "proj")


def _settings(tmp_path: Path, **changes: Any) -> Settings:
    settings = Settings()
    settings.data_dir = tmp_path / "data"
    settings.worktree_dir = ""
    settings.worktree_cleanup_interval_hours = 24.0
    for name, value in changes.items():
        setattr(settings, name, value)
    return settings


def _age(wt: Path, hours: float = 48.0) -> None:
    old = time.time() - hours * 3600
    for path in (wt / ".git", wt):
        os.utime(path, (old, old))


def _build(repo: Path, name: str, *, base: str = "HEAD", status: str | None = "completed",
           hours: float = 48.0, ticket_id: int | None = None) -> Path:
    """A build worktree as a run leaves it, with its run row unless status is None."""
    branch = f"ai-team/{name}"
    wt = git_skill.create_worktree(repo, branch, base=base)
    if status is not None:
        _run_row(repo, branch, status, ticket_id=ticket_id)
    _age(wt, hours)
    return wt


def _run_row(repo: Path, branch: str, status: str, *, ticket_id: int | None = None) -> int:
    run_id = tracker.create_run("a task", str(repo), ticket_id=ticket_id)
    tracker.update_run_branch(run_id, branch)
    if status in ("running", "paused", "awaiting_approval"):
        tracker.update_run_status(run_id, status)
    else:
        tracker.finish_run(run_id, status=status)
    return run_id


def _clean(tmp_path: Path, **changes: Any) -> list[worktree_cleanup.Spent]:
    return worktree_cleanup.cleanup_all(_settings(tmp_path, **changes))


def _log(tmp_path: Path) -> str:
    path = tmp_path / "data" / "logs" / "worktree_cleanup.log"
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def _wait_until_gone(path: Path, seconds: float = 30.0) -> bool:
    deadline = time.time() + seconds
    while path.exists() and time.time() < deadline:
        time.sleep(0.05)
    return not path.exists()


# --- what is removed ----------------------------------------------------------


def test_a_spent_worktree_is_removed_and_logged_and_its_branch_stays(
    repo: Path, tmp_path: Path
) -> None:
    wt = _build(repo, "spent")

    removed = _clean(tmp_path)

    assert not wt.exists()
    assert [Path(r.path).resolve() for r in removed] == [wt.resolve()]
    log = _log(tmp_path)
    assert wt.name in log and removed[0].reason in log
    assert "main" in removed[0].reason
    assert git_skill.branch_exists(repo, "ai-team/spent")


def test_work_merged_into_the_default_branch_is_removed(repo: Path, tmp_path: Path) -> None:
    wt = _build(repo, "merged")
    _commit(wt, "feature.py", "x = 1\n")
    _age(wt)
    assert _clean(tmp_path) == []
    assert wt.is_dir(), "work that is not on the default branch was removed"

    _git("merge", "-q", "ai-team/merged", cwd=repo)

    assert _clean(tmp_path)
    assert not wt.exists()


def test_squash_merged_work_is_removed(repo: Path, tmp_path: Path) -> None:
    wt = _build(repo, "squashed")
    _commit(wt, "feature.py", "x = 1\n")
    _age(wt)
    _git("merge", "-q", "--squash", "ai-team/squashed", cwd=repo)
    _git("commit", "-qm", "squashed", cwd=repo)

    assert _clean(tmp_path)
    assert not wt.exists()


def test_work_merged_only_into_another_branch_is_kept(repo: Path, tmp_path: Path) -> None:
    wt = _build(repo, "elsewhere")
    _commit(wt, "feature.py", "x = 1\n")
    _age(wt)
    _git("branch", "side", "ai-team/elsewhere", cwd=repo)

    assert _clean(tmp_path) == []
    assert wt.is_dir()


def _stacked_base(repo: Path) -> None:
    """A branch the default branch does not contain, for a run to stack on."""
    _git("checkout", "-q", "-b", "prerequisite", cwd=repo)
    _commit(repo, "prior.py", "y = 2\n")
    _git("checkout", "-q", "main", cwd=repo)


def test_a_finished_run_with_no_changes_is_removed(repo: Path, tmp_path: Path) -> None:
    _stacked_base(repo)
    wt = _build(repo, "nothing", base="prerequisite", status="failed")

    removed = _clean(tmp_path)

    assert not wt.exists()
    assert "no changes" in removed[0].reason


@pytest.mark.parametrize("status", [None, "running"])
def test_no_changes_needs_a_finished_run(
    repo: Path, tmp_path: Path, status: str | None
) -> None:
    _stacked_base(repo)
    wt = _build(repo, "unfinished", base="prerequisite", status=status)

    assert _clean(tmp_path) == []
    assert wt.is_dir()


# --- runs that use a worktree -------------------------------------------------


def test_an_active_or_starting_run_keeps_its_worktree(repo: Path, tmp_path: Path) -> None:
    wt = git_skill.create_worktree(repo, "ai-team/active", claim=True)
    _age(wt)
    try:
        assert _clean(tmp_path) == []
        assert wt.is_dir()
    finally:
        worktree_claims.release(wt)
    assert _clean(tmp_path)


@pytest.mark.parametrize("status", ["paused", "awaiting_approval", "usage_limit"])
def test_a_paused_run_keeps_its_worktree(repo: Path, tmp_path: Path, status: str) -> None:
    wt = _build(repo, "held", status=status)

    assert _clean(tmp_path) == []
    assert wt.is_dir()


def _ticket(repo: Path) -> int:
    return tracker.add_backlog_item(
        title="t", description="d", project_path=str(repo),
        claude_md_path=str(repo / "CLAUDE.md"),
    )


def test_a_usage_limit_pause_holds_until_the_ticket_builds_elsewhere(
    repo: Path, tmp_path: Path
) -> None:
    ticket_id = _ticket(repo)
    wt = _build(repo, "limited", status="usage_limit", ticket_id=ticket_id)

    # The next build is starting: its run row has no branch yet.
    later = tracker.create_run("a task", str(repo), ticket_id=ticket_id)
    assert _clean(tmp_path) == []
    assert wt.is_dir()

    tracker.update_run_branch(later, "ai-team/elsewhere")
    assert _clean(tmp_path)
    assert not wt.exists()


# --- uncommitted files, age, and what cannot be checked -----------------------


@pytest.mark.parametrize("name", ["app.py", "new.py"])
def test_uncommitted_files_keep_a_worktree(repo: Path, tmp_path: Path, name: str) -> None:
    wt = _build(repo, "dirty")
    (wt / name).write_text("unsaved\n", encoding="utf-8")
    _age(wt)

    assert _clean(tmp_path) == []
    assert (wt / name).is_file()


def test_a_worktree_under_24_hours_old_is_kept(repo: Path, tmp_path: Path) -> None:
    wt = _build(repo, "young", hours=23)

    assert _clean(tmp_path) == []
    assert wt.is_dir()

    _age(wt, 25)
    assert _clean(tmp_path)


def test_kept_when_use_cannot_be_checked(repo: Path, tmp_path: Path) -> None:
    wt = _build(repo, "unknown")
    (repo / ".git" / "eng-crew-claims").write_text("not a directory", encoding="utf-8")

    assert _clean(tmp_path) == []
    assert wt.is_dir()


def test_kept_when_runs_cannot_be_read(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wt = _build(repo, "unreadable")

    def broken(branch: str) -> list[dict[str, Any]]:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(tracker, "get_branch_runs", broken)

    assert _clean(tmp_path) == []
    assert wt.is_dir()
    assert "database is locked" in _log(tmp_path)


def test_kept_when_there_is_no_default_branch(repo: Path, tmp_path: Path) -> None:
    wt = _build(repo, "no-trunk", status=None)
    _git("branch", "-m", "main", "work", cwd=repo)

    assert _clean(tmp_path) == []
    assert wt.is_dir()


# --- what is never removed ----------------------------------------------------


def test_only_worktrees_eng_crew_made_are_removed(repo: Path, tmp_path: Path) -> None:
    outside = tmp_path / "mine"
    _git("worktree", "add", "-q", "-b", "ai-team/by-hand", str(outside), cwd=repo)
    inside = git_skill.default_worktree_dir(repo) / "person-branch"
    _git("worktree", "add", "-q", "-b", "person-branch", str(inside), cwd=repo)
    for wt in (outside, inside):
        _age(wt)

    assert _clean(tmp_path) == []
    assert outside.is_dir() and inside.is_dir()


def test_a_project_checkout_is_never_removed(repo: Path, tmp_path: Path) -> None:
    checkout = _build(repo, "registered")
    tracker.ensure_project(str(checkout))

    assert _clean(tmp_path) == []
    assert checkout.is_dir() and repo.is_dir()


# --- once a day, and the late start -------------------------------------------


def _last_run_was(hours_ago: float) -> None:
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - hours_ago * 3600))
    with tracker._connect() as conn:
        conn.execute("UPDATE app_state SET updated_at=? WHERE key=?",
                     (stamp, worktree_cleanup.LAST_RUN_KEY))


def test_the_job_runs_at_most_once_a_day(repo: Path, tmp_path: Path) -> None:
    cfg = _settings(tmp_path)
    assert worktree_cleanup.run_if_due(cfg) == []
    wt = _build(repo, "later")

    tracker.close_connection()      # another process, or after a restart
    assert worktree_cleanup.run_if_due(cfg) is None
    _last_run_was(23)
    assert worktree_cleanup.run_if_due(cfg) is None
    assert wt.is_dir()

    _last_run_was(25)
    assert worktree_cleanup.run_if_due(cfg)
    assert not wt.exists()


def test_a_missed_day_runs_soon_after_the_next_start(repo: Path, tmp_path: Path) -> None:
    cfg = _settings(tmp_path)
    worktree_cleanup.run_if_due(cfg)
    _last_run_was(72)               # the dashboard was off
    wt = _build(repo, "missed")

    assert worktree_cleanup.start_poller(cfg) is not None

    assert _wait_until_gone(wt)


def test_the_dashboard_runs_the_job(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from eng_crew.dashboard.app import app

    monkeypatch.setattr(config.settings, "worktree_cleanup_interval_hours", 24.0)
    monkeypatch.setattr(config.settings, "worktree_prune_on_finish", False)
    wt = _build(repo, "dashboard")

    with TestClient(app):
        assert _wait_until_gone(wt)


def test_the_setting_changes_the_interval_or_switches_the_job_off(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    off = _settings(tmp_path, worktree_cleanup_interval_hours=0)
    wt = _build(repo, "configured")
    assert worktree_cleanup.start_poller(off) is None
    assert worktree_cleanup.run_if_due(off) is None
    assert wt.is_dir()

    hourly = _settings(tmp_path, worktree_cleanup_interval_hours=1)
    assert worktree_cleanup.run_if_due(hourly)
    _last_run_was(2)
    assert worktree_cleanup.run_if_due(hourly) == []

    monkeypatch.setenv("ENG_CREW_WORKTREE_CLEANUP_INTERVAL_HOURS", "6")
    assert load_settings(_ROOT / "no-such.env").worktree_cleanup_interval_hours == 6


@pytest.mark.parametrize("name", [".env.example", "README.md", "CLAUDE.md"])
def test_the_setting_is_documented(name: str) -> None:
    text = (_ROOT / name).read_text(encoding="utf-8")
    assert "ENG_CREW_WORKTREE_CLEANUP_INTERVAL_HOURS" in text


# --- a finishing run, failures, and the CLI -----------------------------------


def test_a_finishing_run_leaves_its_worktree_for_the_daily_job(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ENG_CREW_WORKTREE_PRUNE_ON_FINISH", raising=False)

    class FakeGraph:
        def invoke(self, state: TeamState) -> dict[str, Any]:
            return {**state, "final_summary": "done", "verification_passed": True}

    monkeypatch.setattr(pipeline, "_build_graph", lambda settings: FakeGraph())
    settings = load_settings(tmp_path / "no-such.env")
    settings.worktree_isolation = True
    settings.worktree_dir = ""

    state = pipeline.run_pipeline(task="does nothing", project_path=str(repo),
                                  settings=settings)

    made = state["worktree_path"]
    assert made, "the run has no worktree"
    wt = Path(made)
    assert wt.is_dir(), "the finishing run removed its worktree"
    _age(wt)
    assert _clean(tmp_path, worktree_prune_on_finish=False)
    assert not wt.exists()


def test_a_failure_in_one_project_does_not_stop_the_others(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = _make_repo(tmp_path / "aaa-broken")
    wt = _build(repo, "healthy")
    real = git_skill.list_worktrees

    def list_worktrees(path: str | Path) -> list[dict[str, Any]]:
        if Path(path).resolve() == broken.resolve():
            raise git_skill.GitError("corrupt repository")
        return real(path)

    monkeypatch.setattr(git_skill, "list_worktrees", list_worktrees)

    assert _clean(tmp_path)

    assert not wt.exists()
    log = _log(tmp_path)
    assert "aaa-broken" in log and "corrupt repository" in log


def test_prune_dry_run_lists_what_the_job_would_remove(repo: Path) -> None:
    from eng_crew.cli import app

    spent = _build(repo, "listed")
    young = _build(repo, "young", hours=1)

    result = CliRunner().invoke(app, ["prune-worktrees", str(repo), "--dry-run"])

    assert result.exit_code == 0, result.output
    assert spent.name in result.output
    assert "its work is in main" in result.output
    assert young.name not in result.output
    assert spent.is_dir() and young.is_dir()

    # ...and without --dry-run it removes exactly what it listed.
    assert CliRunner().invoke(app, ["prune-worktrees", str(repo)]).exit_code == 0
    assert not spent.exists() and young.is_dir()
