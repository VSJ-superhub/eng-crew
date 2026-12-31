"""
SQLite-backed run + token tracking for the eng-crew pipeline.
DB path is configured via ENG_CREW_DATA_DIR env var (default: .eng-crew/tracking.db).
"""
import json
import os
import sqlite3
import sys
import threading
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiosqlite

from . import run_marker
from .config import DATA_DIR, DB_PATH

try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except Exception as _e:
    print(f"[tracker] WARNING: could not create data dir {DATA_DIR}: {_e}", file=sys.stderr)

_lock = threading.Lock()


_local = threading.local()


def _connect() -> sqlite3.Connection:
    """Return this thread's connection, opening it on first use.

    Previously this opened a fresh connection on every call and nothing ever
    closed it — `with _connect() as conn:` commits but leaves the handle open.
    Those accumulated: in a long-lived dashboard process the count grows without
    bound, and under WAL the open handles block later writers ("database is
    locked").

    One connection per thread, reused, is enough: no tracker function opens a
    connection inside another's `with` block, so sharing cannot collapse two
    nested transactions into one. The handle is keyed by DB_PATH so repointing
    the database (tests, a different data dir) opens a fresh connection instead
    of silently reusing the old file's.
    """
    path = str(DB_PATH)
    conn = getattr(_local, "conn", None)
    if conn is not None:
        if getattr(_local, "path", None) == path:
            return conn
        close_connection()  # DB_PATH moved — drop the stale handle

    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    _local.conn = conn
    _local.path = path
    return conn


def close_connection() -> None:
    """Close this thread's connection, if it has one. Never raises."""
    conn = getattr(_local, "conn", None)
    _local.conn = None
    _local.path = None
    if conn is not None:
        try:
            conn.close()
        except Exception as e:
            print(f"[tracker] close_connection error: {e}", file=sys.stderr)


def _alter(conn, sql: str) -> None:
    """Apply one schema migration.

    Each statement is isolated: these all used to share a single try/except, so
    the first failure — reliably "duplicate column name: type" — skipped every
    migration after it, and a fresh database ended up missing later columns such
    as runs.log_path. An already-applied column is the normal case, not a
    problem worth reporting.
    """
    try:
        conn.execute(sql)
    except sqlite3.OperationalError as e:
        if "duplicate column name" not in str(e).lower():
            print(f"[tracker] MIGRATION WARNING: {sql[:70]}: {e}", file=sys.stderr)


# ── Project paths ─────────────────────────────────────────────────────────────
#
# Windows gives one directory two spellings — "C:/x" and "C:\x" — and callers
# pass whichever they have. Stored as-is, a ticket filed with one spelling was
# invisible to a filter asking with the other, so /api/backlog?project= and the
# ticket queue missed work. Everything that writes or compares a project path
# goes through these two functions.

def normalize_project_path(path: str | Path | None) -> str:
    """The one spelling of a project path that gets stored.

    Separators are folded to the platform's own and the path is collapsed
    (".." , "." and a trailing separator go). Case is kept: it is what a person
    reads. An empty or missing path stays empty rather than becoming ".".
    """
    if path is None:
        return ""
    text = str(path).strip()
    if not text:
        return ""
    return os.path.normpath(text.replace("\\", "/"))


def project_path_key(path: str | Path | None) -> str:
    """The comparison key for a project path: slash style and case folded.

    Both are folded on every platform, exactly as the dashboard frontend does,
    so the backend and the UI cannot disagree about which project a ticket
    belongs to. The trade is that two POSIX directories differing only in case
    — or one with a literal backslash in its name — count as one project. A
    project path is a checkout root a person typed, so that is a price worth
    paying for one answer per project.
    """
    return normalize_project_path(path).replace("\\", "/").lower()


#: Matches `backlog_items.project_path` against :func:`project_path_key`.
_PATH_KEY_SQL = r"LOWER(REPLACE(project_path, '\', '/'))"


def _project_id_for_path(conn: sqlite3.Connection, path: str | Path | None) -> int | None:
    """The id of the registered project at `path`, however either is spelled."""
    key = project_path_key(path)
    if not key:
        return None
    for row in conn.execute("SELECT id, project_path FROM projects").fetchall():
        if project_path_key(row["project_path"]) == key:
            return int(row["id"])
    return None


def _project_clause(conn: sqlite3.Connection, path: str | Path | None) -> tuple[str, list[Any]]:
    """SQL matching one project's tickets, by path key or by project_id.

    The id is the stronger match — a ticket linked to the project belongs to it
    whatever its path says — so both are tried.
    """
    params: list[Any] = [project_path_key(path)]
    clause = f"{_PATH_KEY_SQL} = ?"
    project_id = _project_id_for_path(conn, path)
    if project_id is not None:
        clause += " OR project_id = ?"
        params.append(project_id)
    return f"({clause})", params


def _backfill_project_paths(conn: sqlite3.Connection) -> int:
    """Give every existing ticket one spelling of its path, and its project_id.

    Rows written before normalization carry either spelling and most carry no
    project_id at all. Returns how many rows changed; nothing changes on a
    second pass.
    """
    projects = {
        project_path_key(r["project_path"]): r["id"]
        for r in conn.execute("SELECT id, project_path FROM projects").fetchall()
    }
    changed = 0
    for row in conn.execute(
        "SELECT id, project_path, project_id FROM backlog_items"
    ).fetchall():
        raw = row["project_path"]
        if not raw:
            continue
        normalized = normalize_project_path(raw)
        project_id = row["project_id"] or projects.get(project_path_key(raw))
        if normalized == raw and project_id == row["project_id"]:
            continue
        conn.execute(
            "UPDATE backlog_items SET project_path=?, project_id=? WHERE id=?",
            (normalized, project_id, row["id"]),
        )
        changed += 1
    return changed


def backfill_project_paths() -> int:
    """Run the project-path backfill on demand. Returns the rows changed."""
    with _lock:
        with _connect() as con:
            return _backfill_project_paths(con)


def _migrate_ticket_statuses(conn) -> None:
    """Map pre-lifecycle ticket statuses onto the lifecycle, once.

    Only non-subtask rows are touched: subtasks are run bookkeeping and keep
    their own pending/running/done/failed states. Each rewrite is recorded as a
    ticket event so a migrated ticket still has a history.
    """
    from .tickets import LEGACY_STATUS

    for legacy, current in LEGACY_STATUS.items():
        if legacy == current:
            continue
        rows = conn.execute(
            "SELECT id FROM backlog_items WHERE status=? AND COALESCE(type,'') != 'subtask'",
            (legacy,),
        ).fetchall()
        if not rows:
            continue
        conn.execute(
            "UPDATE backlog_items SET status=? WHERE status=? AND COALESCE(type,'') != 'subtask'",
            (current, legacy),
        )
        conn.executemany(
            """INSERT INTO ticket_events (ticket_id, from_status, to_status, actor, note)
               VALUES (?, ?, ?, 'migration', 'status migrated to the ticket lifecycle')""",
            [(r[0], legacy, current) for r in rows],
        )


