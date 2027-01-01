"""Tests for the red-phase check.

These drive real git repositories and real pytest subprocesses: the check
exists to make a claim about code that no longer exists in the tree, and a
mocked git would not test the part that can actually be wrong.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import NoReturn

import repo_templates

from eng_crew import git_skill, verify
from eng_crew.verify import FAILED, PASSED, SKIPPED, new_test_files, verify_red

TAUTOLOGY = "def test_x():\n    assert True\n"


def _repo() -> Path:
    """A git repo with one committed test, pytest-detectable."""
    root = Path(tempfile.mkdtemp(prefix="engcrew_red_"))
    repo_templates.copy("red", _build_repo, root)
    return root


def _build_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True)
    (root / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_existing.py").write_text(TAUTOLOGY, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=root, check=True)


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _cleanup(root: Path) -> None:
    shutil.rmtree(root, ignore_errors=True)
    shutil.rmtree(root.parent / ".eng-crew-worktrees" / root.name, ignore_errors=True)


# --- change detection ---------------------------------------------------


def test_changed_paths_sees_untracked_and_modified_but_not_deleted() -> None:
    root = _repo()
    try:
        _write(root, "tests/test_new.py", TAUTOLOGY)
        _write(root, "app.py", "x = 1\n")
        (root / "tests" / "test_existing.py").unlink()
        changed = git_skill.changed_paths(root)
        assert "tests/test_new.py" in changed
        assert "app.py" in changed
        assert "tests/test_existing.py" not in changed
    finally:
        _cleanup(root)


def test_new_test_files_keeps_tests_and_conftest_only() -> None:
    root = _repo()
    try:
        _write(root, "tests/test_new.py", TAUTOLOGY)
        _write(root, "tests/conftest.py", "\n")
        _write(root, "app.py", "x = 1\n")
        assert new_test_files(root) == ["tests/conftest.py", "tests/test_new.py"]
    finally:
        _cleanup(root)


def _commit_all(root: Path) -> None:
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "builder's own commit"], cwd=root, check=True)


def test_a_builder_that_commits_its_tests_still_has_them_found_from_the_base() -> None:
    """Diffing against HEAD saw nothing once the builder committed; the base sees all."""
    root = _repo()
    try:
        base = git_skill.head_commit(root)
        _write(root, "tests/test_new.py", TAUTOLOGY)
        _commit_all(root)
        assert new_test_files(root) == []
        assert new_test_files(root, base) == ["tests/test_new.py"]
    finally:
        _cleanup(root)


def test_new_test_files_on_a_non_repo_is_empty_not_an_error() -> None:
    root = Path(tempfile.mkdtemp(prefix="engcrew_nogit_"))
    try:
        assert new_test_files(root) == []
    finally:
        shutil.rmtree(root, ignore_errors=True)


# --- the check itself ---------------------------------------------------


def test_test_that_needs_the_change_is_red() -> None:
    """The honest case: the test imports code the run created."""
    root = _repo()
    try:
        _write(root, "app.py", "def compute():\n    return 2\n")
        _write(
            root,
            "tests/test_feature.py",
            "from app import compute\n\n\ndef test_compute():\n    assert compute() == 2\n",
        )
        result = verify_red(root, timeout=120)
        assert result.status == PASSED, result.output
    finally:
        _cleanup(root)


def test_committed_work_is_replayed_against_the_run_base() -> None:
    """A builder's commit must not turn the red phase into a skip."""
    root = _repo()
    try:
        base = git_skill.head_commit(root)
        _write(root, "app.py", "def compute():\n    return 2\n")
        _write(
            root,
            "tests/test_feature.py",
            "from app import compute\n\n\ndef test_compute():\n    assert compute() == 2\n",
        )
        _commit_all(root)
        result = verify_red(root, base=base, timeout=120)
        assert result.status == PASSED, result.output
    finally:
        _cleanup(root)


