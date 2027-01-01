"""The test repositories are built once for a session and copied for each test.

Every program a test starts costs time and loads the computer, so what is
checked here is the number of programs a setup starts once its template exists,
and that a copy is a repository of its own.
"""
from __future__ import annotations

import inspect
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import test_calibrate_repair
import test_pull_requests
import test_red_phase
import test_shared_review


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Every program this process starts from here on."""
    seen: list[list[str]] = []
    real = subprocess.Popen.__init__

    def record(self: Any, args: Any, *rest: Any, **kwargs: Any) -> None:
        seen.append([str(a) for a in args])
        real(self, args, *rest, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", record)
    return seen


def _git_subcommands(started: list[list[str]]) -> list[str]:
    return [cmd[1] for cmd in started if Path(cmd[0]).stem == "git"]


@pytest.mark.parametrize("make", [
    test_red_phase._repo, test_red_phase._rust_repo, test_red_phase._stacked_repo,
])
def test_a_second_red_phase_repository_starts_no_program(
    make: Callable[[], Any], started: list[list[str]]
) -> None:
    made = [make()]
    started.clear()
    made.append(make())
    try:
        assert started == []
    finally:
        for result in made:
            test_red_phase._cleanup(result[0] if isinstance(result, tuple) else result)


def test_a_second_calibration_project_starts_no_program(
    tmp_path: Path, started: list[list[str]]
) -> None:
    build = inspect.unwrap(test_calibrate_repair.repo)
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    build(tmp_path / "a")
    started.clear()
    root, base = build(tmp_path / "b")

    assert started == []
    assert test_calibrate_repair._git("rev-parse", "HEAD~1", cwd=root).stdout.strip() == base


@pytest.mark.parametrize("module", [test_pull_requests, test_shared_review])
def test_a_second_github_project_is_a_copy_with_its_own_origin(
    module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: list[list[str]]
) -> None:
    from eng_crew import github_sync, tracker

    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "templates.db")
    tracker.close_connection()
    tracker._init_db()
    # As the autouse fixture of both files: the address is github.com's.
    real = github_sync._git
    monkeypatch.setattr(github_sync, "_git", lambda path, *args: (
        module.ORIGIN if args[:2] == ("remote", "get-url") else real(path, *args)))
    try:
        (tmp_path / "first").mkdir()
        (tmp_path / "second").mkdir()
        first = Path(module.project(tmp_path / "first"))
        started.clear()
        second = Path(module.project(tmp_path / "second"))

        # Only eng-crew's own reads are left: nothing builds a repository again.
        built = {"init", "add", "commit", "push"} & set(_git_subcommands(started))
        assert built == set()

        config = (second / ".git" / "config").read_text(encoding="utf-8")
        assert (tmp_path / "second" / "origin.git").as_posix() in config
        assert (tmp_path / "first").as_posix() not in config
        for name, content in ((second / "only_here.py", "x = 1\n"),):
            name.write_text(content, encoding="utf-8")
        module._git("add", "-A", cwd=second)
        module._git("-c", "user.name=T", "-c", "user.email=t@example.com",
                    "commit", "-qm", "only the second", cwd=second)
        module._git("push", "-q", "origin", "main", cwd=second)
        assert module._git("rev-parse", "main", cwd=tmp_path / "second" / "origin.git") != \
            module._git("rev-parse", "main", cwd=tmp_path / "first" / "origin.git")
        assert module._git("status", "--porcelain", cwd=first) == ""
        assert not (first / "only_here.py").exists()
    finally:
        tracker.close_connection()


def test_a_friends_commit_starts_two_programs_and_reaches_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: list[list[str]]
) -> None:
    from eng_crew import github_sync, tracker

    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "templates.db")
    tracker.close_connection()
    tracker._init_db()
    real = github_sync._git
    monkeypatch.setattr(github_sync, "_git", lambda path, *args: (
        test_shared_review.ORIGIN if args[:2] == ("remote", "get-url") else real(path, *args)))
    try:
        path = test_shared_review.project(tmp_path)
        started.clear()
        sha = test_shared_review.commit_on(
            path, "bob/change", {"tests/test_two.py": "TWO = 2\n"}, message="two")

        assert len(started) <= 2, started
        git = test_shared_review._git
        root = Path(path)
        assert git("rev-parse", "origin/bob/change", cwd=root) == sha
        assert git("log", "-1", "--format=%an <%ae>|%cn|%s", sha, cwd=root) == \
            "bob <bob@example.com>|bob|two"
        assert git("rev-parse", f"{sha}^", cwd=root) == git("rev-parse", "main", cwd=root)
        assert git("show", f"{sha}:tests/test_two.py", cwd=root) == "TWO = 2"
        assert git("status", "--porcelain", cwd=root) == ""
    finally:
        tracker.close_connection()


# --- eng-crew itself: a top folder is read from the disk, not asked of git ------


def _asked_git(repo: Path, folder: Path) -> Path:
    done = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=folder,
                          capture_output=True, text=True, check=True)
    return Path(done.stdout.strip())


def test_the_top_of_a_checkout_or_a_worktree_starts_no_git(
    tmp_path: Path, started: list[list[str]]
) -> None:
    from eng_crew import git_skill

    root = test_red_phase._repo()
    try:
        linked = tmp_path / "linked"
        subprocess.run(["git", "worktree", "add", "-q", "--detach", str(linked)],
                       cwd=root, check=True)
        expected = [_asked_git(root, folder) for folder in (root, linked)]
        started.clear()

        assert [git_skill.repo_root(root), git_skill.repo_root(linked)] == expected
        assert started == []
    finally:
        test_red_phase._cleanup(root)


@pytest.mark.parametrize("layout", ["subfolder", "core.worktree", "GIT_WORK_TREE"])
def test_git_is_still_asked_where_the_disk_cannot_answer(
    layout: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: list[list[str]]
) -> None:
    from eng_crew import git_skill

    root = test_red_phase._repo()
    try:
        folder = root / "tests" if layout == "subfolder" else root
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        if layout == "core.worktree":
            subprocess.run(["git", "config", "core.worktree", elsewhere.as_posix()],
                           cwd=root, check=True)
        if layout == "GIT_WORK_TREE":
            monkeypatch.setenv("GIT_DIR", str(root / ".git"))
            monkeypatch.setenv("GIT_WORK_TREE", str(elsewhere))
        expected = _asked_git(root, folder)
        started.clear()

        assert git_skill.repo_root(folder).resolve() == expected.resolve()
        assert _git_subcommands(started) == ["rev-parse"]
    finally:
        test_red_phase._cleanup(root)


def test_a_folder_that_only_looks_like_a_repository_is_still_refused(tmp_path: Path) -> None:
    from eng_crew import git_skill

    (tmp_path / ".git").mkdir()
    with pytest.raises(git_skill.GitError):
        git_skill.repo_root(tmp_path)