def _init_db() -> None:
    with _connect() as _conn:
        _conn.executescript("""
            CREATE TABLE IF NOT EXISTS runs (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                task_text       TEXT    NOT NULL,
                project_path    TEXT    NOT NULL,
                started_at      TEXT    NOT NULL,
                finished_at     TEXT,
                status          TEXT    NOT NULL DEFAULT 'running',
                total_subtasks  INTEGER,
                current_subtask_idx INTEGER DEFAULT 0,
                current_subtask_desc TEXT,
                total_cost_usd  REAL    NOT NULL DEFAULT 0.0,
                final_summary   TEXT
            );

            CREATE TABLE IF NOT EXISTS subtask_events (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id          INTEGER NOT NULL REFERENCES runs(id),
                subtask_idx     INTEGER NOT NULL,
                agent_name      TEXT    NOT NULL,
                provider        TEXT    NOT NULL,
                model           TEXT    NOT NULL,
                input_tokens    INTEGER NOT NULL DEFAULT 0,
                output_tokens   INTEGER NOT NULL DEFAULT 0,
                cost_usd        REAL    NOT NULL DEFAULT 0.0,
                timestamp       TEXT    NOT NULL
            );

            -- One row per tool the agent used during a run: what it was, when
            -- it started, how long it took, how it ended. Deliberately apart
            -- from subtask_events, which is the cost/token ledger a ticket's
            -- spend is computed from — a tool call costs nothing and must not
            -- show up there.
            CREATE TABLE IF NOT EXISTS tool_call_events (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id      INTEGER NOT NULL REFERENCES runs(id),
                subtask_idx INTEGER NOT NULL DEFAULT -1,
                tool_name   TEXT    NOT NULL,
                -- What the call acted on: the file read or edited, the command
                -- run, the pattern searched. A tool name alone cannot be read
                -- as a sentence; this is what makes the trace a story.
                target      TEXT    NOT NULL DEFAULT '',
                started_at  TEXT    NOT NULL,
                duration_ms INTEGER NOT NULL DEFAULT 0,
                outcome     TEXT    NOT NULL DEFAULT 'success'
            );
            CREATE INDEX IF NOT EXISTS idx_tool_call_events_run
                ON tool_call_events(run_id, id);

            -- The agent's own narration, one row per thing it said, in order.
            -- Kept apart from runs.current_subtask_desc, which is a single
            -- field the next line overwrites: a run's reasoning is a sequence
            -- and the last line of it is not the story.
            CREATE TABLE IF NOT EXISTS run_narration_events (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id      INTEGER NOT NULL REFERENCES runs(id),
                subtask_idx INTEGER NOT NULL DEFAULT -1,
                text        TEXT    NOT NULL,
                created_at  TEXT    NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_run_narration_events_run
                ON run_narration_events(run_id, id);

            -- A ticket is a backlog_item that is not a subtask: the unit of work.
            -- `status` runs the lifecycle in eng_crew/tickets.py; subtask rows
            -- keep their own pending/running/done/failed states.
            CREATE TABLE IF NOT EXISTS backlog_items (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                title               TEXT NOT NULL,
                -- What a person reads: a name of a few words and a one-sentence
                -- summary. '' means none, and the title is shown instead.
                name                TEXT DEFAULT '',
                summary             TEXT DEFAULT '',
                -- The agent prompt: the request as it was made.
                description         TEXT NOT NULL,
                project_path        TEXT NOT NULL,
                claude_md_path      TEXT NOT NULL,
                priority            INTEGER DEFAULT 50,
                status              TEXT DEFAULT 'backlog',
                acceptance_criteria TEXT DEFAULT '',
                -- What this ticket may spend across all of its runs. NULL means
                -- "the configured default" (ENG_CREW_TICKET_BUDGET_USD), so
                -- changing that default moves every ticket that never set one.
                budget_usd          REAL,
                -- The ticket ids this one waits on, as a JSON array. '' (or
                -- '[]') means nothing to wait for, which is what every ticket
                -- written before dependencies existed says.
                depends_on          TEXT DEFAULT '',
                -- Which part of the product this ticket belongs to: a short
                -- per-project label ("Engine", "Website") the planner assigns
                -- and the roadmap groups by. '' means nobody has said, and the
                -- roadmap shows those together as "Unassigned".
                area                TEXT DEFAULT '',
                plan_id             INTEGER REFERENCES project_plans(id),
                created_at          TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
            );

            -- Every accepted ticket status change, with who made it. Append-only.
            CREATE TABLE IF NOT EXISTS ticket_events (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                ticket_id   INTEGER NOT NULL REFERENCES backlog_items(id),
                from_status TEXT NOT NULL DEFAULT '',
                to_status   TEXT NOT NULL,
                actor       TEXT NOT NULL DEFAULT 'system',
                note        TEXT NOT NULL DEFAULT '',
                -- 1 when a person changed the status by hand.
                manual      INTEGER NOT NULL DEFAULT 0,
                created_at  TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
            );
            CREATE INDEX IF NOT EXISTS idx_ticket_events_ticket
                ON ticket_events(ticket_id, id);
            CREATE TABLE IF NOT EXISTS sprint_plans (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id      INTEGER,
                plan_json   TEXT NOT NULL,
                approved    INTEGER DEFAULT 0,
                created_at  TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
                approved_at TEXT
            );

            CREATE TABLE IF NOT EXISTS memories (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id        INTEGER REFERENCES runs(id),
                project_path  TEXT    NOT NULL DEFAULT '',
                date          TEXT    NOT NULL,
                title         TEXT    NOT NULL DEFAULT '',
                task          TEXT    NOT NULL DEFAULT '',
                what_worked   TEXT    NOT NULL DEFAULT '',
                what_didnt    TEXT    NOT NULL DEFAULT '',
                lesson        TEXT    NOT NULL DEFAULT '',
                files_touched TEXT    NOT NULL DEFAULT '',
                raw_text      TEXT    NOT NULL DEFAULT '',
                created_at    TEXT    DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
            );

            CREATE TABLE IF NOT EXISTS projects (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                name            TEXT NOT NULL,
                project_path    TEXT NOT NULL UNIQUE,
                claude_md_path  TEXT NOT NULL,
                repo_url        TEXT DEFAULT '',
                default_branch  TEXT DEFAULT 'main',
                tech_stack      TEXT DEFAULT '[]',
                test_command    TEXT DEFAULT 'pytest',
                description     TEXT DEFAULT '',
                -- Whether eng-crew pulls this project's next ready ticket by
                -- itself (eng_crew/autopilot.py), and what those builds may
                -- spend in one day. NULL reads as the configured default cap.
                autopilot_enabled       INTEGER DEFAULT 0,
                autopilot_daily_cap_usd REAL,
                -- 1 when other people work on the repository too: its lessons
                -- and this computer's other projects' stay apart.
                shared          INTEGER DEFAULT 0,
                -- The GitHub issue import (eng_crew/github_sync.py): the
                -- switch, and the `gh` account name ('' is the active one).
                -- Never a token.
                github_sync     INTEGER DEFAULT 0,
                github_account  TEXT DEFAULT '',
                -- 1 when a finished ticket gets a pull request by itself
                -- (eng_crew/pull_requests.py).
                auto_pr         INTEGER DEFAULT 0,
                -- NULL reads as ENG_CREW_WIP_LIMIT.
                wip_limit       INTEGER,
                active          INTEGER DEFAULT 1,
                created_at      TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
            );

            CREATE TABLE IF NOT EXISTS project_plans (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id   INTEGER NOT NULL REFERENCES projects(id),
                goal         TEXT NOT NULL,
                status       TEXT DEFAULT 'active',
                created_at   TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
                updated_at   TEXT
            );

            CREATE TABLE IF NOT EXISTS partial_memories (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id         INTEGER NOT NULL REFERENCES runs(id),
                subtask_id     TEXT NOT NULL,
                outcome        TEXT NOT NULL,
                lesson_hint    TEXT,
                created_at     TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
            );

            CREATE TABLE IF NOT EXISTS subtask_cache (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                project_path    TEXT NOT NULL,
                subtask_hash    TEXT NOT NULL,
                description     TEXT NOT NULL,
                target_files    TEXT NOT NULL,
                patch           TEXT NOT NULL,
                created_at      TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
                UNIQUE(project_path, subtask_hash)
            );

            CREATE TABLE IF NOT EXISTS subtask_reviews (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id          INTEGER NOT NULL REFERENCES runs(id),
                subtask_id      TEXT,
                description     TEXT,
                agent_type      TEXT,
                target_files    TEXT,
                exec_summary    TEXT,
                tests_passed    INTEGER,
                clarification_question TEXT,
                clarification_response TEXT,
                clarification_options  TEXT,
                status          TEXT NOT NULL DEFAULT 'pending',
                created_at      TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
                resolved_at     TEXT
            );

            -- The GitHub issue a ticket was imported from. One ticket for each
            -- issue in a project, which is what makes a second sync harmless.
            CREATE TABLE IF NOT EXISTS github_issues (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                project_key  TEXT NOT NULL,
                host         TEXT NOT NULL,
                repo         TEXT NOT NULL COLLATE NOCASE,
                number       INTEGER NOT NULL,
                ticket_id    INTEGER NOT NULL REFERENCES backlog_items(id),
                -- The issue text last seen, and what was written from it.
                seen_hash    TEXT NOT NULL DEFAULT '',
                imported     TEXT NOT NULL DEFAULT '{}',
                -- Why autopilot holds the ticket, and what blocks the issue.
                hold         TEXT NOT NULL DEFAULT '',
                blockers     TEXT NOT NULL DEFAULT '[]',
                -- 1 while eng-crew's "in progress" label is on the issue.
                label_on     INTEGER NOT NULL DEFAULT 0,
                UNIQUE(project_key, host, repo, number)
            );
            CREATE INDEX IF NOT EXISTS idx_github_issues_ticket
                ON github_issues(ticket_id);

            -- A task list on its way to GitHub, and a change to one issue that
            -- was shown to a person (eng_crew/github_publish.py). Neither is a
            -- ticket: GitHub holds the only task list.
            CREATE TABLE IF NOT EXISTS issue_drafts (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                project_key TEXT NOT NULL,
                data        TEXT NOT NULL,
                created_at  TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
            );
            CREATE TABLE IF NOT EXISTS issue_changes (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                project_key TEXT NOT NULL,
                data        TEXT NOT NULL,
                created_at  TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
            );

            -- One check of a shared pull request (eng_crew/shared_review.py):
            -- the commits it saw, its result and cost, and what a person did.
            CREATE TABLE IF NOT EXISTS pr_checks (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                project_key     TEXT NOT NULL,
                host            TEXT NOT NULL,
                repo            TEXT NOT NULL COLLATE NOCASE,
                number          INTEGER NOT NULL,
                checked_by      TEXT NOT NULL,
                report          TEXT NOT NULL DEFAULT '{}',
                cost_usd        REAL NOT NULL DEFAULT 0,
                action          TEXT NOT NULL DEFAULT '',
                action_by       TEXT NOT NULL DEFAULT '',
                override_reason TEXT NOT NULL DEFAULT '',
                created_at      TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
                action_at       TEXT
            );

            -- Facts about eng-crew as a whole rather than one project or run:
            -- the account-wide pause a Claude usage limit puts on autopilot
            -- (eng_crew/autopilot.py), shared by every process that pulls.
            CREATE TABLE IF NOT EXISTS app_state (
                key         TEXT PRIMARY KEY,
                value       TEXT NOT NULL,
                updated_at  TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
            );
        """)

    # Migrations — wrapped in _lock to prevent concurrent schema changes on startup
    with _lock:
        try:
            _mig = _connect()
            se_cols = [r[1] for r in _mig.execute("PRAGMA table_info(subtask_events)").fetchall()]
            if "specialist_name" not in se_cols:
                _alter(_mig, "ALTER TABLE subtask_events ADD COLUMN specialist_name TEXT DEFAULT ''")
            if "result_text" not in se_cols:
                _alter(_mig, "ALTER TABLE subtask_events ADD COLUMN result_text TEXT DEFAULT ''")
            run_cols = [r[1] for r in _mig.execute("PRAGMA table_info(runs)").fetchall()]
            if "final_summary" not in run_cols:
                _alter(_mig, "ALTER TABLE runs ADD COLUMN final_summary TEXT")
            if "current_subtask_idx" not in run_cols:
                _alter(_mig, "ALTER TABLE runs ADD COLUMN current_subtask_idx INTEGER DEFAULT 0")
            if "current_subtask_desc" not in run_cols:
                _alter(_mig, "ALTER TABLE runs ADD COLUMN current_subtask_desc TEXT")
            sp_cols = [r[1] for r in _mig.execute("PRAGMA table_info(sprint_plans)").fetchall()]
            if "design_text" not in sp_cols:
                _alter(_mig, "ALTER TABLE sprint_plans ADD COLUMN design_text TEXT DEFAULT ''")
            if "critique_text" not in sp_cols:
                _alter(_mig, "ALTER TABLE sprint_plans ADD COLUMN critique_text TEXT DEFAULT ''")
            bl_cols = [r[1] for r in _mig.execute("PRAGMA table_info(backlog_items)").fetchall()]
            if "type" not in bl_cols:
                _alter(_mig, "ALTER TABLE backlog_items ADD COLUMN type TEXT DEFAULT 'feature'")
            if "project_id" not in bl_cols:
                _alter(_mig, "ALTER TABLE backlog_items ADD COLUMN project_id INTEGER REFERENCES projects(id)")
                # Back-fill project_id from project_path
                _mig.execute("""
                    UPDATE backlog_items SET project_id = (
                        SELECT id FROM projects WHERE projects.project_path = backlog_items.project_path LIMIT 1
                    ) WHERE project_id IS NULL
                """)
            if "run_id" not in bl_cols:
                _alter(_mig, "ALTER TABLE backlog_items ADD COLUMN run_id INTEGER REFERENCES runs(id)")
            if "subtask_id" not in bl_cols:
                _alter(_mig, "ALTER TABLE backlog_items ADD COLUMN subtask_id TEXT")
            if "type" not in bl_cols:
                _alter(_mig, "ALTER TABLE backlog_items ADD COLUMN type TEXT DEFAULT 'issue'")
            if "agent_type" not in bl_cols:
                _alter(_mig, "ALTER TABLE backlog_items ADD COLUMN agent_type TEXT DEFAULT ''")
            if "target_files" not in bl_cols:
                _alter(_mig, "ALTER TABLE backlog_items ADD COLUMN target_files TEXT DEFAULT ''")
            if "pause_requested" not in run_cols:
                _alter(_mig, "ALTER TABLE runs ADD COLUMN pause_requested INTEGER DEFAULT 0")
            if "replans" not in sp_cols:
                _alter(_mig, "ALTER TABLE sprint_plans ADD COLUMN replans TEXT DEFAULT '[]'")
            pp_cols = [r[1] for r in _mig.execute("PRAGMA table_info(project_plans)").fetchall()]
            if "review_result" not in pp_cols:
                _alter(_mig, "ALTER TABLE project_plans ADD COLUMN review_result TEXT DEFAULT ''")
            gh_cols = [r[1] for r in _mig.execute("PRAGMA table_info(github_issues)").fetchall()]
            if "label_on" not in gh_cols:
                _alter(_mig, "ALTER TABLE github_issues"
                             " ADD COLUMN label_on INTEGER NOT NULL DEFAULT 0")
            if "preprocessor_details" not in se_cols:
                _alter(_mig, "ALTER TABLE subtask_events ADD COLUMN preprocessor_details TEXT")
            if "business_summary" not in sp_cols:
                _alter(_mig, "ALTER TABLE sprint_plans ADD COLUMN business_summary TEXT DEFAULT ''")
            run_cols = [r[1] for r in _mig.execute("PRAGMA table_info(runs)").fetchall()]
            if "hitl_decision" not in run_cols:
                _alter(_mig, "ALTER TABLE runs ADD COLUMN hitl_decision TEXT DEFAULT NULL")
            bl_cols = [r[1] for r in _mig.execute("PRAGMA table_info(backlog_items)").fetchall()]
            if "diff_text" not in bl_cols:
                _alter(_mig, "ALTER TABLE backlog_items ADD COLUMN diff_text TEXT DEFAULT ''")
            sr_cols = [r[1] for r in _mig.execute("PRAGMA table_info(subtask_reviews)").fetchall()]
            if "clarification_question" not in sr_cols:
                _alter(_mig, "ALTER TABLE subtask_reviews ADD COLUMN clarification_question TEXT")
            if "clarification_response" not in sr_cols:
                _alter(_mig, "ALTER TABLE subtask_reviews ADD COLUMN clarification_response TEXT")
            if "clarification_options" not in sr_cols:
                _alter(_mig, "ALTER TABLE subtask_reviews ADD COLUMN clarification_options TEXT")
            tce_cols = [r[1] for r in _mig.execute("PRAGMA table_info(tool_call_events)").fetchall()]
            if tce_cols and "target" not in tce_cols:
                _alter(_mig, "ALTER TABLE tool_call_events ADD COLUMN target TEXT NOT NULL DEFAULT ''")
            if "log_path" not in run_cols:
                _alter(_mig, "ALTER TABLE runs ADD COLUMN log_path TEXT")
            # Tickets: acceptance criteria, the run that attempted the ticket,
            # and the lifecycle statuses. Adding acceptance_criteria is what
            # marks a database as pre-ticket, so the status backfill rides along
            # with it and runs exactly once.
            if "acceptance_criteria" not in bl_cols:
                _alter(_mig, "ALTER TABLE backlog_items ADD COLUMN acceptance_criteria TEXT DEFAULT ''")
                _migrate_ticket_statuses(_mig)
            if "plan_id" not in bl_cols:
                _alter(_mig, "ALTER TABLE backlog_items ADD COLUMN plan_id INTEGER REFERENCES project_plans(id)")
            # A ticket's spend authority. Left NULL for existing tickets so they
            # pick up the configured default rather than being frozen at it.
            if "budget_usd" not in bl_cols:
                _alter(_mig, "ALTER TABLE backlog_items ADD COLUMN budget_usd REAL")
            # What a ticket waits on. Empty for every existing ticket, so they
            # keep behaving exactly as they did: nothing to wait for.
            if "depends_on" not in bl_cols:
                _alter(_mig, "ALTER TABLE backlog_items ADD COLUMN depends_on TEXT DEFAULT ''")
            # Which part of the product a ticket belongs to. Empty for every
            # existing ticket, which the roadmap reads as "Unassigned".
            if "area" not in bl_cols:
                _alter(_mig, "ALTER TABLE backlog_items ADD COLUMN area TEXT DEFAULT ''")
            # The user-facing name and summary. Empty for every existing ticket,
            # which shows its title and builds as it did before.
            for column in ("name", "summary"):
                if column not in bl_cols:
                    _alter(_mig, f"ALTER TABLE backlog_items ADD COLUMN {column} TEXT DEFAULT ''")
            # The branch a run produced. The retro reads a shipped ticket's
            # history back and wants to know which files its runs touched;
            # without the branch there is nothing to diff against.
            if "git_branch" not in run_cols:
                _alter(_mig, "ALTER TABLE runs ADD COLUMN git_branch TEXT DEFAULT ''")
            # The tests the run's last gate run found failed, as JSON
            # (eng_crew/failed_tests.py).
            if "failed_tests" not in run_cols:
                _alter(_mig, "ALTER TABLE runs ADD COLUMN failed_tests TEXT DEFAULT ''")
            # What the run forked from, and why. A ticket's run may be stacked
            # on its prerequisites' unmerged branches (eng_crew/basing.py), and
            # "which code was this built on" is unanswerable after the fact
            # without recording it.
            if "base_branch" not in run_cols:
                _alter(_mig, "ALTER TABLE runs ADD COLUMN base_branch TEXT DEFAULT ''")
            if "base_reason" not in run_cols:
                _alter(_mig, "ALTER TABLE runs ADD COLUMN base_reason TEXT DEFAULT ''")
            # The random marker a run writes into its commit
            # (eng_crew/run_marker.py). Empty for every existing run, whose
            # commit carries only its id.
            if "commit_marker" not in run_cols:
                _alter(_mig, "ALTER TABLE runs ADD COLUMN commit_marker TEXT DEFAULT ''")
            # A run's pushed branch and pull request (eng_crew/pull_requests.py).
            for column, kind in (("pr_branch", "TEXT DEFAULT ''"),
                                 ("pr_url", "TEXT DEFAULT ''"),
                                 ("pr_number", "INTEGER")):
                if column not in run_cols:
                    _alter(_mig, f"ALTER TABLE runs ADD COLUMN {column} {kind}")
            if "ticket_id" not in run_cols:
                _alter(_mig, "ALTER TABLE runs ADD COLUMN ticket_id INTEGER REFERENCES backlog_items(id)")
                _mig.execute(
                    """UPDATE runs SET ticket_id = (
                           SELECT b.id FROM backlog_items b
                           WHERE b.run_id = runs.id AND COALESCE(b.type,'') != 'subtask'
                           ORDER BY b.id ASC LIMIT 1
                       ) WHERE ticket_id IS NULL"""
                )
            # A status a person set by hand is told apart from a lifecycle step.
            event_cols = [r[1] for r in _mig.execute("PRAGMA table_info(ticket_events)")]
            if "manual" not in event_cols:
                _alter(_mig, "ALTER TABLE ticket_events"
                             " ADD COLUMN manual INTEGER NOT NULL DEFAULT 0")
            # Whether the queue pulls this project's next ready ticket by
            # itself, and what it may spend doing so in one day. 0 and NULL for
            # every existing project: autopilot is off until somebody asks for
            # it, and NULL reads as the configured default cap.
            proj_cols = [r[1] for r in _mig.execute("PRAGMA table_info(projects)").fetchall()]
            if "autopilot_enabled" not in proj_cols:
                _alter(_mig, "ALTER TABLE projects ADD COLUMN autopilot_enabled INTEGER DEFAULT 0")
            if "autopilot_daily_cap_usd" not in proj_cols:
                _alter(_mig, "ALTER TABLE projects ADD COLUMN autopilot_daily_cap_usd REAL")
            # Off for every existing project, so nothing changes until a person
            # says a repository is shared.
            if "shared" not in proj_cols:
                _alter(_mig, "ALTER TABLE projects ADD COLUMN shared INTEGER DEFAULT 0")
            for column, kind in (("github_sync", "INTEGER DEFAULT 0"),
                                 ("github_account", "TEXT DEFAULT ''"),
                                 ("auto_pr", "INTEGER DEFAULT 0"),
                                 ("wip_limit", "INTEGER")):
                if column not in proj_cols:
                    _alter(_mig, f"ALTER TABLE projects ADD COLUMN {column} {kind}")
            # One spelling per project path, and the project_id that goes with
            # it, for the rows written before normalization. Idempotent, so it
            # needs no marker of its own: a database already backfilled gets
            # one read and no writes.
            repaired = _backfill_project_paths(_mig)
            if repaired:
                print(f"[tracker] normalized the project path of {repaired} ticket(s)",
                      file=sys.stderr)
            _mig.commit()
            # NB: no close() — the handle is pooled and reused (see _connect).
        except Exception as e:
            print(f"[tracker] MIGRATION WARNING: {e}", file=sys.stderr)


#: How long a ticket may sit in in_progress with no run before cleanup treats the
#: claim as abandoned and returns it to backlog.
ORPHAN_CLAIM_GRACE_MINUTES = 15


# A ticket's run_id is its latest run, and a rebuilt ticket keeps pointing at
# the previous attempt until the new build process creates its run. Only a run
# that started at or after the ticket's latest claim (its move to in_progress)
# speaks for the attempt in flight; judging the new claim by the old run's
# result rejected every rebuild a second after it was requested.
_RUN_IS_CURRENT = """(SELECT r.started_at FROM runs r WHERE r.id = b.run_id)
      >= COALESCE((SELECT MAX(e.created_at) FROM ticket_events e
                   WHERE e.ticket_id = b.id AND e.to_status = 'in_progress'), '')"""