def test_test_that_passes_without_the_change_is_not_red() -> None:
    """The failure this check exists for: a test that proves nothing."""
    root = _repo()
    try:
        _write(root, "app.py", "def compute():\n    return 2\n")
        _write(root, "tests/test_feature.py", "def test_compute():\n    assert 1 + 1 == 2\n")
        result = verify_red(root, timeout=120)
        assert result.status == FAILED
        assert "tests/test_feature.py" in result.output
    finally:
        _cleanup(root)


def test_a_test_only_run_is_still_failed_but_named_as_such() -> None:
    """A run that changed nothing outside its tests has no change to fail without.

    Telling it to "write a test that fails without the change" is advice it
    cannot follow, so the failure says what happened instead — and stays a
    failure.
    """
    root = _repo()
    try:
        base = git_skill.head_commit(root)
        _write(root, "tests/test_feature.py", "def test_compute():\n    assert 1 + 1 == 2\n")
        _write(root, "tests/conftest.py", "# fixtures\n")
        _write(root, "tests/helpers.py", "FAKE = {}\n")
        result = verify_red(root, base=base, timeout=120)
        assert result.status == FAILED, result.output
        assert "changed no file outside the tests" in result.output, result.output
        assert "no change to fail without" in result.output, result.output
        assert "tests/test_feature.py" in result.output
        assert "Write a test that fails without the change" not in result.output
        assert "by hand" in result.output, result.output
    finally:
        _cleanup(root)


def test_a_run_that_also_changed_source_keeps_the_old_message() -> None:
    """A source change exists, so the old advice still applies, word for word.

    The same tests get the test-only message until the run touches a source
    file: what decides the wording is the diff, not the tests.
    """
    root = _repo()
    try:
        base = git_skill.head_commit(root)
        _write(root, "tests/test_feature.py", "def test_compute():\n    assert 1 + 1 == 2\n")
        test_only = verify_red(root, base=base, timeout=120)
        assert "changed no file outside the tests" in test_only.output, test_only.output

        _write(root, "app.py", "def compute():\n    return 2\n")
        result = verify_red(root, base=base, timeout=120)
        assert result.status == FAILED, result.output
        assert result.output.startswith(f"These tests pass against {base[:12]}"), result.output
        assert "\n\nWrite a test that fails without the change.\n\n" in result.output
        assert "changed no file outside the tests" not in result.output
    finally:
        _cleanup(root)


def test_modified_test_file_is_replayed_against_the_old_code() -> None:
    root = _repo()
    try:
        _write(root, "app.py", "def compute():\n    return 2\n")
        _write(
            root,
            "tests/test_existing.py",
            TAUTOLOGY + "\n\ndef test_new_behaviour():\n    from app import compute\n"
            "    assert compute() == 2\n",
        )
        result = verify_red(root, timeout=120)
        assert result.status == PASSED, result.output
    finally:
        _cleanup(root)


def test_run_with_no_new_tests_is_skipped() -> None:
    root = _repo()
    try:
        _write(root, "app.py", "x = 1\n")
        assert verify_red(root, timeout=120).status == SKIPPED
    finally:
        _cleanup(root)


def test_conftest_alone_is_not_a_new_test() -> None:
    root = _repo()
    try:
        _write(root, "tests/conftest.py", "# fixtures\n")
        assert verify_red(root, timeout=120).status == SKIPPED
    finally:
        _cleanup(root)


def test_non_pytest_project_is_skipped() -> None:
    root = Path(tempfile.mkdtemp(prefix="engcrew_nopy_"))
    try:
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        assert verify_red(root, timeout=120).status == SKIPPED
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_leaves_no_worktree_behind() -> None:
    root = _repo()
    try:
        _write(root, "app.py", "def compute():\n    return 2\n")
        _write(root, "tests/test_feature.py", "from app import compute\n\n\ndef test_c():\n    assert compute() == 2\n")
        before = git_skill.list_worktrees(root)
        verify_red(root, timeout=120)
        after = git_skill.list_worktrees(root)
        assert after == before
        assert not any("redphase" in w["path"] for w in after)
    finally:
        _cleanup(root)


