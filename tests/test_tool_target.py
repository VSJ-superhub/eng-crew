"""What a Bash or PowerShell tool call is recorded as having run.

Every agent CLI call runs in the run's own worktree, and the builder prefixes
its shell commands with `cd <worktree path> &&`. With the stored target cut at
60 characters, that prefix was the whole target: the run page showed a column
of paths instead of a column of commands.

These tests pin the cleanup — the prefix goes, the worktree path reads as `.`,
a heredoc keeps only its first line, a secret is redacted — plus the two
different lengths (200 stored, 60 on the one-line progress text), that no
stored row is rewritten, and that the run page still truncates with the full
target on hover.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from eng_crew.providers.claude_cli import (
    MAX_TARGET_CHARS,
    PROGRESS_TARGET_CHARS,
    summarize_event,
    tool_target,
)

WORKTREE = "C:/Users/alway/Projects/.eng-crew-worktrees/proj/ai-team_20261122-a-long-slug"


def _bash(command: str, name: str = "Bash") -> dict[str, Any]:
    return {"type": "tool_use", "id": "t1", "name": name,
            "input": {"command": command}}


# ── Criterion 1: a leading change-directory prefix is dropped ───────────────

def test_a_leading_cd_prefix_is_dropped_from_a_shell_target() -> None:
    assert tool_target(_bash(f"cd {WORKTREE} && pytest -q tests/"),
                       cwd=WORKTREE) == "pytest -q tests/"
    assert tool_target(_bash(f'cd "{WORKTREE}"; npm run build'),
                       cwd=WORKTREE) == "npm run build"
    assert tool_target(_bash(f"Set-Location {WORKTREE}; pytest -q",
                             name="PowerShell"), cwd=WORKTREE) == "pytest -q"


# ── Criterion 2: the worktree path inside the command reads as `.` ──────────

def test_the_worktree_path_inside_the_command_is_shown_as_a_dot() -> None:
    target = tool_target(
        _bash(f"pytest {WORKTREE}/tests/test_a.py --rootdir {WORKTREE}"),
        cwd=WORKTREE,
    )
    assert target == "pytest ./tests/test_a.py --rootdir ."
    assert WORKTREE not in target


def test_the_worktree_path_is_matched_whatever_its_separators() -> None:
    windows = WORKTREE.replace("/", "\\")
    target = tool_target(_bash("ruff check " + windows + chr(92) + "eng_crew"), cwd=WORKTREE)
    assert target == "ruff check ." + chr(92) + "eng_crew"


# ── Criterion 3: a heredoc keeps only its first line ───────────────────────

def test_a_heredoc_keeps_only_its_first_line() -> None:
    command = "python - <<'PY'\nimport sys\nprint(sys.version)\nPY"
    assert tool_target(_bash(command), cwd=WORKTREE) == "python - <<'PY'"


def test_a_plain_multiline_command_is_still_flattened_not_cut_to_one_line() -> None:
    assert tool_target(_bash("git add -A &&\ngit status"), cwd=WORKTREE) == (
        "git add -A && git status")


# ── Criterion 4: a secret's value is redacted ──────────────────────────────

def test_the_value_of_a_secret_looking_variable_is_redacted() -> None:
    assert tool_target(_bash("SUPABASE_KEY=abc123 pnpm dev"),
                       cwd=WORKTREE) == "SUPABASE_KEY=*** pnpm dev"
    assert tool_target(_bash("export API_TOKEN=x"),
                       cwd=WORKTREE) == "export API_TOKEN=***"
    assert tool_target(_bash('MY_SECRET="a b" DB_PASSWORD=hunter2 ./run.sh'),
                       cwd=WORKTREE) == "MY_SECRET=*** DB_PASSWORD=*** ./run.sh"
    # A variable that names nothing sensitive keeps its value.
    assert tool_target(_bash("NODE_ENV=production npm start"),
                       cwd=WORKTREE) == "NODE_ENV=production npm start"


# ── Criterion 5: the stored target keeps up to 200 characters ─────────────

def test_the_stored_target_keeps_up_to_two_hundred_characters() -> None:
    assert MAX_TARGET_CHARS == 200
    command = "pytest " + " ".join(f"tests/test_{i}.py" for i in range(40))
    target = tool_target(_bash(f"cd {WORKTREE} && {command}"), cwd=WORKTREE)
    assert len(target) == 200
    assert target.startswith("pytest tests/test_0.py")


# ── Criterion 6: the one-line progress text stays at 60 characters ────────

def test_the_progress_line_target_stays_at_sixty_characters() -> None:
    assert PROGRESS_TARGET_CHARS == 60
    command = "pytest " + " ".join(f"tests/test_{i}.py" for i in range(40))
    line = summarize_event({
        "type": "assistant",
        "message": {"content": [_bash(command)]},
    })
    assert line.startswith("Bash: ")
    assert len(line[len("Bash: "):]) == 60


# ── Criterion 7: rows already stored are left alone, with no migration ────

def test_an_existing_tool_call_row_is_never_rewritten(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from eng_crew import tracker

    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "runs.db")
    tracker.close_connection()
    tracker._init_db()
    conn = tracker._connect()
    with conn:
        run_id = conn.execute(
            "INSERT INTO runs (task_text, project_path, started_at, status)"
            " VALUES (?,?,?,?)",
            ("a task", str(tmp_path), "2026-11-22T00:00:00Z", "running"),
        ).lastrowid
    assert run_id is not None
    old = f"cd {WORKTREE} && pytest"
    tracker.log_tool_call_event(run_id, 0, "Bash", "2026-11-22T00:00:00Z", 5,
                                "success", old)
    # Re-opening the database must not migrate or rewrite the stored target.
    tracker.close_connection()
    tracker._init_db()
    [row] = tracker.get_run_tool_calls(run_id)
    assert row["target"] == old
    tracker.close_connection()


# ── Criterion 8: the run page truncates the column and shows it on hover ──

def test_the_run_page_truncates_the_target_and_shows_it_all_on_hover() -> None:
    source = (Path(__file__).resolve().parents[1]
              / "eng_crew/dashboard/frontend/src/pages/RunDetail.tsx").read_text(
                  encoding="utf-8")
    [line] = [ln for ln in source.splitlines() if "title={c.target" in ln]
    assert "truncate" in line