def cleanup_stale_backlog_items() -> int:
    """Unstick work whose run is over but whose row still says it is in flight.

    Tickets and subtasks are unstuck differently because they mean different
    things. A ticket left in `in_progress` by a finished run has had its attempt
    made: a run that landed moves it to `in_review` (a human or QA still has to
    accept it), a run that failed moves it to `rejected`, and a ticket with no
    run at all goes back to `backlog`. Subtasks are run bookkeeping and keep
    their own pending/running/done/failed states.

    Returns the number of rows fixed.
    """
    from .tickets import BACKLOG, IN_PROGRESS, IN_REVIEW, REJECTED

    landed = ("completed", "unverified")
    lost = ("failed", "rejected", "aborted")

    def _resolve_tickets(conn, to_status: str, run_statuses: tuple[str, ...], note: str) -> int:
        placeholders = ",".join("?" * len(run_statuses))
        rows = conn.execute(
            f"""SELECT b.id FROM backlog_items b
                WHERE b.status=? AND COALESCE(b.type,'') != 'subtask' AND b.run_id IS NOT NULL
                  AND b.run_id IN (SELECT id FROM runs WHERE status IN ({placeholders}))
                  AND {_RUN_IS_CURRENT}""",
            (IN_PROGRESS, *run_statuses),
        ).fetchall()
        if not rows:
            return 0
        ids = [r[0] for r in rows]
        id_places = ",".join("?" * len(ids))
        conn.execute(
            f"UPDATE backlog_items SET status=? WHERE id IN ({id_places})",
            (to_status, *ids),
        )
        conn.executemany(
            """INSERT INTO ticket_events (ticket_id, from_status, to_status, actor, note)
               VALUES (?, ?, ?, 'cleanup', ?)""",
            [(i, IN_PROGRESS, to_status, note) for i in ids],
        )
        return len(ids)

    try:
        with _lock:
            with _connect() as conn:
                # "unverified" counts as landed: the change is there, it is the
                # evidence that is missing. Leaving it out strands the ticket.
                fixed = _resolve_tickets(
                    conn, IN_REVIEW, landed, "run finished; ticket awaits review"
                )
                fixed += _resolve_tickets(
                    conn, REJECTED, lost, "run failed"
                )

                # A dispatch claims its ticket before the build process that
                # creates the run has started — and that process runs this very
                # cleanup on import. Only a claim that has sat run-less for a
                # while is an orphan.
                orphans = conn.execute(
                    f"""SELECT b.id FROM backlog_items b
                       WHERE b.status=? AND COALESCE(b.type,'') != 'subtask'
                         AND (b.run_id IS NULL OR NOT {_RUN_IS_CURRENT})
                         AND COALESCE((SELECT MAX(e.created_at) FROM ticket_events e
                                       WHERE e.ticket_id = b.id), '')
                             < strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)""",
                    (IN_PROGRESS, f"-{ORPHAN_CLAIM_GRACE_MINUTES} minutes"),
                ).fetchall()
                if orphans:
                    ids = [r[0] for r in orphans]
                    conn.execute(
                        f"UPDATE backlog_items SET status=? WHERE id IN ({','.join('?' * len(ids))})",
                        (BACKLOG, *ids),
                    )
                    conn.executemany(
                        """INSERT INTO ticket_events (ticket_id, from_status, to_status, actor, note)
                           VALUES (?, ?, ?, 'cleanup', 'in progress with no run')""",
                        [(i, IN_PROGRESS, BACKLOG) for i in ids],
                    )
                    fixed += len(ids)

                # Subtasks of a finished run that the executor never reached.
                subtask_fixed = 0
                for status, run_statuses in (("done", landed), ("failed", lost)):
                    cur = conn.execute(
                        f"""UPDATE backlog_items SET status=?
                            WHERE status IN ('pending', 'running') AND type='subtask'
                              AND run_id IS NOT NULL
                              AND run_id IN (SELECT id FROM runs WHERE status IN
                                  ({",".join("?" * len(run_statuses))}))""",
                        (status, *run_statuses),
                    )
                    subtask_fixed += cur.rowcount

                total = fixed + subtask_fixed
                if total:
                    print(
                        f"[tracker] cleanup_stale_backlog_items: fixed {total} stuck row(s) "
                        f"(tickets={fixed}, subtasks={subtask_fixed})",
                        file=sys.stderr,
                    )
                return total
    except Exception as e:
        print(f"[tracker] cleanup_stale_backlog_items error: {e}", file=sys.stderr)
        return 0


def cleanup_stale_runs(max_age_hours: int = 4) -> int:
    """Mark runs stuck in 'running'/'awaiting_approval' for too long as 'failed'.
    Returns the number of runs cleaned up. Called at dashboard startup."""
    try:
        with _lock:
            with _connect() as conn:
                cutoff = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                # SQLite datetime arithmetic: subtract max_age_hours hours
                cur = conn.execute(
                    """UPDATE runs
                       SET status='failed', finished_at=strftime('%Y-%m-%dT%H:%M:%SZ','now')
                       WHERE status IN ('running', 'awaiting_approval')
                         AND started_at < datetime('now', ?)""",
                    (f"-{max_age_hours} hours",),
                )
                count = cur.rowcount
                if count:
                    print(f"[tracker] cleanup_stale_runs: marked {count} stale run(s) as failed", file=sys.stderr)
                return count
    except Exception as e:
        print(f"[tracker] cleanup_stale_runs error: {e}", file=sys.stderr)
        return 0


_init_db()
cleanup_stale_runs()
cleanup_stale_backlog_items()


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def create_run(task_text: str, project_path: str, log_path: str | None = None,
               ticket_id: int | None = None) -> int:
    """Insert a new run record and return its integer ID.

    ``ticket_id`` links the run to the ticket it attempts, so a ticket's history
    includes every run that tried it.
    """
    # One spelling of the path here too, so a run and its ticket agree about
    # which project they belong to.
    project_path = normalize_project_path(project_path) or str(project_path)
    with _lock:
        with _connect() as conn:
            cur = conn.execute(
                "INSERT INTO runs (task_text, project_path, started_at, log_path, ticket_id, "
                "commit_marker) VALUES (?, ?, ?, ?, ?, ?)",
                (task_text, project_path, _now(), log_path, ticket_id,
                 run_marker.new_marker()),
            )
            run_id = cur.lastrowid
    ensure_project(project_path)
    return run_id


def update_run_log_path(run_id: int, log_path: str) -> None:
    """Update the log path for an existing run."""
    with _lock:
        with _connect() as conn:
            conn.execute("UPDATE runs SET log_path=? WHERE id=?", (log_path, run_id))


def update_run_branch(run_id: int, branch: str) -> None:
    """Record the branch a run is building on, so its diff can be found later."""
    try:
        with _lock:
            with _connect() as conn:
                conn.execute(
                    "UPDATE runs SET git_branch=? WHERE id=?", (branch or "", run_id)
                )
    except Exception as e:
        print(f"[tracker] update_run_branch error: {e}", file=sys.stderr)


def update_run_pull_request(run_id: int, **fields: Any) -> None:
    """Record a run's pushed branch (``pr_branch``) and its pull request
    (``pr_url``, ``pr_number``)."""
    with _lock:
        with _connect() as con:
            set_clause = ", ".join(f"{k}=?" for k in fields)
            con.execute(f"UPDATE runs SET {set_clause} WHERE id=?",
                        [*fields.values(), run_id])


def get_branch_runs(branch: str) -> list[dict[str, Any]]:
    """The newest run on ``branch`` in each project that has one.

    Raises on a database error: the caller decides whether to delete a worktree,
    and "no runs" must not be what a failed read looks like.
    """
    rows = _connect().execute(
        """SELECT id, status, finished_at, ticket_id, git_branch FROM runs
           WHERE id IN (SELECT MAX(id) FROM runs WHERE git_branch=?
                        GROUP BY project_path)""",
        (branch,),
    ).fetchall()
    return [dict(r) for r in rows]


def update_run_base(run_id: int, base_branch: str, base_reason: str = "") -> None:
    """Record what a run forked from and why, so its diff can be read in context.

    A ticket's run may be stacked on its prerequisites' branches rather than on
    the checkout's HEAD; without this, nothing says which.
    """
    try:
        with _lock:
            with _connect() as conn:
                conn.execute(
                    "UPDATE runs SET base_branch=?, base_reason=? WHERE id=?",
                    (base_branch or "", base_reason or "", run_id),
                )
    except Exception as e:
        print(f"[tracker] update_run_base error: {e}", file=sys.stderr)


def update_run_subtask_count(run_id: int, total: int):
    """Called by architect after decomposition so the dashboard can show a progress bar."""
    try:
        with _lock:
            with _connect() as conn:
                conn.execute(
                    "UPDATE runs SET total_subtasks=? WHERE id=?",
                    (total, run_id),
                )
    except Exception as e:
        print(f"[tracker] update_run_subtask_count error: {e}", file=sys.stderr)


def update_run_progress(run_id: int, subtask_idx: int, description: str) -> None:
    """Record what a run is doing right now, for the dashboard's live view.

    Called from the agent nodes and from the CLI provider's stream callback, so
    it fires many times per run — it must stay cheap and must never raise.
    """
    if not run_id:
        return
    try:
        with _lock:
            with _connect() as conn:
                conn.execute(
                    "UPDATE runs SET current_subtask_idx=?, current_subtask_desc=? WHERE id=?",
                    (subtask_idx, (description or "")[:500], run_id),
                )
    except Exception as e:
        print(f"[tracker] update_run_progress error: {e}", file=sys.stderr)


def finish_run(run_id: int, status: str = "completed", final_summary: str = "") -> None:
    """Mark run complete, recalculate total cost, and store final summary."""
    try:
        with _lock:
            with _connect() as conn:
                row = conn.execute(
                    "SELECT COALESCE(SUM(cost_usd), 0.0) FROM subtask_events WHERE run_id=?",
                    (run_id,),
                ).fetchone()
                total_cost = row[0] if row else 0.0
                conn.execute(
                    "UPDATE runs SET finished_at=?, status=?, total_cost_usd=?, final_summary=? WHERE id=?",
                    (_now(), status, total_cost, final_summary or None, run_id),
                )
    except Exception as e:
        print(f"[tracker] finish_run error: {e}", file=sys.stderr)


def update_run_failed_tests(run_id: int, value: str) -> None:
    try:
        with _lock:
            with _connect() as conn:
                conn.execute("UPDATE runs SET failed_tests=? WHERE id=?", (value, run_id))
    except Exception as e:
        print(f"[tracker] update_run_failed_tests error: {e}", file=sys.stderr)


def update_run_status(run_id: int, status: str) -> None:
    try:
        with _lock:
            with _connect() as conn:
                conn.execute("UPDATE runs SET status=? WHERE id=?", (status, run_id))
    except Exception as e:
        print(f"[tracker] update_run_status error: {e}", file=sys.stderr)


def mark_run_resumed(run_id: int, new_run_id: int) -> None:
    """Take a paused run off "paused" once ``new_run_id`` continues its work.

    Only a run a usage limit paused changes. Its cost and finish time stay.
    """
    from .usage_limit import RESUMED_STATUS, RUN_STATUS

    try:
        with _lock:
            with _connect() as conn:
                conn.execute(
                    "UPDATE runs SET status=?, final_summary="
                    " COALESCE(final_summary || char(10) || char(10), '') || ?"
                    " WHERE id=? AND status=?",
                    (RESUMED_STATUS, f"Continued as run {new_run_id}.", run_id, RUN_STATUS),
                )
    except Exception as e:
        print(f"[tracker] mark_run_resumed error: {e}", file=sys.stderr)


def update_run_current_subtask(run_id: int, subtask_idx: int, description: str) -> None:
    """Update the current subtask index and description for a run."""
    try:
        with _lock:
            with _connect() as conn:
                conn.execute(
                    "UPDATE runs SET current_subtask_idx=?, current_subtask_desc=? WHERE id=?",
                    (subtask_idx, description[:200], run_id),
                )
    except Exception as e:
        print(f"[tracker] update_run_current_subtask error: {e}", file=sys.stderr)


def set_pause_requested(run_id: int, requested: bool) -> None:
    try:
        with _lock:
            with _connect() as conn:
                conn.execute("UPDATE runs SET pause_requested=? WHERE id=?",
                             (1 if requested else 0, run_id))
    except Exception as e:
        print(f"[tracker] set_pause_requested error: {e}", file=sys.stderr)


def is_pause_requested(run_id: int) -> bool:
    try:
        with _connect() as conn:
            row = conn.execute("SELECT pause_requested FROM runs WHERE id=?", (run_id,)).fetchone()
            return bool(row and row[0])
    except Exception:
        return False


_MAX_RESULT_TEXT = 8000  # chars stored per event — enough to show what changed


def log_event(run_id: int, subtask_idx: int, agent_name: str, llm_result,
              specialist_name: str = "") -> None:
    """
    Record a single LLM call. llm_result is a providers.base.LLMResult instance.
    Never raises — tracking failure must not crash the pipeline.
    """
    try:
        result_text = (llm_result.text or "")[:_MAX_RESULT_TEXT]
        with _lock:
            with _connect() as conn:
                conn.execute(
                    """INSERT INTO subtask_events
                       (run_id, subtask_idx, agent_name, provider, model,
                        input_tokens, output_tokens, cost_usd, timestamp, specialist_name,
                        result_text)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        run_id,
                        subtask_idx,
                        agent_name,
                        llm_result.provider,
                        llm_result.model,
                        llm_result.input_tokens,
                        llm_result.output_tokens,
                        llm_result.cost_usd,
                        _now(),
                        specialist_name,
                        result_text,
                    ),
                )
    except Exception as e:
        print(f"[tracker] log_event error: {e}", file=sys.stderr)


def log_subtask_event(
    run_id: int,
    subtask_idx: int,
    event_type: str,
    details: dict = None,
    preprocessor_details: dict = None,
) -> None:
    """
    Log a named event for a subtask (e.g. 'preprocessor_start', 'preprocessor_done').
    Stores optional structured details and preprocessor_details as JSON blobs.
    Never raises — tracking failure must not crash the pipeline.
    """
    try:
        details_json = json.dumps(details) if details else None
        preprocessor_details_json = json.dumps(preprocessor_details) if preprocessor_details else None
        with _lock:
            with _connect() as conn:
                conn.execute(
                    """INSERT INTO subtask_events
                       (run_id, subtask_idx, agent_name, provider, model,
                        input_tokens, output_tokens, cost_usd, timestamp,
                        result_text, preprocessor_details)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        run_id,
                        subtask_idx,
                        event_type,
                        "",
                        "",
                        0,
                        0,
                        0.0,
                        _now(),
                        details_json,
                        preprocessor_details_json,
                    ),
                )
    except Exception as e:
        print(f"[tracker] log_subtask_event error: {e}", file=sys.stderr)