# --- the replay itself failing to launch --------------------------------
#
# The red phase shells out like every other check. A pytest the probe found
# but that then would not start used to be recorded as a skip, which reads as
# "there was nothing to replay" — the one thing it did not mean.


def _stage_a_red_test(root: Path) -> None:
    _write(root, "app.py", "def compute():\n    return 2\n")
    _write(
        root,
        "tests/test_feature.py",
        "from app import compute\n\n\ndef test_compute():\n    assert compute() == 2\n",
    )


def test_launch_failure_after_a_positive_probe_is_a_failed_red_check() -> None:
    root = _repo()
    boom = OSError(2, "[WinError 2] The system cannot find the file specified")
    real_launch = verify._launch

    def explode(cmd: list[str], cwd: Path, timeout: int) -> NoReturn:
        raise boom

    try:
        _stage_a_red_test(root)
        verify._launch = explode
        result = verify_red(root, timeout=120)
    finally:
        verify._launch = real_launch
        _cleanup(root)

    assert result.status == FAILED, result.output
    assert "WinError 2" in result.output


def test_red_phase_skips_when_the_test_runner_is_not_installed() -> None:
    """Genuinely absent is still a skip, in this path as in every other."""
    root = _repo()
    real_available = verify._tool_available
    try:
        _stage_a_red_test(root)
        verify._tool_available = lambda check: False
        result = verify_red(root, timeout=120)
    finally:
        verify._tool_available = real_available
        _cleanup(root)

    assert result.status == SKIPPED
    assert "not installed" in result.output


def test_red_phase_timeout_is_reported_as_it_is_today() -> None:
    """A timeout is a slow replay, not a verdict about the tests: unchanged."""
    root = _repo()
    real_launch = verify._launch

    def stall(cmd: list[str], cwd: Path, timeout: int) -> NoReturn:
        raise subprocess.TimeoutExpired(cmd, timeout)

    try:
        _stage_a_red_test(root)
        verify._launch = stall
        result = verify_red(root, timeout=7)
    finally:
        verify._launch = real_launch
        _cleanup(root)

    assert result.status == SKIPPED
    assert "timed out after 7s" in result.output


# --- inline tests inside changed source files ---------------------------
#
# Rust keeps its unit tests in a `#[cfg(test)]` module inside the source
# file, so path-based detection sees a run that wrote twenty tests as a run
# that wrote none. The untested-criteria check reads the added lines instead.

RUST_SOURCE = "pub fn compute() -> i32 {\n    1\n}\n"
RUST_INLINE_TESTS = """
#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn compute_is_one() {
        assert_eq!(compute(), 1);
    }

    #[tokio::test]
    async fn compute_is_one_async() {
        assert_eq!(compute(), 1);
    }
}
"""


def _rust_repo() -> Path:
    """A git repo with a committed Rust source file and no tests in it."""
    root = Path(tempfile.mkdtemp(prefix="engcrew_rust_"))
    repo_templates.copy("rust", _build_rust_repo, root)
    return root


def _build_rust_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True)
    (root / "Cargo.toml").write_text("[package]\nname = \"p\"\n", encoding="utf-8")
    _write(root, "core/src/project.rs", RUST_SOURCE)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=root, check=True)


def test_inline_rust_tests_in_a_changed_source_are_found() -> None:
    """Criterion 1: #[test]/#[tokio::test] added to a .rs source counts."""
    root = _rust_repo()
    try:
        _write(root, "core/src/project.rs", RUST_SOURCE + RUST_INLINE_TESTS)
        assert verify.inline_test_sources(root) == ["core/src/project.rs"]
    finally:
        _cleanup(root)