def log_tool_call_event(run_id: int, subtask_idx: int, tool_name: str,
                        started_at: str, duration_ms: int, outcome: str,
                        target: str = "") -> None:
    """Record one finished tool call against a run, and what it acted on.

    Never raises: tracing is an observation of a run, and a run that fails
    because its trace could not be written is worse than an incomplete trace.
    """
    if not run_id:
        return
    try:
        with _lock:
            with _connect() as conn:
                conn.execute(
                    """INSERT INTO tool_call_events
                       (run_id, subtask_idx, tool_name, target, started_at,
                        duration_ms, outcome)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (run_id, subtask_idx, (tool_name or "tool")[:120],
                     (target or "")[:300], started_at or _now(),
                     max(0, int(duration_ms or 0)), outcome or "unknown"),
                )
    except Exception as e:
        print(f"[tracker] log_tool_call_event error: {e}", file=sys.stderr)


def get_run_tool_calls(run_id: int) -> list[dict]:
    """A run's tool calls in the order they completed."""
    try:
        with _connect() as conn:
            rows = conn.execute(
                """SELECT id, run_id, subtask_idx, tool_name,
                          COALESCE(target, '') AS target, started_at,
                          duration_ms, outcome
                   FROM tool_call_events WHERE run_id=? ORDER BY id ASC""",
                (run_id,),
            ).fetchall()
            return [dict(r) for r in rows]
    except Exception as e:
        print(f"[tracker] get_run_tool_calls error: {e}", file=sys.stderr)
        return []


def log_run_narration(run_id: int, subtask_idx: int, text: str) -> None:
    """Append one line the agent said to the run's narration.

    Never raises, for the same reason the tool trace never does: narrating a
    run is an observation of it, not a step in it.
    """
    if not run_id or not (text or "").strip():
        return
    try:
        with _lock:
            with _connect() as conn:
                conn.execute(
                    """INSERT INTO run_narration_events
                       (run_id, subtask_idx, text, created_at)
                       VALUES (?, ?, ?, ?)""",
                    (run_id, subtask_idx, text.strip()[:2000], _now()),
                )
    except Exception as e:
        print(f"[tracker] log_run_narration error: {e}", file=sys.stderr)


def get_run_narration(run_id: int) -> list[dict]:
    """Everything the agent said during a run, oldest first."""
    try:
        with _connect() as conn:
            rows = conn.execute(
                """SELECT id, run_id, subtask_idx, text, created_at
                   FROM run_narration_events WHERE run_id=? ORDER BY id ASC""",
                (run_id,),
            ).fetchall()
            return [dict(r) for r in rows]
    except Exception as e:
        print(f"[tracker] get_run_narration error: {e}", file=sys.stderr)
        return []


def record_preprocessor_event(
    run_id: int, subtask_idx: int, gate: str, before_chars: int, after_chars: int
) -> None:
    """Insert a zero-cost preprocessor gate event into run_events for dashboard display."""
    try:
        result_text = f"{before_chars:,} → {after_chars:,} chars"
        with _lock:
            with _connect() as conn:
                conn.execute(
                    """INSERT INTO subtask_events
                       (run_id, subtask_idx, agent_name, provider, model,
                        input_tokens, output_tokens, cost_usd, timestamp,
                        specialist_name, result_text)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        run_id, subtask_idx, "preprocessor", "", "",
                        0, 0, 0.0, _now(), gate, result_text,
                    ),
                )
    except Exception as e:
        print(f"[tracker] record_preprocessor_event error: {e}", file=sys.stderr)


# ── Dashboard query helpers ──────────────────────────────────────────────────

def get_active_runs_for_project(project_path: str) -> list[dict]:
    """Return active (running/awaiting_approval/paused) runs for a given project path."""
    try:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT id, task_text, status FROM runs WHERE project_path=? AND status IN ('running', 'awaiting_approval', 'paused')",
                (project_path,),
            ).fetchall()
            return [dict(r) for r in rows]
    except Exception as e:
        print(f"[tracker] get_active_runs_for_project error: {e}", file=sys.stderr)
        return []


def find_duplicate_run(task_text: str, project_path: str) -> dict | None:
    """Return a running/pending run with the same task_text+project, if any."""
    try:
        with _connect() as conn:
            row = conn.execute(
                "SELECT id, status FROM runs WHERE task_text=? AND project_path=? AND status IN ('running', 'awaiting_approval', 'paused') ORDER BY id DESC LIMIT 1",
                (task_text, project_path),
            ).fetchone()
            return dict(row) if row else None
    except Exception as e:
        print(f"[tracker] find_duplicate_run error: {e}", file=sys.stderr)
        return None


def get_run_cost(run_id: int) -> float:
    """Return the total cost so far for a specific run."""
    try:
        with _connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) FROM subtask_events WHERE run_id=?",
                (run_id,),
            ).fetchone()
            return float(row[0]) if row else 0.0
    except Exception:
        return 0.0


def get_active_runs() -> list[dict]:
    try:
        with _connect() as conn:
            rows = conn.execute("""
                SELECT r.id, r.task_text, r.project_path, r.started_at,
                       r.status, r.ticket_id,
                       r.total_subtasks,
                       r.current_subtask_idx,
                       r.current_subtask_desc,
                       (SELECT COUNT(DISTINCT subtask_idx) FROM subtask_events
                        WHERE run_id=r.id AND subtask_idx >= 0) AS done_subtasks,
                       (SELECT agent_name FROM subtask_events
                        WHERE run_id=r.id ORDER BY id DESC LIMIT 1) AS current_agent,
                       (SELECT COALESCE(SUM(cost_usd), 0) FROM subtask_events
                        WHERE run_id=r.id) AS running_cost
                FROM runs r WHERE r.status IN ('running', 'awaiting_approval', 'paused', 'awaiting_clarification')
                ORDER BY r.id DESC
            """).fetchall()
            return [dict(r) for r in rows]
    except Exception as e:
        print(f"[tracker] get_active_runs error: {e}", file=sys.stderr)
        return []


def get_runs_by_status(status: str) -> list[dict]:
    try:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT id, task_text, project_path, status FROM runs WHERE status = ? ORDER BY id DESC",
                (status,)
            ).fetchall()
            return [dict(r) for r in rows]
    except Exception as e:
        print(f"[tracker] get_runs_by_status error: {e}", file=sys.stderr)
        return []


def set_hitl_decision(run_id: int, decision: dict) -> None:
    """Write HITL decision to DB so pipeline processes in other PIDs can read it."""
    try:
        with _lock:
            with _connect() as conn:
                conn.execute(
                    "UPDATE runs SET hitl_decision = ? WHERE id = ?",
                    (json.dumps(decision), run_id)
                )
                conn.commit()
    except Exception as e:
        print(f"[tracker] set_hitl_decision error: {e}", file=sys.stderr)


def get_hitl_decision(run_id: int) -> dict | None:
    """Read HITL decision from DB. Returns None if not yet set."""
    try:
        with _connect() as conn:
            row = conn.execute(
                "SELECT hitl_decision FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
            if row and row[0]:
                return json.loads(row[0])
    except Exception as e:
        print(f"[tracker] get_hitl_decision error: {e}", file=sys.stderr)
    return None


def clear_hitl_decision(run_id: int) -> None:
    """Clear HITL decision after it has been consumed."""
    try:
        with _lock:
            with _connect() as conn:
                conn.execute("UPDATE runs SET hitl_decision = NULL WHERE id = ?", (run_id,))
                conn.commit()
    except Exception as e:
        print(f"[tracker] clear_hitl_decision error: {e}", file=sys.stderr)


def get_recent_runs(limit: int = 10) -> list[dict]:
    try:
        with _connect() as conn:
            rows = conn.execute("""
                SELECT id, task_text, project_path, started_at, finished_at,
                       status, total_subtasks, total_cost_usd, ticket_id
                FROM runs WHERE status != 'running'
                ORDER BY id DESC LIMIT ?
            """, (limit,)).fetchall()
            return [dict(r) for r in rows]
    except Exception as e:
        print(f"[tracker] get_recent_runs error: {e}", file=sys.stderr)
        return []


def get_run_events(run_id: int) -> list[dict]:
    try:
        with _connect() as conn:
            rows = conn.execute("""
                SELECT id, subtask_idx, agent_name, specialist_name, provider, model,
                       input_tokens, output_tokens, cost_usd, timestamp, result_text
                FROM subtask_events WHERE run_id=?
                ORDER BY id ASC
            """, (run_id,)).fetchall()
            return [dict(r) for r in rows]
    except Exception as e:
        print(f"[tracker] get_run_events error: {e}", file=sys.stderr)
        return []


def get_run_detail(run_id: int) -> dict | None:
    try:
        with _connect() as conn:
            row = conn.execute(
                "SELECT * FROM runs WHERE id=?", (run_id,)
            ).fetchone()
            return dict(row) if row else None
    except Exception as e:
        print(f"[tracker] get_run_detail error: {e}", file=sys.stderr)
        return None


def get_project_runs(project_path: str, limit: int = 50) -> list[dict]:
    """All runs for a given project path, newest first, with per-run cost."""
    try:
        with _connect() as conn:
            rows = conn.execute("""
                SELECT r.id, r.task_text, r.status, r.started_at, r.finished_at,
                       r.total_subtasks,
                       COALESCE(r.total_cost_usd,
                           (SELECT COALESCE(SUM(cost_usd),0) FROM subtask_events WHERE run_id=r.id)
                       ) AS cost_usd,
                       (SELECT COUNT(DISTINCT subtask_idx) FROM subtask_events
                        WHERE run_id=r.id AND subtask_idx >= 0) AS done_subtasks
                FROM runs r
                WHERE r.project_path = ?
                ORDER BY r.id DESC LIMIT ?
            """, (project_path, limit)).fetchall()
            return [dict(r) for r in rows]
    except Exception as e:
        print(f"[tracker] get_project_runs error: {e}", file=sys.stderr)
        return []


def get_project_stats(project_path: str) -> dict:
    """Aggregate stats for a project: run counts by status + total cost."""
    try:
        with _connect() as conn:
            row = conn.execute("""
                SELECT
                    COUNT(*) AS total_runs,
                    SUM(CASE WHEN status='completed'  THEN 1 ELSE 0 END) AS completed,
                    SUM(CASE WHEN status='unverified' THEN 1 ELSE 0 END) AS unverified,
                    SUM(CASE WHEN status='failed'     THEN 1 ELSE 0 END) AS failed,
                    SUM(CASE WHEN status='running'    THEN 1 ELSE 0 END) AS running,
                    COALESCE(SUM(total_cost_usd), 0) AS total_cost_usd
                FROM runs WHERE project_path = ?
            """, (project_path,)).fetchone()
            return dict(row) if row else {}
    except Exception as e:
        print(f"[tracker] get_project_stats error: {e}", file=sys.stderr)
        return {}


# ── Health: how eng-crew itself is doing ─────────────────────────────────────
#
# Every number below is read back off records the pipeline already keeps, so a
# metric cannot drift from what happened. None of them calls a model.

#: Run statuses that are an outcome. A running or paused run has not yet said
#: anything about success, so it is not in the denominator.
_FINISHED_RUN_STATUSES = ("completed", "unverified", "failed")

_REVIEW_NOTE_PREFIX = "review:"
#: The reviewer writes "approve" as a note and "approved" as the reason for the
#: in_review -> in_qa move (see eng_crew.retro, which reads the same history).
_VERDICT_WORDS = {"approve": "approve", "approved": "approve",
                  "changes_requested": "changes_requested"}


def _parse_ts(value: str | None) -> datetime | None:
    """Parse a stored timestamp, or None if it is missing or unreadable."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _elapsed_secs(started: str | None, finished: str | None) -> float:
    start, end = _parse_ts(started), _parse_ts(finished)
    if start is None or end is None:
        return 0.0
    return max(0.0, (end - start).total_seconds())


def get_run_success_rate() -> dict:
    """How often a run lands: completed against failed and unverified.

    "unverified" counts against the rate on purpose — it is the work without
    the evidence that it works, which is not a success.
    """
    try:
        with _connect() as conn:
            row = conn.execute("""
                SELECT
                    SUM(CASE WHEN status='completed'  THEN 1 ELSE 0 END) AS completed,
                    SUM(CASE WHEN status='unverified' THEN 1 ELSE 0 END) AS unverified,
                    SUM(CASE WHEN status='failed'     THEN 1 ELSE 0 END) AS failed
                FROM runs WHERE status IN (?, ?, ?)
            """, _FINISHED_RUN_STATUSES).fetchone()
        counts = {k: int(row[k] or 0) for k in ("completed", "unverified", "failed")}
        finished = sum(counts.values())
        return {**counts, "finished": finished,
                "rate": (counts["completed"] / finished) if finished else 0.0}
    except Exception as e:
        print(f"[tracker] get_run_success_rate error: {e}", file=sys.stderr)
        return {"completed": 0, "unverified": 0, "failed": 0, "finished": 0, "rate": 0.0}


def get_review_approval_rate() -> dict:
    """How often the independent reviewer approves what a run built.

    Only the verdict note counts. An approval is recorded twice — once as a
    note, once as the reason for the in_review -> in_qa move — and the move has
    a status change on it, so matching ``from_status = to_status`` keeps one.
    A "review unavailable" event is an outage, not a verdict, and is ignored.
    """
    counts = {"approve": 0, "changes_requested": 0}
    try:
        with _connect() as conn:
            rows = conn.execute(
                """SELECT note FROM ticket_events
                   WHERE actor='reviewer' AND from_status = to_status
                     AND note LIKE 'review:%' ORDER BY id ASC"""
            ).fetchall()
        for (note,) in rows:
            body = str(note or "")[len(_REVIEW_NOTE_PREFIX):].strip()
            word = body.partition("—")[0].strip().lower()
            verdict = _VERDICT_WORDS.get(word)
            if verdict:
                counts[verdict] += 1
    except Exception as e:
        print(f"[tracker] get_review_approval_rate error: {e}", file=sys.stderr)
    total = counts["approve"] + counts["changes_requested"]
    return {**counts, "reviewed": total,
            "rate": (counts["approve"] / total) if total else 0.0}


def _built_ticket_ids() -> list[int]:
    """Tickets that at least one run attempted, oldest first."""
    with _connect() as conn:
        rows = conn.execute(
            """SELECT ticket_id, MIN(id) AS first_run FROM runs
               WHERE ticket_id IS NOT NULL
               GROUP BY ticket_id ORDER BY first_run ASC"""
        ).fetchall()
    return [int(r["ticket_id"]) for r in rows]


def get_avg_builds_per_ticket() -> dict:
    """How many runs a ticket takes, averaged over the tickets that were built.

    Counted through get_ticket_runs so the answer is the same history the
    retro writes from. A run with no ticket is not a build of one.
    """
    try:
        ticket_ids = _built_ticket_ids()
        builds = sum(len(get_ticket_runs(tid)) for tid in ticket_ids)
        return {"tickets": len(ticket_ids), "builds": builds,
                "average": (builds / len(ticket_ids)) if ticket_ids else 0.0}
    except Exception as e:
        print(f"[tracker] get_avg_builds_per_ticket error: {e}", file=sys.stderr)
        return {"tickets": 0, "builds": 0, "average": 0.0}


def get_ticket_cost_duration_series(limit: int = 200) -> list[dict]:
    """Cost and wall-clock time per ticket, oldest ticket first.

    One point per built ticket, totalled over every run charged to it — repair
    passes and reviews included, which is what the ticket actually cost.
    """
    try:
        series = []
        for ticket_id in _built_ticket_ids()[-limit:]:
            runs = get_ticket_runs(ticket_id)
            if not runs:
                continue
            ticket = get_backlog_item(ticket_id) or {}
            cost = sum(float(r.get("total_cost_usd") or 0.0) for r in runs)
            if not cost:
                cost = sum(get_run_cost(int(r["id"])) for r in runs)
            series.append({
                "ticket_id": ticket_id,
                "title": ticket.get("title") or f"ticket {ticket_id}",
                "status": ticket.get("status") or "",
                "started_at": runs[0].get("started_at") or "",
                "finished_at": runs[-1].get("finished_at") or "",
                "cost_usd": cost,
                "duration_secs": sum(
                    _elapsed_secs(r.get("started_at"), r.get("finished_at"))
                    for r in runs
                ),
                "builds": len(runs),
            })
        series.sort(key=lambda p: p["started_at"])
        return series
    except Exception as e:
        print(f"[tracker] get_ticket_cost_duration_series error: {e}", file=sys.stderr)
        return []


def get_tool_call_stats(limit: int = 12) -> dict:
    """What the traced tool calls add up to across every run."""
    try:
        with _connect() as conn:
            rows = conn.execute(f"""
                SELECT tool_name,
                       COUNT(*) AS calls,
                       SUM(CASE WHEN outcome='error' THEN 1 ELSE 0 END) AS errors,
                       AVG(duration_ms) AS avg_duration_ms
                FROM tool_call_events
                GROUP BY tool_name ORDER BY calls DESC, tool_name ASC LIMIT {int(limit)}
            """).fetchall()
            by_tool = [
                {"tool_name": r["tool_name"], "calls": int(r["calls"]),
                 "errors": int(r["errors"] or 0),
                 "avg_duration_ms": float(r["avg_duration_ms"] or 0.0)}
                for r in rows
            ]
            total = conn.execute(
                "SELECT COUNT(*) AS n, SUM(CASE WHEN outcome='error' THEN 1 ELSE 0 END)"
                " AS errors FROM tool_call_events"
            ).fetchone()
        return {"total": int(total["n"] or 0), "errors": int(total["errors"] or 0),
                "by_tool": by_tool}
    except Exception as e:
        print(f"[tracker] get_tool_call_stats error: {e}", file=sys.stderr)
        return {"total": 0, "errors": 0, "by_tool": []}


def get_health_metrics() -> dict:
    """Everything the health view shows, in one read."""
    return {
        "run_success": get_run_success_rate(),
        "review_approval": get_review_approval_rate(),
        "builds_per_ticket": get_avg_builds_per_ticket(),
        "ticket_series": get_ticket_cost_duration_series(),
        "tool_calls": get_tool_call_stats(),
    }


def get_claude_usage_stats() -> dict:
    """
    Queries subtask_events for Claude CLI usage statistics within two windows:
    - Last 24 hours (session)
    - Current week (Monday 00:00:00 UTC to now)

    Returns:
        dict: {session_cost: float, session_count: int, week_cost: float, week_count: int}
    """
    with _lock:
        with _connect() as conn:
            # Calculate 24 hours ago
            session_start_time_str = conn.execute(
                "SELECT strftime('%Y-%m-%dT%H:%M:%SZ','now','-24 hours')"
            ).fetchone()[0]

            # Calculate start of current week (Monday 00:00:00 UTC)
            # strftime('%w', 'now') gives 0 for Sunday, 1 for Monday, ..., 6 for Saturday.
            # We want to subtract (weekday_num - 1 + 7) % 7 days to get to Monday.
            # E.g., if today is Monday (1), subtract 0 days.
            # If today is Sunday (0), subtract 6 days.
            week_start_time_str = conn.execute(
                "SELECT strftime('%Y-%m-%dT%H:%M:%SZ', 'now', 'start of day', '-' || ((CAST(strftime('%w', 'now') AS INTEGER) - 1 + 7) % 7) || ' days')"
            ).fetchone()[0]

            # The earliest timestamp to filter by for the main WHERE clause
            # is the week_start_time_str, as it's always <= session_start_time_str
            earliest_filter_time = week_start_time_str

            query = """
                SELECT
                    SUM(CASE WHEN timestamp >= ? THEN cost_usd ELSE 0 END) AS session_cost,
                    COUNT(CASE WHEN timestamp >= ? THEN 1 ELSE NULL END) AS session_count,
                    SUM(CASE WHEN timestamp >= ? THEN cost_usd ELSE 0 END) AS week_cost,
                    COUNT(CASE WHEN timestamp >= ? THEN 1 ELSE NULL END) AS week_count
                FROM
                    subtask_events
                WHERE
                    provider = 'claude_cli'
                    AND timestamp >= ?;
            """

            params = (
                session_start_time_str,
                session_start_time_str,
                week_start_time_str,
                week_start_time_str,
                earliest_filter_time,
            )

            row = conn.execute(query, params).fetchone()

            if row:
                return {
                    "session_cost": row["session_cost"] or 0.0,
                    "session_count": row["session_count"] or 0,
                    "week_cost": row["week_cost"] or 0.0,
                    "week_count": row["week_count"] or 0,
                }
            else:
                return {
                    "session_cost": 0.0,
                    "session_count": 0,
                    "week_cost": 0.0,
                    "week_count": 0,
                }


def get_cost_by_model() -> list[dict]:
    try:
        with _connect() as conn:
            rows = conn.execute("""
                SELECT provider, model,
                       SUM(input_tokens)  AS total_input_tokens,
                       SUM(output_tokens) AS total_output_tokens,
                       SUM(cost_usd)      AS total_cost_usd,
                       COUNT(*)           AS call_count
                FROM subtask_events
                GROUP BY provider, model
                ORDER BY total_cost_usd DESC
            """).fetchall()
            return [dict(r) for r in rows]
    except Exception as e:
        print(f"[tracker] get_cost_by_model error: {e}", file=sys.stderr)
        return []


def get_run_usage(run_id: int) -> dict:
    """Return token + cost totals for a single run, broken down by provider."""
    try:
        with _connect() as conn:
            row = conn.execute("""
                SELECT
                    COALESCE(SUM(input_tokens + output_tokens), 0) AS total_tokens,
                    COALESCE(SUM(input_tokens),  0) AS input_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(cost_usd),      0) AS cost_usd,
                    COUNT(*)                        AS call_count
                FROM subtask_events WHERE run_id=?
            """, (run_id,)).fetchone()
            totals = dict(row) if row else {}

            rows = conn.execute("""
                SELECT provider,
                       COALESCE(SUM(input_tokens + output_tokens), 0) AS tokens,
                       COALESCE(SUM(cost_usd), 0) AS cost_usd
                FROM subtask_events WHERE run_id=?
                GROUP BY provider ORDER BY tokens DESC
            """, (run_id,)).fetchall()
            totals["by_provider"] = [dict(r) for r in rows]
            return totals
    except Exception as e:
        print(f"[tracker] get_run_usage error: {e}", file=sys.stderr)
        return {}


def get_weekly_usage(days: int = 7) -> dict:
    """Return token + cost totals for the last N days, broken down by provider."""
    try:
        with _connect() as conn:
            cutoff = f"-{days} days"
            row = conn.execute("""
                SELECT
                    COALESCE(SUM(input_tokens + output_tokens), 0) AS total_tokens,
                    COALESCE(SUM(input_tokens),  0) AS input_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(cost_usd),      0) AS cost_usd,
                    COUNT(DISTINCT run_id)           AS run_count,
                    COUNT(*)                        AS call_count
                FROM subtask_events
                WHERE timestamp >= datetime('now', ?)
            """, (cutoff,)).fetchone()
            totals = dict(row) if row else {}

            rows = conn.execute("""
                SELECT provider,
                       COALESCE(SUM(input_tokens + output_tokens), 0) AS tokens,
                       COALESCE(SUM(input_tokens),  0) AS input_tokens,
                       COALESCE(SUM(output_tokens), 0) AS output_tokens,
                       COALESCE(SUM(cost_usd), 0) AS cost_usd
                FROM subtask_events
                WHERE timestamp >= datetime('now', ?)
                GROUP BY provider ORDER BY tokens DESC
            """, (cutoff,)).fetchall()
            totals["by_provider"] = [dict(r) for r in rows]
            totals["days"] = days
            return totals
    except Exception as e:
        print(f"[tracker] get_weekly_usage error: {e}", file=sys.stderr)
        return {}


# ── Backlog CRUD ──────────────────────────────────────────────────────────────

def add_backlog_item(title: str, description: str, project_path: str,
                     claude_md_path: str, priority: int = 50,
                     project_id: int = None, item_type: str = 'feature',
                     acceptance_criteria: str = "", created_by: str = "user",
                     plan_id: int = None, budget_usd: float | None = None,
                     depends_on=None, area: str = "",
                     name: str = "", summary: str = "",
                     github: dict[str, Any] | None = None) -> int:
    """Create a ticket. It starts in `backlog`; use tickets.move to advance it.

    ``budget_usd`` overrides the configured default spend authority for this one
    ticket; None leaves it on the default. ``depends_on`` is the ticket ids this
    one waits on — a brand new ticket cannot close a cycle, so the ids are only
    normalised here; :func:`eng_crew.tickets.set_dependencies` is the checked
    way to change them later. ``github`` is the issue the ticket was imported
    from, stored in the same transaction so it is never filed twice.
    """
    from .tickets import (
        BACKLOG,
        encode_dependencies,
        fallback_name,
        fallback_summary,
        normalize_area,
        normalize_name,
        normalize_summary,
    )

    # Before anything is written: a name or summary over its limit is refused.
    name, summary = normalize_name(name), normalize_summary(summary)
    # No ticket is saved without them, whichever path created it.
    name = name or fallback_name(title, description)
    summary = summary or fallback_summary(title, description)

    with _lock:
        with _connect() as con:
            # One spelling of the path, and the registered project it names, so
            # a filter finds this ticket however the caller asked.
            project_path = normalize_project_path(project_path)
            if project_id is None:
                project_id = _project_id_for_path(con, project_path)
            if github:
                # Locked before the look, so no other process files it between.
                con.execute("BEGIN IMMEDIATE")
                filed = con.execute(
                    "SELECT b.id FROM github_issues g JOIN backlog_items b"
                    " ON b.id = g.ticket_id WHERE g.project_key=? AND g.host=?"
                    " AND g.repo=? AND g.number=?",
                    (github["project_key"], github["host"], github["repo"],
                     github["number"]),
                ).fetchone()
                if filed:
                    return int(filed["id"])
            cur = con.execute(
                "INSERT INTO backlog_items (title, description, project_path, claude_md_path,"
                " priority, project_id, type, status, acceptance_criteria, plan_id, budget_usd,"
                " depends_on, area, name, summary)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (title, description, project_path, claude_md_path, priority, project_id,
                 item_type, BACKLOG, acceptance_criteria, plan_id, budget_usd,
                 encode_dependencies(depends_on), normalize_area(area), name, summary),
            )
            ticket_id = cur.lastrowid
            con.execute(
                """INSERT INTO ticket_events (ticket_id, from_status, to_status, actor, note)
                   VALUES (?, '', ?, ?, 'ticket created')""",
                (ticket_id, BACKLOG, created_by),
            )
            if github:
                # OR REPLACE: an issue whose ticket was deleted is filed again.
                con.execute(
                    "INSERT OR REPLACE INTO github_issues (project_key, host, repo,"
                    " number, ticket_id, seen_hash, imported, blockers)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (github["project_key"], github["host"], github["repo"],
                     github["number"], ticket_id, github["seen_hash"],
                     json.dumps(github["imported"]), json.dumps(github["blockers"])),
                )
            return ticket_id


# ── GitHub issue links ───────────────────────────────────────────────────────

def _github_link(row: sqlite3.Row) -> dict[str, Any]:
    link = dict(row)
    link["imported"] = json.loads(link["imported"] or "{}")
    link["blockers"] = json.loads(link["blockers"] or "[]")
    return link


def get_github_link(ticket_id: int) -> dict[str, Any] | None:
    """The GitHub issue a ticket was imported from, or None."""
    row = _connect().execute(
        "SELECT * FROM github_issues WHERE ticket_id=?", (ticket_id,)
    ).fetchone()
    return _github_link(row) if row else None


def list_github_links(project_key: str) -> list[dict[str, Any]]:
    rows = _connect().execute(
        "SELECT * FROM github_issues WHERE project_key=? ORDER BY number", (project_key,)
    ).fetchall()
    return [_github_link(r) for r in rows]


def update_github_link(link_id: int, **fields: Any) -> None:
    for column in ("imported", "blockers"):
        if column in fields:
            fields[column] = json.dumps(fields[column])
    with _lock:
        with _connect() as con:
            set_clause = ", ".join(f"{k}=?" for k in fields)
            con.execute(f"UPDATE github_issues SET {set_clause} WHERE id=?",
                        [*fields.values(), link_id])


# ── GitHub issue drafts and changes ──────────────────────────────────────────

_ISSUE_RECORDS = ("issue_drafts", "issue_changes")


def add_issue_record(table: str, project_key: str, data: dict[str, Any]) -> int:
    assert table in _ISSUE_RECORDS
    with _lock:
        with _connect() as con:
            cur = con.execute(f"INSERT INTO {table} (project_key, data) VALUES (?, ?)",
                              (project_key, json.dumps(data)))
            return int(cur.lastrowid or 0)


def get_issue_record(table: str, record_id: int) -> dict[str, Any] | None:
    assert table in _ISSUE_RECORDS
    row = _connect().execute(f"SELECT * FROM {table} WHERE id=?", (record_id,)).fetchone()
    if not row:
        return None
    return {**json.loads(row["data"]), "id": int(row["id"]),
            "created_at": row["created_at"]}


def save_issue_record(table: str, record: dict[str, Any]) -> None:
    assert table in _ISSUE_RECORDS
    data = {k: v for k, v in record.items() if k not in ("id", "created_at")}
    with _lock:
        with _connect() as con:
            con.execute(f"UPDATE {table} SET data=? WHERE id=?",
                        (json.dumps(data), record["id"]))


def all_ticket_texts() -> list[dict[str, Any]]:
    """The text of every ticket of every project, with the issue text it was
    imported from, if any. For checking that an issue repeats none of it."""
    rows = _connect().execute(
        "SELECT b.project_path, b.title, b.description, b.acceptance_criteria,"
        " b.name, b.summary, g.imported FROM backlog_items b"
        " LEFT JOIN github_issues g ON g.ticket_id = b.id"
    ).fetchall()
    return [dict(r) for r in rows]


# ── Checks of shared pull requests ───────────────────────────────────────────

def add_pr_check(*, project_key: str, host: str, repo: str, number: int,
                 checked_by: str, report: dict[str, Any], cost_usd: float) -> int:
    with _lock:
        with _connect() as con:
            cur = con.execute(
                "INSERT INTO pr_checks (project_key, host, repo, number, checked_by,"
                " report, cost_usd) VALUES (?,?,?,?,?,?,?)",
                (project_key, host, repo, number, checked_by, json.dumps(report),
                 cost_usd),
            )
            return int(cur.lastrowid or 0)


def latest_pr_check(project_key: str, host: str, repo: str,
                    number: int) -> dict[str, Any] | None:
    """The newest check of a pull request, with ``report`` as a dict."""
    row = _connect().execute(
        "SELECT * FROM pr_checks WHERE project_key=? AND host=? AND repo=? AND number=?"
        " ORDER BY id DESC LIMIT 1", (project_key, host, repo, number),
    ).fetchone()
    if not row:
        return None
    check = dict(row)
    check["report"] = json.loads(check["report"] or "{}")
    return check


def set_pr_check_action(check_id: int, action: str, actor: str,
                        override_reason: str = "") -> None:
    with _lock:
        with _connect() as con:
            con.execute(
                "UPDATE pr_checks SET action=?, action_by=?, override_reason=?,"
                " action_at=? WHERE id=?",
                (action, actor, override_reason, _now(), check_id),
            )


# ── Ticket lifecycle storage ─────────────────────────────────────────────────
#
# The rules (what may move where, the acceptance-criteria gate, the WIP limit)
# live in eng_crew/tickets.py. These are the reads and writes it needs.