def test_a_changed_rust_source_with_no_test_functions_is_not_a_test() -> None:
    """Criterion 2: source changes alone stay untested."""
    root = _rust_repo()
    try:
        _write(root, "core/src/project.rs", "pub fn compute() -> i32 {\n    2\n}\n")
        assert verify.inline_test_sources(root) == []
    finally:
        _cleanup(root)


def test_inline_tests_that_already_existed_do_not_count() -> None:
    """Criterion 3: detection reads the lines the run added, not the file."""
    root = Path(tempfile.mkdtemp(prefix="engcrew_rust_"))
    try:
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True)
        _write(root, "core/src/project.rs", RUST_SOURCE + RUST_INLINE_TESTS)
        subprocess.run(["git", "add", "-A"], cwd=root, check=True)
        subprocess.run(["git", "commit", "-qm", "base"], cwd=root, check=True)

        _write(
            root,
            "core/src/project.rs",
            "pub fn compute() -> i32 {\n    2\n}\n" + RUST_INLINE_TESTS,
        )
        assert verify.inline_test_sources(root) == []
    finally:
        _cleanup(root)


def test_an_untracked_rust_file_with_inline_tests_counts() -> None:
    root = _rust_repo()
    try:
        _write(root, "core/src/extra.rs", RUST_SOURCE + RUST_INLINE_TESTS)
        assert verify.inline_test_sources(root) == ["core/src/extra.rs"]
    finally:
        _cleanup(root)


def test_a_test_attribute_lookalike_is_not_a_test() -> None:
    root = _rust_repo()
    try:
        _write(
            root,
            "core/src/project.rs",
            RUST_SOURCE + "\n#[test_case(1)]\nfn helper() {}\n",
        )
        assert verify.inline_test_sources(root) == []
    finally:
        _cleanup(root)


def test_the_red_phase_still_replays_only_path_identified_tests() -> None:
    """Criterion 4: inline tests never stage a source file into the base tree."""
    root = _repo()
    try:
        _write(root, "core/src/project.rs", RUST_SOURCE + RUST_INLINE_TESTS)
        assert new_test_files(root) == []
        assert verify_red(root, timeout=120).status == SKIPPED
    finally:
        _cleanup(root)


def test_path_identified_rust_tests_are_detected_as_before() -> None:
    """Criterion 5: *_test.rs and tests/ keep being found by path."""
    root = _rust_repo()
    try:
        _write(root, "core/src/project_test.rs", RUST_INLINE_TESTS)
        _write(root, "tests/integration.rs", RUST_INLINE_TESTS)
        assert new_test_files(root) == ["core/src/project_test.rs", "tests/integration.rs"]
    finally:
        _cleanup(root)


def test_inline_detection_on_a_non_repo_is_empty_not_an_error() -> None:
    root = Path(tempfile.mkdtemp(prefix="engcrew_norepo_"))
    try:
        assert verify.inline_test_sources(root) == []
    finally:
        shutil.rmtree(root, ignore_errors=True)


# --- a run stacked on an earlier ticket's unmerged branch ---------------


def _stacked_repo() -> tuple[Path, str]:
    """A repo whose checkout sits on an earlier ticket's unmerged branch.

    The mainline branch knows nothing of `app.compute`; the ticket branch
    implements it and tests it. Returns the root and the ticket branch's tip,
    which is the base a follow-up run would be built on.
    """
    root = Path(tempfile.mkdtemp(prefix="engcrew_red_"))
    repo_templates.copy("stacked", _build_stacked_repo, root)
    return root, repo_templates.read_ref(root)


def _build_stacked_repo(root: Path) -> None:
    _build_repo(root)
    subprocess.run(["git", "checkout", "-q", "-b", "ai-team/prereq"], cwd=root, check=True)
    _write(root, "app.py", "def compute():\n    return 2\n")
    _write(
        root,
        "tests/test_feature.py",
        "from app import compute\n\n\ndef test_compute():\n    assert compute() == 2\n",
    )
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "prerequisite ticket"], cwd=root, check=True)