def set_ticket_status(ticket_id: int, from_status: str, to_status: str,
                      actor: str, note: str = "", *, manual: bool = False) -> bool:
    """Compare-and-set a ticket's status and record the event. False if the
    ticket moved underneath the caller."""
    with _lock:
        with _connect() as con:
            cur = con.execute(
                "UPDATE backlog_items SET status=? WHERE id=? AND status=?",
                (to_status, ticket_id, from_status),
            )
            if cur.rowcount == 0:
                return False
            con.execute(
                """INSERT INTO ticket_events
                   (ticket_id, from_status, to_status, actor, note, manual)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (ticket_id, from_status, to_status, actor or "system", note or "",
                 int(manual)),
            )
            return True


def get_live_ticket_run(ticket_id: int) -> dict[str, Any] | None:
    """The run of this ticket that is going now, if there is one."""
    con = _connect()
    row = con.execute(
        "SELECT * FROM runs WHERE ticket_id=? AND status IN"
        " ('running', 'awaiting_approval', 'paused', 'awaiting_clarification')"
        " ORDER BY id DESC LIMIT 1",
        (ticket_id,),
    ).fetchone()
    return dict(row) if row else None


def ticket_build_starting(ticket_id: int) -> bool:
    """True when a build claimed this ticket and has not created its run yet.

    A claim older than the orphan grace with no run is abandoned, not starting.
    """
    claimed = """COALESCE((SELECT MAX(e.created_at) FROM ticket_events e
                  WHERE e.ticket_id = b.id AND e.to_status = 'in_progress'
                    AND e.from_status != 'in_progress'), '')"""
    con = _connect()
    row = con.execute(
        f"""SELECT 1 FROM backlog_items b
            WHERE b.id=? AND b.status='in_progress'
              AND NOT EXISTS (SELECT 1 FROM runs r
                              WHERE r.ticket_id = b.id AND r.started_at >= {claimed})
              AND {claimed} >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)""",
        (ticket_id, f"-{ORPHAN_CLAIM_GRACE_MINUTES} minutes"),
    ).fetchone()
    return row is not None


def set_ticket_dependencies(ticket_id: int, depends_on) -> bool:
    """Store the ticket ids a ticket waits on. The rules live in tickets.py."""
    from .tickets import encode_dependencies

    with _lock:
        with _connect() as con:
            cur = con.execute(
                "UPDATE backlog_items SET depends_on=? WHERE id=?",
                (encode_dependencies(depends_on), ticket_id),
            )
            return cur.rowcount > 0


def set_ticket_area(ticket_id: int, area: str) -> bool:
    """Store which part of the product a ticket belongs to.

    The label is normalised and the event recorded by
    :func:`eng_crew.tickets.set_area`; this is only the write.
    """
    from .tickets import normalize_area

    with _lock:
        with _connect() as con:
            cur = con.execute(
                "UPDATE backlog_items SET area=? WHERE id=?",
                (normalize_area(area), ticket_id),
            )
            return cur.rowcount > 0


def list_unnamed_tickets(project_path: str = "") -> list[dict[str, Any]]:
    """Tickets with no name, oldest first — one project's, or every project's."""
    con = _connect()
    query = ("SELECT * FROM backlog_items WHERE TRIM(COALESCE(name,''))=''"
             " AND COALESCE(type,'') != 'subtask'")
    params: list[Any] = []
    if project_path:
        clause, params = _project_clause(con, project_path)
        query += f" AND {clause}"
    return [dict(r) for r in con.execute(query + " ORDER BY id ASC", params).fetchall()]


def set_ticket_names(ticket_id: int, name: str, summary: str) -> bool:
    """Name a ticket that has no name. False if it has one by now."""
    from .tickets import normalize_name, normalize_summary

    with _lock:
        with _connect() as con:
            cur = con.execute(
                "UPDATE backlog_items SET name=?, summary=?"
                " WHERE id=? AND TRIM(COALESCE(name,''))=''",
                (normalize_name(name), normalize_summary(summary), ticket_id),
            )
            return cur.rowcount > 0


def get_ticket_dependency_map(ticket_ids: Iterable[int] | None = None) -> dict:
    """{ticket id: [ids it depends on]} — the whole dependency graph, or a slice.

    Cycle detection needs the edges of tickets it is not looking at, so this
    reads them in one query rather than a walk of get_backlog_item calls.
    """
    from .tickets import parse_dependencies

    query = "SELECT id, depends_on FROM backlog_items"
    params: list = []
    if ticket_ids is not None:
        ids = [int(i) for i in ticket_ids]
        if not ids:
            return {}
        query += f" WHERE id IN ({','.join('?' * len(ids))})"
        params = ids
    con = _connect()
    return {
        int(row[0]): parse_dependencies(row[1])
        for row in con.execute(query, params).fetchall()
    }


def get_ticket_summaries(ticket_ids: Iterable[int]) -> dict:
    """{ticket id: {id, title, name, status}} for the ids that exist."""
    ids = [int(i) for i in ticket_ids]
    if not ids:
        return {}
    con = _connect()
    rows = con.execute(
        "SELECT id, title, status, name FROM backlog_items "
        f"WHERE id IN ({','.join('?' * len(ids))})",
        ids,
    ).fetchall()
    return {
        int(r[0]): {"id": int(r[0]), "title": r[1] or "", "status": r[2] or "",
                    "name": r[3] or ""}
        for r in rows
    }


def add_ticket_event(ticket_id: int, from_status: str, to_status: str,
                     actor: str, note: str = "") -> bool:
    """Append to a ticket's history without touching its status.

    set_ticket_status writes the event for a move; this is for what has to be
    recorded when nothing moved — a review verdict that requested changes, say.
    """
    try:
        with _lock:
            with _connect() as con:
                con.execute(
                    """INSERT INTO ticket_events (ticket_id, from_status, to_status, actor, note)
                       VALUES (?, ?, ?, ?, ?)""",
                    (ticket_id, from_status, to_status, actor or "system", note or ""),
                )
        return True
    except Exception as e:
        print(f"[tracker] add_ticket_event error: {e}", file=sys.stderr)
        return False


def recalculate_run_cost(run_id: int) -> float:
    """Re-total a run's cost from its events. Returns the new total.

    finish_run totals the cost when the run ends, so anything charged to the run
    afterwards — the ticket review is one call past that point — would otherwise
    be recorded on the event but missing from the run.
    """
    try:
        with _lock:
            with _connect() as conn:
                row = conn.execute(
                    "SELECT COALESCE(SUM(cost_usd), 0.0) FROM subtask_events WHERE run_id=?",
                    (run_id,),
                ).fetchone()
                total = float(row[0]) if row else 0.0
                conn.execute(
                    "UPDATE runs SET total_cost_usd=? WHERE id=?", (total, run_id)
                )
                return total
    except Exception as e:
        print(f"[tracker] recalculate_run_cost error: {e}", file=sys.stderr)
        return 0.0


def ticket_spend(ticket_id: int) -> float:
    """Everything charged to a ticket, across every run that attempted it.

    A run's stored total is written by finish_run, but paid steps land after
    that — the ticket review is one, and a repair pass logs against a run the
    gate has not closed yet — so per run this takes whichever of the two
    figures is larger rather than trusting either alone.
    """
    try:
        con = _connect()
        rows = con.execute(
            """SELECT COALESCE(r.total_cost_usd, 0.0) AS stored,
                      COALESCE((SELECT SUM(cost_usd) FROM subtask_events
                                WHERE run_id = r.id), 0.0) AS charged
               FROM runs r WHERE r.ticket_id = ?""",
            (ticket_id,),
        ).fetchall()
        return float(sum(max(float(r["stored"]), float(r["charged"])) for r in rows))
    except Exception as e:
        print(f"[tracker] ticket_spend error: {e}", file=sys.stderr)
        return 0.0


def get_run_ticket_id(run_id: int) -> int | None:
    """The ticket a run attempts, or None for a run nobody filed a ticket for."""
    if not run_id:
        return None
    con = _connect()
    row = con.execute("SELECT ticket_id FROM runs WHERE id=?", (run_id,)).fetchone()
    return int(row["ticket_id"]) if row and row["ticket_id"] is not None else None


def get_ticket_events(ticket_id: int) -> list[dict]:
    """Every recorded status change for a ticket, oldest first."""
    con = _connect()
    rows = con.execute(
        "SELECT * FROM ticket_events WHERE ticket_id=? ORDER BY id ASC", (ticket_id,)
    ).fetchall()
    return [dict(r) for r in rows]


def count_tickets_in_flight(project_path: str) -> int:
    """How many of a project's tickets currently hold a WIP slot."""
    from .tickets import IN_FLIGHT

    placeholders = ",".join("?" * len(IN_FLIGHT))
    con = _connect()
    clause, params = _project_clause(con, project_path)
    row = con.execute(
        f"""SELECT COUNT(*) FROM backlog_items
            WHERE {clause} AND COALESCE(type,'') != 'subtask'
              AND status IN ({placeholders})""",
        (*params, *IN_FLIGHT),
    ).fetchone()
    return int(row[0]) if row else 0


def list_ready_tickets(project_path: str, limit: int | None = None) -> list[dict]:
    """The continuous queue: tickets in `ready`, highest priority first."""
    from .tickets import READY

    con = _connect()
    clause, params = _project_clause(con, project_path)
    query = (f"SELECT * FROM backlog_items WHERE {clause} AND status=?"
             " AND COALESCE(type,'') != 'subtask'"
             " ORDER BY priority ASC, created_at ASC, id ASC")
    params = [*params, READY]
    if limit is not None:
        query += " LIMIT ?"
        params.append(limit)
    return [dict(r) for r in con.execute(query, params).fetchall()]


def list_plan_tickets(plan_id: int) -> list[dict]:
    """The tickets a planning run produced, in queue order."""
    con = _connect()
    rows = con.execute(
        "SELECT * FROM backlog_items WHERE plan_id=? ORDER BY priority ASC, id ASC",
        (plan_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def get_ticket_runs(ticket_id: int) -> list[dict]:
    """Every run that attempted this ticket, oldest first.

    The retro is written from all of them, not just the last: how many builds a
    ticket took is one of the few things its history says about difficulty.
    """
    try:
        con = _connect()
        rows = con.execute(
            "SELECT * FROM runs WHERE ticket_id=? ORDER BY id ASC", (ticket_id,)
        ).fetchall()
        return [dict(r) for r in rows]
    except Exception as e:
        print(f"[tracker] get_ticket_runs error: {e}", file=sys.stderr)
        return []


def list_pull_request_runs(project_path: str) -> list[dict[str, Any]]:
    """The runs of this project's tickets that have a pull request, oldest first."""
    key = project_path_key(project_path)
    rows = _connect().execute(
        "SELECT * FROM runs WHERE COALESCE(pr_url,'') != '' AND ticket_id IS NOT NULL"
        " ORDER BY id ASC"
    ).fetchall()
    return [dict(r) for r in rows if project_path_key(r["project_path"]) == key]


def get_running_ticket_run(ticket_id: int) -> dict[str, Any] | None:
    """The run of this ticket still in status ``running``, newest first, if any."""
    con = _connect()
    row = con.execute(
        "SELECT * FROM runs WHERE ticket_id=? AND status='running' ORDER BY id DESC LIMIT 1",
        (ticket_id,),
    ).fetchone()
    return dict(row) if row else None


def get_ticket_run(ticket_id: int) -> dict | None:
    """The most recent run that attempted this ticket."""
    con = _connect()
    row = con.execute(
        "SELECT * FROM runs WHERE ticket_id=? ORDER BY id DESC LIMIT 1", (ticket_id,)
    ).fetchone()
    return dict(row) if row else None


def list_project_tickets(project_path: str, status: str | None = None) -> list[dict]:
    """Every ticket for a project — subtasks excluded."""
    con = _connect()
    clause, params = _project_clause(con, project_path)
    query = (f"SELECT * FROM backlog_items WHERE {clause}"
             " AND COALESCE(type,'') != 'subtask'")
    if status:
        query += " AND status=?"
        params.append(status)
    query += " ORDER BY priority ASC, created_at ASC, id ASC"
    return [dict(r) for r in con.execute(query, params).fetchall()]


def get_project_last_activity(project_path: str) -> datetime | None:
    """When something last happened in a project: a ticket filed or changed, or
    a run started or finished. None for a project with no history."""
    con = _connect()
    clause, params = _project_clause(con, project_path)
    mine = f"SELECT id FROM backlog_items WHERE {clause}"
    rows = con.execute(
        f"""SELECT MAX(created_at) FROM backlog_items WHERE {clause}
            UNION ALL
            SELECT MAX(created_at) FROM ticket_events WHERE ticket_id IN ({mine})
            UNION ALL
            SELECT MAX(COALESCE(finished_at, started_at)) FROM runs
             WHERE {_PATH_KEY_SQL} = ? OR ticket_id IN ({mine})""",
        (*params, *params, project_path_key(project_path), *params),
    ).fetchall()
    stamps = []
    for row in rows:
        stamp = _parse_ts(row[0])
        if stamp is not None:
            stamps.append(stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC))
    return max(stamps, default=None)


def list_backlog_items(status: str = None, project_path: str = None,
                       type: str = None) -> list:
    with _lock:
        with _connect() as con:
            query = "SELECT * FROM backlog_items WHERE 1=1"
            params = []
            if status:
                query += " AND status=?"; params.append(status)
            if project_path:
                clause, path_params = _project_clause(con, project_path)
                query += f" AND {clause}"; params.extend(path_params)
            if type:
                query += " AND type=?"; params.append(type)
            query += " ORDER BY priority ASC, created_at ASC"
            rows = con.execute(query, params).fetchall()
            return [dict(r) for r in rows]


def update_backlog_item(item_id: int, *, only_status: str = "",
                        **fields: Any) -> bool:
    """Write fields of a ticket. With ``only_status``, only while the ticket is
    still in that status; False when nothing was written."""
    if not fields:
        return False
    from .tickets import (
        fallback_name,
        fallback_summary,
        normalize_name,
        normalize_summary,
    )

    for column, normalize in (("name", normalize_name), ("summary", normalize_summary)):
        if column in fields:
            fields[column] = normalize(fields[column])
    with _lock:
        with _connect() as con:
            row = con.execute(
                "SELECT title, description, name, summary FROM backlog_items WHERE id=?",
                (item_id,),
            ).fetchone()
            if row:
                title = fields.get("title", row["title"])
                description = fields.get("description", row["description"])
                for column, fallback in (("name", fallback_name),
                                         ("summary", fallback_summary)):
                    # An emptied field is filled again. One that was taken from
                    # the old title follows the new one.
                    emptied = column in fields and not fields[column]
                    follows = (column not in fields and "title" in fields
                               and row[column] == fallback(row["title"], row["description"]))
                    if emptied or follows:
                        fields[column] = fallback(title, description)
            set_clause = ", ".join(f"{k}=?" for k in fields)
            sql = f"UPDATE backlog_items SET {set_clause} WHERE id=?"
            params = [*fields.values(), item_id]
            if only_status:
                sql += " AND status=?"
                params.append(only_status)
            return con.execute(sql, params).rowcount > 0


def delete_backlog_item(item_id: int) -> None:
    with _lock:
        with _connect() as con:
            con.execute("DELETE FROM backlog_items WHERE id=?", (item_id,))


def get_backlog_item(item_id: int) -> dict | None:
    con = _connect()
    row = con.execute("SELECT * FROM backlog_items WHERE id=?", (item_id,)).fetchone()
    return dict(row) if row else None


def list_issues(project_id: int, status: str | None = None) -> list[dict]:
    """Return all type='issue' backlog items for a project."""
    con = _connect()
    query = "SELECT * FROM backlog_items WHERE project_id=? AND type='issue'"
    params: list = [project_id]
    if status:
        query += " AND status=?"; params.append(status)
    query += " ORDER BY priority ASC, created_at ASC"
    rows = con.execute(query, params).fetchall()
    return [dict(r) for r in rows]


def create_subtask_backlog_items(
    run_id: int,
    subtasks: list,
    project_path: str,
    claude_md_path: str,
    project_id: int | None,
) -> None:
    """Save each approved subtask as a backlog item so the project task view shows them."""
    project_path = normalize_project_path(project_path)
    try:
        with _lock:
            with _connect() as con:
                for st in subtasks:
                    # Skip if this subtask was already recorded for this run
                    already = con.execute(
                        "SELECT 1 FROM backlog_items WHERE run_id=? AND subtask_id=?",
                        (run_id, str(st.get("id", ""))),
                    ).fetchone()
                    if already:
                        continue
                    files = ", ".join(st.get("target_files") or []) or "—"
                    description = (
                        f"[Run #{run_id}] agent: {st.get('agent_type', '?')} | "
                        f"files: {files}"
                    )
                    con.execute(
                        """INSERT INTO backlog_items
                           (title, description, project_path, claude_md_path,
                            priority, status, project_id, run_id, subtask_id,
                            type, agent_type, target_files)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            st.get("description", "")[:200],
                            description,
                            project_path,
                            claude_md_path,
                            50,
                            "pending",
                            project_id,
                            run_id,
                            str(st.get("id", "")),
                            "subtask",
                            st.get("agent_type", ""),
                            ",".join(st.get("target_files") or []),
                        ),
                    )
    except Exception as e:
        print(f"[tracker] create_subtask_backlog_items error: {e}", file=sys.stderr)


def update_subtask_item_status(run_id: int, subtask_id: str, status: str) -> None:
    """Update the backlog item status for a specific subtask within a run."""
    try:
        with _lock:
            with _connect() as con:
                con.execute(
                    "UPDATE backlog_items SET status=? WHERE run_id=? AND subtask_id=?",
                    (status, run_id, str(subtask_id)),
                )
    except Exception as e:
        print(f"[tracker] update_subtask_item_status error: {e}", file=sys.stderr)


def get_run_subtask_statuses(run_id: int) -> dict[str, str]:
    """Return {subtask_id: status} for all backlog items belonging to a run."""
    try:
        with _connect() as con:
            rows = con.execute(
                "SELECT subtask_id, status FROM backlog_items WHERE run_id=? AND subtask_id IS NOT NULL",
                (run_id,),
            ).fetchall()
        return {r["subtask_id"]: r["status"] for r in rows}
    except Exception:
        return {}


def get_project_task_summary() -> list[dict]:
    """Per-project ticket counts, one column per lifecycle status."""
    try:
        with _connect() as conn:
            rows = conn.execute("""
                SELECT p.id, p.name, p.project_path,
                       COUNT(CASE WHEN b.status='backlog'     THEN 1 END) AS backlog,
                       COUNT(CASE WHEN b.status='ready'       THEN 1 END) AS ready,
                       COUNT(CASE WHEN b.status='in_progress' THEN 1 END) AS in_progress,
                       COUNT(CASE WHEN b.status='in_review'   THEN 1 END) AS in_review,
                       COUNT(CASE WHEN b.status='in_qa'       THEN 1 END) AS in_qa,
                       COUNT(CASE WHEN b.status='done'        THEN 1 END) AS done,
                       COUNT(CASE WHEN b.status='rejected'    THEN 1 END) AS rejected,
                       COUNT(CASE WHEN b.status='shipped'     THEN 1 END) AS shipped,
                       COUNT(b.id) AS total
                FROM projects p
                LEFT JOIN backlog_items b
                       ON b.project_path = p.project_path
                      AND COALESCE(b.type,'') != 'subtask'
                WHERE p.active = 1
                GROUP BY p.id
                ORDER BY p.name ASC
            """).fetchall()
            return [dict(r) for r in rows]
    except Exception as e:
        print(f"[tracker] get_project_task_summary error: {e}", file=sys.stderr)
        return []


# ── Sprint Plans ──────────────────────────────────────────────────────────────

def create_sprint_plan(run_id: int, plan_json: str, *,
                       design_text: str = "", critique_text: str = "",
                       business_summary: str = "") -> int:
    con = _connect()
    cur = con.execute(
        "INSERT INTO sprint_plans (run_id, plan_json, design_text, critique_text, business_summary) VALUES (?,?,?,?,?)",
        (run_id, plan_json, design_text, critique_text, business_summary),
    )
    con.commit()
    return cur.lastrowid


def approve_sprint_plan(plan_id: int) -> None:
    con = _connect()
    con.execute(
        "UPDATE sprint_plans SET approved=1, approved_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id=?",
        (plan_id,),
    )
    con.commit()


def append_sprint_plan_replan(run_id: int, replan_entry: dict) -> None:
    """Append a replan entry to sprint_plans.replans for audit trail."""
    con = _connect()
    row = con.execute(
        "SELECT id, replans FROM sprint_plans WHERE run_id=? ORDER BY id DESC LIMIT 1",
        (run_id,),
    ).fetchone()
    if not row:
        return
    replans = json.loads(row["replans"] or "[]")
    replans.append(replan_entry)
    con.execute("UPDATE sprint_plans SET replans=? WHERE id=?", (json.dumps(replans), row["id"]))
    con.commit()


def get_sprint_plan(run_id: int) -> dict | None:
    con = _connect()
    row = con.execute(
        "SELECT * FROM sprint_plans WHERE run_id=? ORDER BY id DESC LIMIT 1", (run_id,)
    ).fetchone()
    if not row:
        return None
    return dict(row)


# ── Projects registry ─────────────────────────────────────────────────────────

def _project_row(row: sqlite3.Row) -> dict:
    d = dict(row)
    try:
        d["tech_stack"] = json.loads(d.get("tech_stack") or "[]")
    except (json.JSONDecodeError, TypeError):
        d["tech_stack"] = []
    return d


def add_project(name: str, project_path: str, claude_md_path: str,
                repo_url: str = "", default_branch: str = "main",
                tech_stack: list = None, test_command: str = "pytest",
                description: str = "") -> int:
    con = _connect()
    project_path = normalize_project_path(project_path)
    # A project that was shared when it was removed comes back shared.
    removed = _SHARED_REMOVED + project_path_key(project_path)
    was_shared = con.execute("SELECT 1 FROM app_state WHERE key=?", (removed,)).fetchone()
    cur = con.execute(
        """INSERT INTO projects
           (name, project_path, claude_md_path, repo_url, default_branch,
            tech_stack, test_command, description, shared)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (name, project_path, claude_md_path, repo_url, default_branch,
         json.dumps(tech_stack or []), test_command, description,
         1 if was_shared else 0),
    )
    con.execute("DELETE FROM app_state WHERE key=?", (removed,))
    con.commit()
    return cur.lastrowid


def _same_path(a: str, b: str) -> bool:
    # Stored paths mix "C:/x" and "C:\\x" spellings; one key per project folds them.
    return project_path_key(a) == project_path_key(b)


def ensure_project(project_path: str) -> int | None:
    """Register project_path in the projects table if no row names it yet.

    Called for every new run, so a project shows up in list_projects without a
    separate registration step. Best-effort: a failure here must never stop the
    run that triggered it. Returns the project id, or None if not registered.
    """
    try:
        path = Path(project_path).expanduser()
        if not path.is_dir():
            return None
        con = _connect()
        for row in con.execute("SELECT id, project_path FROM projects").fetchall():
            if _same_path(row["project_path"], str(path)):
                return int(row["id"])
        resolved = str(path.resolve())
        return add_project(
            name=path.resolve().name,
            project_path=resolved,
            claude_md_path=str(Path(resolved) / "CLAUDE.md"),
        )
    except Exception as e:
        print(f"[tracker] ensure_project error for {project_path}: {e}", file=sys.stderr)
        return None


def list_projects(active_only: bool = True) -> list:
    con = _connect()
    query = "SELECT * FROM projects"
    if active_only:
        query += " WHERE active=1"
    query += " ORDER BY name ASC"
    return [_project_row(r) for r in con.execute(query).fetchall()]


def get_project(project_id: int) -> dict | None:
    con = _connect()
    row = con.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
    return _project_row(row) if row else None


def get_project_by_path(project_path: str) -> dict | None:
    """The registered project at this path, however either spelling reads."""
    con = _connect()
    row = con.execute("SELECT * FROM projects WHERE project_path=?", (project_path,)).fetchone()
    if row is None:
        project_id = _project_id_for_path(con, project_path)
        if project_id is None:
            return None
        row = con.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
    return _project_row(row) if row else None


def update_project(project_id: int, **fields: Any) -> None:
    if not fields:
        return
    if "tech_stack" in fields and isinstance(fields["tech_stack"], list):
        fields["tech_stack"] = json.dumps(fields["tech_stack"])
    if "shared" in fields and not fields["shared"]:
        fields["github_sync"] = 0       # the import is for shared projects only
    if "github_sync" in fields and not fields["github_sync"]:
        fields["auto_pr"] = 0           # pull requests build on the import
    con = _connect()
    set_clause = ", ".join(f"{k}=?" for k in fields)
    con.execute(f"UPDATE projects SET {set_clause} WHERE id=?", [*fields.values(), project_id])
    con.commit()


# ── Autopilot, per project ───────────────────────────────────────────────────
#
# The switch and the daily cap live on the project row, so they survive a
# restart and are the same fact for the CLI, Discord, the queue and the
# periodic check. The rules are in eng_crew/autopilot.py; these are its reads
# and writes.

def set_project_autopilot(project_path: str, *, enabled: bool | None = None,
                          daily_cap_usd: float | None = None) -> bool:
    """Set a project's autopilot switch and/or its daily cap. False if unknown."""
    project = get_project_by_path(normalize_project_path(project_path))
    if not project:
        return False
    fields: dict[str, Any] = {}
    if enabled is not None:
        fields["autopilot_enabled"] = 1 if enabled else 0
    if daily_cap_usd is not None:
        fields["autopilot_daily_cap_usd"] = float(daily_cap_usd)
    if fields:
        update_project(int(project["id"]), **fields)
    return True


def get_app_state(key: str) -> str | None:
    """One eng-crew-wide fact by key (the ``app_state`` table), or None."""
    try:
        row = _connect().execute(
            "SELECT value FROM app_state WHERE key=?", (key,)
        ).fetchone()
        return str(row[0]) if row else None
    except Exception as e:
        print(f"[tracker] get_app_state error: {e}", file=sys.stderr)
        return None


def set_app_state(key: str, value: str) -> None:
    with _lock:
        with _connect() as conn:
            conn.execute(
                """INSERT INTO app_state (key, value, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value,
                                                  updated_at=excluded.updated_at""",
                (key, value, _now()),
            )


def claim_app_state(key: str, value: str, *, stale_after: float | None = None) -> bool:
    """Write a fact only while nobody holds it. True when this call now holds it.

    The insert and the check are one statement, so of two processes that claim
    the same key at once exactly one wins. With ``stale_after`` (seconds), a
    holder whose claim is older than that — a process that died holding it —
    is taken over instead of waited on forever.
    """
    with _lock:
        with _connect() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO app_state (key, value, updated_at) VALUES (?, ?, ?)",
                (key, value, _now()),
            )
            if cur.rowcount > 0:
                return True
            if stale_after is None:
                return False
            cutoff = (datetime.now(UTC) - timedelta(seconds=stale_after)
                      ).strftime("%Y-%m-%dT%H:%M:%SZ")
            cur = conn.execute(
                "UPDATE app_state SET value=?, updated_at=? WHERE key=? AND updated_at < ?",
                (value, _now(), key, cutoff),
            )
            return cur.rowcount > 0


def delete_app_state(key: str, expected: str | None = None) -> bool:
    """Remove a fact. With ``expected``, only while it still holds that value.

    True when this call removed it — which is how two processes that both see a
    pause run out agree that exactly one of them continues from it.
    """
    with _lock:
        with _connect() as conn:
            if expected is None:
                cur = conn.execute("DELETE FROM app_state WHERE key=?", (key,))
            else:
                cur = conn.execute(
                    "DELETE FROM app_state WHERE key=? AND value=?", (key, expected)
                )
            return cur.rowcount > 0


def list_autopilot_projects() -> list[dict[str, Any]]:
    """Every project whose autopilot is on, for the periodic check."""
    con = _connect()
    rows = con.execute(
        "SELECT * FROM projects WHERE COALESCE(autopilot_enabled, 0) = 1 ORDER BY name ASC"
    ).fetchall()
    return [_project_row(r) for r in rows]


def autopilot_spend_today(project_path: str, day: str | None = None) -> float:
    """What autopilot's own builds have cost this project today.

    "Autopilot's own" means a run whose ticket autopilot claimed — the
    ``in_progress`` event credited to it — on the same day. A build a person
    started is their decision to spend and is none of the cap's business. Cost
    is read the way :func:`ticket_spend` reads it: whichever of the stored
    total and the charged events is larger, since paid steps land after a run
    is closed.
    """
    from .autopilot import ACTOR

    day = day or _now()[:10]
    try:
        con = _connect()
        # The ticket's project, not the run's: a run's path is whatever the
        # caller handed it, while the ticket is the thing filed against a
        # project. Both spellings and the project_id are matched, as everywhere.
        clause, params = _project_clause(con, project_path)
        rows = con.execute(
            f"""SELECT COALESCE(r.total_cost_usd, 0.0) AS stored,
                       COALESCE((SELECT SUM(cost_usd) FROM subtask_events
                                 WHERE run_id = r.id), 0.0) AS charged
                FROM runs r
                WHERE r.ticket_id IN (
                        SELECT id FROM backlog_items WHERE {clause}
                      )
                  AND substr(r.started_at, 1, 10) = ?
                  AND EXISTS (SELECT 1 FROM ticket_events e
                              WHERE e.ticket_id = r.ticket_id AND e.actor = ?
                                AND e.to_status = 'in_progress'
                                AND substr(e.created_at, 1, 10) = ?)""",
            (*params, day, ACTOR, day),
        ).fetchall()
        return float(sum(max(float(r["stored"]), float(r["charged"])) for r in rows))
    except Exception as e:
        print(f"[tracker] autopilot_spend_today error: {e}", file=sys.stderr)
        return 0.0


def delete_project(project_id: int) -> None:
    con = _connect()
    row = con.execute(
        "SELECT project_path, shared FROM projects WHERE id=?", (project_id,)
    ).fetchone()
    if row and row["shared"]:
        # Its lessons stay in the store, so they stay its own.
        key = project_path_key(row["project_path"])
        set_app_state(_SHARED_REMOVED + key, key)
    con.execute("DELETE FROM projects WHERE id=?", (project_id,))
    con.commit()


# ── Shared projects ──────────────────────────────────────────────────────────
#
# A shared project is a repository other people work on too. What eng-crew
# learned on this person's other projects must not reach it, and what it learned
# there stays there. The switch is `projects.shared`; a folder inside a shared
# project counts as that project.

#: `app_state` keys that remember a shared project somebody removed.
_SHARED_REMOVED = "shared-removed:"


def _shared_path_keys(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        """SELECT project_path FROM projects WHERE COALESCE(shared, 0) = 1
           UNION ALL
           SELECT value FROM app_state WHERE key LIKE ?""",
        (_SHARED_REMOVED + "%",),
    ).fetchall()
    return {project_path_key(r[0]) for r in rows} - {""}