def test_follow_up_on_an_unmerged_branch_is_not_rejected_by_the_red_phase() -> None:
    """Criterion 1: the base already carries the feature, so it cannot judge.

    The follow-up only tightens a type annotation. Its new test exercises the
    prerequisite's feature, so it passes on the prerequisite's branch — the
    red phase must fall back to where that branch left mainline, where the
    feature does not exist at all.
    """
    root, base = _stacked_repo()
    try:
        _write(root, "app.py", "def compute() -> int:\n    return 2\n")
        _write(
            root,
            "tests/test_followup.py",
            "from app import compute\n\n\ndef test_annotated():\n"
            "    assert compute() == 2\n",
        )
        result = verify_red(root, base=base, timeout=120)
        assert result.status == PASSED, result.output
        assert "master" in result.output, result.output
    finally:
        _cleanup(root)


def test_run_based_on_mainline_whose_tests_prove_nothing_is_still_rejected() -> None:
    """Criterion 2: with nothing stacked under it, the base is the whole story."""
    root = _repo()
    try:
        base = git_skill.head_commit(root)
        _write(root, "app.py", "def compute():\n    return 2\n")
        _write(root, "tests/test_feature.py", "def test_compute():\n    assert 1 + 1 == 2\n")
        result = verify_red(root, base=base, timeout=120)
        assert result.status == FAILED, result.output
        assert "tests/test_feature.py" in result.output
    finally:
        _cleanup(root)


def test_a_stacked_tautology_is_still_rejected() -> None:
    """The fallback must not become an escape hatch for a test proving nothing."""
    root, base = _stacked_repo()
    try:
        _write(root, "tests/test_followup.py", TAUTOLOGY)
        result = verify_red(root, base=base, timeout=120)
        assert result.status == FAILED, result.output
        assert "tests/test_followup.py" in result.output
    finally:
        _cleanup(root)


def test_red_phase_names_the_base_it_compared_against() -> None:
    """Criterion 3: the run log says which base the comparison used."""
    root = _repo()
    try:
        base = git_skill.head_commit(root)
        _write(root, "app.py", "def compute():\n    return 2\n")
        _write(
            root,
            "tests/test_feature.py",
            "from app import compute\n\n\ndef test_c():\n    assert compute() == 2\n",
        )
        result = verify_red(root, base=base, timeout=120)
        assert result.status == PASSED, result.output
        assert base[:12] in result.output, result.output
        assert base[:12] in result.cmd, result.cmd
    finally:
        _cleanup(root)


def test_mainline_branch_is_found_and_merge_base_is_the_fork_point() -> None:
    root, base = _stacked_repo()
    try:
        assert git_skill.mainline_branch(root) == "master"
        fork = git_skill.merge_base(root, base, "master")
        assert fork == git_skill.merge_base(root, "master", "master")
    finally:
        _cleanup(root)


def test_mainline_prefers_the_local_branch_over_a_stale_origin_head() -> None:
    """A remote-tracking ref nobody has fetched lately is not the mainline.

    Reading a stale `origin/main` as mainline would make work already on the
    local `main` look unmerged, and send the red phase off to an older fork
    point where a test proving nothing could still fail.
    """
    root = _repo()
    try:
        subprocess.run(["git", "branch", "-q", "-m", "main"], cwd=root, check=True)
        stale = git_skill.head_commit(root)
        _write(root, "app.py", "x = 1\n")
        subprocess.run(["git", "add", "-A"], cwd=root, check=True)
        subprocess.run(["git", "commit", "-qm", "ahead of origin"], cwd=root, check=True)
        subprocess.run(["git", "update-ref", "refs/remotes/origin/main", stale],
                       cwd=root, check=True)
        subprocess.run(["git", "symbolic-ref", "refs/remotes/origin/HEAD",
                        "refs/remotes/origin/main"], cwd=root, check=True)
        assert git_skill.mainline_branch(root) == "main"
    finally:
        _cleanup(root)