def _in_shared(path: str | Path | None, shared: set[str]) -> bool:
    key = project_path_key(path)
    return any(key == s or key.startswith(s.rstrip("/") + "/") for s in shared)


def is_shared_project(project_path: str | Path | None) -> bool:
    """Is this path a shared project, or a folder inside one?

    A tracker that cannot be read answers yes: keeping a private project apart
    by mistake costs a hint, and the other mistake publishes something.
    """
    try:
        return _in_shared(project_path, _shared_path_keys(_connect()))
    except Exception as e:
        print(f"[tracker] is_shared_project error: {e}", file=sys.stderr)
        return True


def has_shared_projects() -> bool:
    """Is any project shared? Yes too when the tracker cannot be read."""
    try:
        return bool(_shared_path_keys(_connect()))
    except Exception as e:
        print(f"[tracker] has_shared_projects error: {e}", file=sys.stderr)
        return True


def set_project_shared(project_path: str, shared: bool) -> bool:
    """Turn a project's shared switch on or off, registering the folder first if
    need be: it has to be markable before its first build. False if it cannot be.
    """
    project = get_project_by_path(normalize_project_path(project_path))
    project_id = project["id"] if project else ensure_project(project_path)
    if project_id is None:
        return False
    update_project(int(project_id), shared=1 if shared else 0)
    return True


# ── Team Memory ───────────────────────────────────────────────────────────────

def add_memory(
    run_id: int,
    project_path: str,
    date: str,
    title: str,
    task: str,
    what_worked: str,
    what_didnt: str,
    lesson: str,
    files_touched: str,
    raw_text: str,
) -> int:
    """Insert a structured memory lesson and return its ID."""
    # Keyed by project path, so it gets the same one spelling as a ticket.
    project_path = normalize_project_path(project_path)
    with _lock:
        with _connect() as con:
            cur = con.execute(
                """INSERT INTO memories
                   (run_id, project_path, date, title, task, what_worked,
                    what_didnt, lesson, files_touched, raw_text)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (run_id, project_path, date, title, task, what_worked,
                 what_didnt, lesson, files_touched, raw_text),
            )
            return cur.lastrowid


def clear_project_tasks(project_id: int) -> int:
    """Delete all tickets (and their events) for a project. Returns count deleted."""
    try:
        with _lock:
            with _connect() as conn:
                p = conn.execute("SELECT project_path FROM projects WHERE id=?", (project_id,)).fetchone()
                if not p:
                    return 0
                project_path = p[0]
                conn.execute(
                    """DELETE FROM ticket_events WHERE ticket_id IN (
                           SELECT id FROM backlog_items WHERE project_path=?)""",
                    (project_path,),
                )
                total = conn.execute(
                    "DELETE FROM backlog_items WHERE project_path=?", (project_path,)
                ).rowcount
                print(f"[tracker] clear_project_tasks: deleted {total} records for project {project_id}", file=sys.stderr)
                return total
    except Exception as e:
        print(f"[tracker] clear_project_tasks error: {e}", file=sys.stderr)
        return 0


def clear_all_tasks() -> dict:
    """Delete ALL tickets, ticket events, and project plans. Returns counts."""
    try:
        with _lock:
            with _connect() as conn:
                c1 = conn.execute("DELETE FROM ticket_events").rowcount
                c2 = conn.execute("DELETE FROM project_plans").rowcount
                c3 = conn.execute("DELETE FROM backlog_items").rowcount
                counts = {"ticket_events": c1, "project_plans": c2, "backlog_items": c3}
                print(f"[tracker] clear_all_tasks: {counts}", file=sys.stderr)
                return counts
    except Exception as e:
        print(f"[tracker] clear_all_tasks error: {e}", file=sys.stderr)
        return {}


# ── Project Plans (Scrum Master) ──────────────────────────────────────────────

def create_project_plan(project_id: int, goal: str) -> int:
    with _lock:
        with _connect() as conn:
            # An active plan that already produced tickets is the plan; reuse it
            # rather than stacking a second one over the same work.
            existing = conn.execute(
                "SELECT id FROM project_plans WHERE project_id=? AND status='active' ORDER BY id DESC LIMIT 1",
                (project_id,),
            ).fetchone()
            if existing:
                ticket_count = conn.execute(
                    "SELECT COUNT(*) FROM backlog_items WHERE plan_id=?",
                    (existing["id"],),
                ).fetchone()[0]
                if ticket_count > 0:
                    return existing["id"]
            cur = conn.execute(
                "INSERT INTO project_plans (project_id, goal) VALUES (?, ?)",
                (project_id, goal),
            )
            # Archive any previously active plan (only reached when it produced no tickets)
            conn.execute(
                "UPDATE project_plans SET status='archived' WHERE project_id=? AND id!=? AND status='active'",
                (project_id, cur.lastrowid),
            )
            return cur.lastrowid


def get_project_plan(plan_id: int) -> dict | None:
    con = _connect()
    row = con.execute("SELECT * FROM project_plans WHERE id=?", (plan_id,)).fetchone()
    return dict(row) if row else None


def get_active_plan(project_id: int) -> dict | None:
    con = _connect()
    row = con.execute(
        "SELECT * FROM project_plans WHERE project_id=? AND status='active' ORDER BY id DESC LIMIT 1",
        (project_id,),
    ).fetchone()
    return dict(row) if row else None


def update_project_plan(plan_id: int, **fields: Any) -> None:
    if not fields:
        return
    try:
        with _lock:
            with _connect() as conn:
                set_clause = ", ".join(f"{k}=?" for k in fields)
                conn.execute(
                    f"UPDATE project_plans SET {set_clause} WHERE id=?",
                    [*fields.values(), plan_id],
                )
    except Exception as e:
        print(f"[tracker] update_project_plan error: {e}", file=sys.stderr)


def get_memories(
    project_path: str | None = None,
    limit_project: int = 10,
    limit_global: int = 5,
) -> list[dict]:
    """
    Return memories ordered by relevance:
    - If project_path is given: up to limit_project project-specific memories (newest first),
      then up to limit_global memories from other projects (newest first).
    - If no project_path: return the most recent limit_global + limit_project memories globally.

    A shared project (:func:`is_shared_project`) gets only its own memories, and
    its memories are in no other answer. This is the one read of the store, so
    the rule holds for every caller.
    """
    try:
        with _connect() as con:
            shared = _shared_path_keys(con)
            # Left out in SQL, before the limit, so hidden rows use up no places.
            visible = "1"
            if shared:
                con.create_function(
                    "in_shared_project", 1, lambda path: _in_shared(path, shared))
                visible = "NOT in_shared_project(project_path)"
            if project_path:
                # A lesson is this project's however its path is spelled.
                key = project_path_key(project_path)
                project_rows = con.execute(
                    f"""SELECT * FROM memories WHERE {_PATH_KEY_SQL} = ?
                       ORDER BY id DESC LIMIT ?""",
                    (key, limit_project),
                ).fetchall()
                if _in_shared(project_path, shared):
                    return [dict(r) for r in project_rows]
                global_rows = con.execute(
                    f"""SELECT * FROM memories WHERE {_PATH_KEY_SQL} != ? AND {visible}
                       ORDER BY id DESC LIMIT ?""",
                    (key, limit_global),
                ).fetchall()
                return [dict(r) for r in project_rows] + [dict(r) for r in global_rows]
            else:
                rows = con.execute(
                    f"SELECT * FROM memories WHERE {visible} ORDER BY id DESC LIMIT ?",
                    (limit_project + limit_global,),
                ).fetchall()
                return [dict(r) for r in rows]
    except Exception as e:
        print(f"[tracker] get_memories error: {e}", file=sys.stderr)
        return []


# ── Subtask review gate ────────────────────────────────────────────────────────

def set_subtask_review_pending(run_id: int, subtask: dict, exec_result: dict) -> None:
    """Store a pending subtask review so the dashboard can display it."""
    try:
        summary = ""
        if isinstance(exec_result, dict):
            summary = exec_result.get("output") or exec_result.get("summary") or ""
            if isinstance(summary, str) and len(summary) > 500:
                summary = summary[:500] + "..."
        tests_passed = 1
        if isinstance(exec_result, dict):
            tests_passed = 0 if exec_result.get("tests_failed") else 1
        with _lock:
            with _connect() as con:
                # Clear any previous review for this run first
                con.execute("DELETE FROM subtask_reviews WHERE run_id=?", (run_id,))
                con.execute(
                    """INSERT INTO subtask_reviews
                       (run_id, subtask_id, description, agent_type, target_files, exec_summary, tests_passed, status)
                       VALUES (?,?,?,?,?,?,?,'pending')""",
                    (
                        run_id,
                        str(subtask.get("id", "")),
                        subtask.get("description", "")[:300],
                        subtask.get("agent_type", ""),
                        ",".join(subtask.get("target_files") or []),
                        summary,
                        tests_passed,
                    ),
                )
    except Exception as e:
        print(f"[tracker] set_subtask_review_pending error: {e}", file=sys.stderr)


def clear_subtask_review(run_id: int) -> None:
    """Remove the pending review record after it's been resolved."""
    try:
        with _lock:
            with _connect() as con:
                con.execute(
                    "UPDATE subtask_reviews SET status='resolved', resolved_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE run_id=? AND status='pending'",
                    (run_id,),
                )
    except Exception as e:
        print(f"[tracker] clear_subtask_review error: {e}", file=sys.stderr)


def get_pending_subtask_reviews() -> list[dict]:
    """Return all currently pending subtask reviews."""
    try:
        with _connect() as con:
            rows = con.execute(
                "SELECT * FROM subtask_reviews WHERE status='pending' ORDER BY created_at ASC"
            ).fetchall()
            return [dict(r) for r in rows]
    except Exception as e:
        print(f"[tracker] get_pending_subtask_reviews error: {e}", file=sys.stderr)
        return []


def set_subtask_clarification(run_id: int, subtask_id: str, question: str, options: list[str] | None = None) -> None:
    """Agent is stuck, needs human answer."""
    try:
        options_json = json.dumps(options) if options else None
        with _lock:
            with _connect() as con:
                # Clear any existing pending review for this subtask
                con.execute("DELETE FROM subtask_reviews WHERE run_id=? AND subtask_id=?", (run_id, subtask_id))
                con.execute(
                    """INSERT INTO subtask_reviews
                       (run_id, subtask_id, clarification_question, clarification_options, status)
                       VALUES (?, ?, ?, ?, 'awaiting_clarification')""",
                    (run_id, subtask_id, question, options_json),
                )
    except Exception as e:
        print(f"[tracker] set_subtask_clarification error: {e}", file=sys.stderr)


def get_pending_clarifications() -> list[dict]:
    try:
        with _connect() as con:
            rows = con.execute(
                "SELECT * FROM subtask_reviews WHERE status='awaiting_clarification' ORDER BY created_at ASC"
            ).fetchall()
            return [dict(r) for r in rows]
    except Exception as e:
        print(f"[tracker] get_pending_clarifications error: {e}", file=sys.stderr)
        return []


def resolve_subtask_clarification(run_id: int, subtask_id: str, answer: str) -> None:
    try:
        with _lock:
            with _connect() as con:
                con.execute(
                    """UPDATE subtask_reviews
                       SET clarification_response=?, status='resolved',
                           resolved_at=strftime('%Y-%m-%dT%H:%M:%SZ','now')
                       WHERE run_id=? AND subtask_id=? AND status='awaiting_clarification'""",
                    (answer, run_id, subtask_id),
                )
    except Exception as e:
        print(f"[tracker] resolve_subtask_clarification error: {e}", file=sys.stderr)


def add_partial_memory(
    run_id: int,
    subtask_id: str,
    outcome: str,
    lesson_hint: str | None = None,
) -> None:
    """Write an incremental subtask record for partial recovery and richer final memory."""
    try:
        with _lock:
            with _connect() as con:
                # Upsert: remove existing record for this subtask if any
                con.execute(
                    "DELETE FROM partial_memories WHERE run_id=? AND subtask_id=?",
                    (run_id, str(subtask_id)),
                )
                con.execute(
                    """INSERT INTO partial_memories
                       (run_id, subtask_id, outcome, lesson_hint)
                       VALUES (?, ?, ?, ?)""",
                    (run_id, str(subtask_id), outcome, lesson_hint),
                )
    except Exception as e:
        print(f"[tracker] add_partial_memory error: {e}", file=sys.stderr)


def get_partial_memories(run_id: int) -> list[dict[str, Any]]:
    """Return all incremental subtask records for a given run."""
    try:
        with _connect() as con:
            rows = con.execute(
                "SELECT * FROM partial_memories WHERE run_id=? ORDER BY id ASC",
                (run_id,),
            ).fetchall()
            return [dict(r) for r in rows]
    except Exception as e:
        print(f"[tracker] get_partial_memories error: {e}", file=sys.stderr)
        return []


def get_from_subtask_cache(project_path: str, description: str, target_files: list[str]) -> str | None:
    """Check if a matching subtask patch exists in the cache."""
    import hashlib
    files_str = ",".join(sorted(target_files or []))
    subtask_hash = hashlib.sha256(f"{description}|{files_str}".encode()).hexdigest()
    try:
        with _connect() as conn:
            row = conn.execute(
                "SELECT patch FROM subtask_cache WHERE project_path=? AND subtask_hash=?",
                (project_path, subtask_hash)
            ).fetchone()
            return row["patch"] if row else None
    except Exception as e:
        print(f"[tracker] get_from_subtask_cache error: {e}", file=sys.stderr)
        return None


def add_to_subtask_cache(project_path: str, description: str, target_files: list[str], patch: str) -> None:
    """Save a successful subtask patch to the cache."""
    if not patch:
        return
    import hashlib
    files_str = ",".join(sorted(target_files or []))
    subtask_hash = hashlib.sha256(f"{description}|{files_str}".encode()).hexdigest()
    try:
        with _lock:
            with _connect() as conn:
                conn.execute(
                    """INSERT OR REPLACE INTO subtask_cache
                       (project_path, subtask_hash, description, target_files, patch)
                       VALUES (?, ?, ?, ?, ?)""",
                    (project_path, subtask_hash, description, files_str, patch)
                )
                conn.commit()
    except Exception as e:
        print(f"[tracker] add_to_subtask_cache error: {e}", file=sys.stderr)


async def clean_stale_runs():
    """
    Connects to the SQLite database (tracking.db) and deletes all records
    associated with runs that have a status of 'rejected', 'failed', or 'aborted'.
    The deletion also applies to related records in subtask_events,
    subtask_reviews, and memories tables before removing the entries
    from the runs table itself.
    """
    stale_statuses = ('rejected', 'failed', 'aborted')

    async with aiosqlite.connect(str(DB_PATH)) as db:
        cursor = await db.execute(
            "SELECT id FROM runs WHERE status IN (?, ?, ?)",
            stale_statuses
        )
        stale_run_ids = [row[0] for row in await cursor.fetchall()]
        await cursor.close()

        if not stale_run_ids:
            return

        placeholders = ','.join(['?' for _ in stale_run_ids])

        # Clean up all related tables
        tables = [
            "subtask_events", "subtask_reviews", "memories", "backlog_items",
            "sprint_plans", "partial_memories"
        ]
        for table in tables:
            await db.execute(
                f"DELETE FROM {table} WHERE run_id IN ({placeholders})",
                stale_run_ids
            )

        await db.execute(
            f"DELETE FROM runs WHERE id IN ({placeholders})",
            stale_run_ids
        )

        await db.commit()
