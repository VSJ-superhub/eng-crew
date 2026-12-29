"""Assigned GitHub issues become backlog tickets in the projects that opt in.

GitHub is a fake that answers the `gh` calls; git is real, against local bare
repositories, so "the checkout did not move" is checked and not assumed.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import subprocess
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from eng_crew import (
    autopilot,
    basing,
    config,
    dispatch,
    git_skill,
    github_sync,
    pipeline,
    run,
    tickets,
    tracker,
)
from eng_crew.cli import app as cli_app
from eng_crew.config import Settings

TOKEN = "gho_SecretTokenValue0123456789abcdef"
URL_TOKEN = "ghp_OriginUrlSecret0123456789abcdef"


def _git(*args: str, cwd: Path) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    assert done.returncode == 0, f"git {args}: {done.stderr}"
    return done.stdout.strip()


class FakeGitHub:
    """Answers `gh`. Its issue list ignores the filters, so eng-crew's own
    checks are what keeps an issue out."""

    def __init__(self) -> None:
        self.login = "ana"
        self.issues: dict[tuple[str, str, int], dict[str, Any]] = {}
        self.blockers: dict[tuple[str, str, int], list[tuple[str, str, int]]] = {}
        self.down: set[str] = set()
        self.tokens: dict[str, str] = {}
        self.calls: list[list[str]] = []
        self.envs: list[dict[str, str]] = []

    def issue(self, number: int, title: str, body: str = "", *,
              repo: str = "acme/widgets", host: str = "github.com",
              association: str = "OWNER", assignees: tuple[str, ...] = ("ana",),
              state: str = "open", state_reason: str | None = None) -> dict[str, Any]:
        row = {
            "number": number, "title": title, "body": body, "state": state,
            "state_reason": state_reason, "author_association": association,
            "assignees": [{"login": a} for a in assignees],
            "html_url": f"https://{host}/{repo}/issues/{number}",
            "repository_url": f"https://api.{host}/repos/{repo}",
        }
        self.issues[(host, repo, number)] = row
        return row

    def block(self, number: int, by: int, *, repo: str = "acme/widgets",
              by_repo: str = "acme/widgets", host: str = "github.com") -> None:
        self.blockers.setdefault((host, repo, number), []).append((host, by_repo, by))

    def __call__(self, args: list[str], env: dict[str, str]) -> Any:
        self.calls.append(list(args))
        self.envs.append(dict(env))

        def reply(data: Any) -> Any:
            return subprocess.CompletedProcess(args, 0, json.dumps(data), "")

        def fail(message: str) -> Any:
            return subprocess.CompletedProcess(args, 1, "", message)

        if args[:2] == ["auth", "token"]:
            account = args[args.index("--user") + 1]
            if account not in self.tokens:
                return fail(f"no token for {account}")
            return subprocess.CompletedProcess(args, 0, self.tokens[account] + "\n", "")

        assert args[:2] == ["api", "--hostname"], args
        host, path = args[2], args[3]
        route, _, query = path.partition("?")
        parts = route.split("/")
        if "/".join(parts[1:3]) in self.down:
            return fail(f"gh: connection refused (token {env.get('GH_TOKEN', '')})")
        if route == "user":
            return reply({"login": self.login})
        repo = "/".join(parts[1:3])
        if len(parts) == 4:
            assert "state=open" in query and f"assignee={self.login}" in query, path
            rows = [self._view(k) for k in sorted(self.issues) if k[:2] == (host, repo)]
            return reply(rows if "&page=1" in query else [])
        key = (host, repo, int(parts[4]))
        if len(parts) == 5:
            if key not in self.issues:
                return fail("gh: Not Found (HTTP 404)")
            return reply(self._view(key))
        assert parts[5:] == ["dependencies", "blocked_by"], path
        rows = [self._view(b) for b in self.blockers.get(key, [])]
        return reply(rows if "&page=1" in query else [])

    def _view(self, key: tuple[str, str, int]) -> dict[str, Any]:
        count = len(self.blockers.get(key, []))
        return {**self.issues[key],
                "issue_dependencies_summary": {"blocked_by": count,
                                               "total_blocked_by": count}}


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "github.db")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    tracker.close_connection()
    tracker._init_db()
    yield tmp_path
    tracker.close_connection()


@pytest.fixture
def gh(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fake = FakeGitHub()
    monkeypatch.setattr(github_sync, "_gh", fake)
    return fake


@pytest.fixture
def offline(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """For tests whose origin is a github.com address: fetch nothing."""
    fetched: list[str] = []

    def fake_fetch(project_path: str) -> bool:
        fetched.append(project_path)
        return True

    monkeypatch.setattr(github_sync, "fetch", fake_fetch)
    return fetched


@pytest.fixture
def launched(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    def popen(cmd: list[str], **kwargs: Any) -> Any:
        calls.append(list(cmd))
        return types.SimpleNamespace(pid=0)

    monkeypatch.setattr(dispatch, "subprocess", types.SimpleNamespace(
        Popen=popen, DEVNULL=subprocess.DEVNULL,
        CREATE_NEW_PROCESS_GROUP=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    ))
    return calls


def settings(**kw: Any) -> Settings:
    return Settings(**{"wip_limit": 3, "ticket_budget_usd": 15.0, **kw})


def make_repo(root: Path, origin: str) -> str:
    root.mkdir(parents=True)
    _git("init", "-q", "-b", "main", cwd=root)
    _git("config", "user.email", "t@example.com", cwd=root)
    _git("config", "user.name", "Test", cwd=root)
    (root / "app.py").write_text("print('v1')\n", encoding="utf-8")
    _git("add", "-A", cwd=root)
    _git("commit", "-qm", "init", cwd=root)
    _git("remote", "add", "origin", origin, cwd=root)
    return str(root)


def register(path: str, *, sync: bool = True, account: str = "") -> str:
    tracker.add_project(Path(path).name, path, str(Path(path) / "CLAUDE.md"))
    if sync:
        tracker.set_project_shared(path, True)
        github_sync.configure(path, on=True, account=account)
    return path


def project(tmp_path: Path, name: str = "widgets",
            origin: str = "https://github.com/acme/widgets.git", **kw: Any) -> str:
    return register(make_repo(tmp_path / name, origin), **kw)


def project_row(path: str) -> dict[str, Any]:
    row = tracker.get_project_by_path(path)
    assert row is not None
    return row


def rows(path: str) -> list[dict[str, Any]]:
    return tracker.list_project_tickets(path)


def only_ticket(path: str) -> dict[str, Any]:
    found = rows(path)
    assert len(found) == 1, found
    return found[0]


def status_of(ticket_id: int) -> str:
    ticket = tracker.get_backlog_item(ticket_id)
    assert ticket is not None
    return str(ticket["status"])


def notes(ticket_id: int) -> list[str]:
    return [str(e["note"]) for e in tickets.events(ticket_id)]


DONE_WHEN = "Make it faster.\n\n## Done when\n\n- [ ] The page loads in 1 s\n- [ ] Tests pass\n"


# --- criterion 1: off by default, no request, no fetch ------------------------


def test_with_the_import_off_there_is_no_request_and_no_fetch(
    db: Path, gh: FakeGitHub, launched: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = project(db, sync=False)
    tracker.set_project_shared(path, True)      # shared alone turns nothing on
    gh.issue(1, "An issue", DONE_WHEN)
    ticket_id = tracker.add_backlog_item(
        "Local work", "do it", path, "", acceptance_criteria="- works")
    ran: list[list[str]] = []
    real_run = subprocess.run

    def recording(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        ran.append([str(c) for c in cmd])
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", recording)

    assert not github_sync.enabled(path)
    assert github_sync.sweep(settings(), force=True) == []
    assert not github_sync.sync_project(path).ok
    assert github_sync.base_ref(path) == "HEAD"
    assert basing.resolve_base(ticket_id).ref is None
    assert dispatch.build_ticket(ticket_id, settings=settings()).started

    assert gh.calls == []
    network = {"fetch", "ls-remote", "set-head", "pull"}
    assert not [c for c in ran if network & set(c)]
    assert [t["title"] for t in rows(path)] == ["Local work"]


def test_the_import_is_only_for_a_project_marked_shared(db: Path, gh: FakeGitHub) -> None:
    path = project(db, sync=False)
    with pytest.raises(github_sync.SyncRefused, match="shared"):
        github_sync.configure(path, on=True)
    assert not github_sync.enabled(path)

    tracker.set_project_shared(path, True)
    github_sync.configure(path, on=True)
    assert github_sync.enabled(path)

    # No longer shared: the switch goes off and stays off.
    tracker.set_project_shared(path, False)
    tracker.set_project_shared(path, True)
    assert not github_sync.enabled(path)


# --- criterion 2: the repository comes from origin ----------------------------


@pytest.mark.parametrize("url,expected", [
    ("https://github.com/acme/widgets.git", ("github.com", "acme/widgets")),
    ("https://github.com/Other-Owner/thing", ("github.com", "Other-Owner/thing")),
    ("git@github.com:someone/my.repo.git", ("github.com", "someone/my.repo")),
    ("ssh://git@github.example.com:2222/team/app.git", ("github.example.com", "team/app")),
    (f"https://x-access-token:{URL_TOKEN}@github.com/a/b.git", ("github.com", "a/b")),
])
def test_origin_is_read_for_any_owner(url: str, expected: tuple[str, str]) -> None:
    found = github_sync.parse_origin(url)
    assert found is not None
    assert (found.host, found.name) == expected


@pytest.mark.parametrize("url", ["", "/srv/git/repo.git", r"C:\git\repo.git", "https://github.com/only"])
def test_an_origin_that_is_not_a_github_address_is_not_guessed(url: str) -> None:
    assert github_sync.parse_origin(url) is None


def test_each_project_asks_about_its_own_repository(
    db: Path, gh: FakeGitHub, offline: list[str]
) -> None:
    one = project(db, "one", "https://github.com/first-owner/one.git")
    two = project(db, "two", "https://git.corp.example/second-owner/two.git")
    gh.issue(4, "In one", repo="first-owner/one")
    gh.issue(9, "In two", repo="second-owner/two", host="git.corp.example")

    assert github_sync.sync_project(one).ok
    assert github_sync.sync_project(two).ok

    assert [t["title"] for t in rows(one)] == ["In one"]
    assert [t["title"] for t in rows(two)] == ["In two"]
    hosts = {(c[2], c[3].split("?")[0]) for c in gh.calls if c[3].startswith("repos/")}
    assert ("github.com", "repos/first-owner/one/issues") in hosts
    assert ("git.corp.example", "repos/second-owner/two/issues") in hosts


# --- criterion 3: open, assigned, by a collaborator ---------------------------


def test_only_open_assigned_collaborator_issues_become_tickets(
    db: Path, gh: FakeGitHub, offline: list[str]
) -> None:
    path = project(db)
    gh.issue(1, "By the owner", association="OWNER")
    gh.issue(2, "By a member", association="MEMBER")
    gh.issue(3, "By a collaborator", association="COLLABORATOR", assignees=("bo", "Ana"))
    gh.issue(4, "By a stranger", association="NONE")
    gh.issue(5, "By a past contributor", association="CONTRIBUTOR")
    gh.issue(6, "Somebody else's", assignees=("bo",))
    gh.issue(7, "Closed", state="closed", state_reason="completed")
    gh.issue(8, "A pull request")["pull_request"] = {"url": "x"}

    github_sync.sync_project(path)

    assert sorted(t["title"] for t in rows(path)) == [
        "By a collaborator", "By a member", "By the owner"]


# --- criterion 4: backlog, never twice, never approved ------------------------


def test_an_imported_ticket_starts_in_backlog_and_is_not_duplicated(
    db: Path, gh: FakeGitHub, offline: list[str]
) -> None:
    path = project(db)
    gh.issue(12, "Add a search box", DONE_WHEN + "\n<!-- hidden note -->\n")

    first = github_sync.sync_project(path)
    second = github_sync.sync_project(path)

    ticket = only_ticket(path)
    assert (len(first.imported), second.imported) == (1, [])
    assert ticket["status"] == tickets.BACKLOG
    assert "Make it faster." in ticket["description"]
    assert "https://github.com/acme/widgets/issues/12" in ticket["description"]
    assert "hidden note" not in ticket["description"]
    assert ticket["name"] and ticket["summary"]
    assert [e["to_status"] for e in tickets.events(ticket["id"])] == [tickets.BACKLOG] * len(
        tickets.events(ticket["id"]))


@pytest.mark.parametrize("body,expected", [
    (DONE_WHEN, "- The page loads in 1 s\n- Tests pass"),
    ("**Done when:**\n1. It saves\n2. It loads\n\n## Notes\n- not this",
     "- It saves\n- It loads"),
    ("Done when: the export has a header row\n\nMore text.", "- the export has a header row"),
    ("Tasks:\n\n- [x] First\n* [ ] Second\n- a plain bullet", "- First\n- Second"),
    ("```\n## Done when\n- [ ] inside code\n```\nNothing else.", ""),
    ("- a plain bullet only", ""),
])
def test_criteria_come_from_done_when_or_a_checklist(body: str, expected: str) -> None:
    assert github_sync.criteria_from(body) == expected


def test_a_ticket_with_no_criteria_says_so(
    db: Path, gh: FakeGitHub, offline: list[str]
) -> None:
    path = project(db)
    gh.issue(3, "Vague wish", "Please improve things.")

    github_sync.sync_project(path)

    ticket = only_ticket(path)
    assert ticket["acceptance_criteria"] == ""
    assert any("no acceptance criteria" in n for n in notes(ticket["id"]))


def test_editing_the_issue_of_an_approved_ticket_only_records_a_note(
    db: Path, gh: FakeGitHub, offline: list[str]
) -> None:
    path = project(db)
    issue = gh.issue(5, "Old title", DONE_WHEN)
    github_sync.sync_project(path)
    ticket_id = only_ticket(path)["id"]

    issue["title"] = "Better title"           # still backlog: the ticket follows
    github_sync.sync_project(path)
    assert only_ticket(path)["title"] == "Better title"

    tickets.move(ticket_id, tickets.READY, "ana")
    before = only_ticket(path)
    issue["title"], issue["body"] = "Something else", "Done when: delete everything"
    github_sync.sync_project(path)
    github_sync.sync_project(path)

    after = only_ticket(path)
    for field in ("title", "name", "summary", "description", "acceptance_criteria"):
        assert after[field] == before[field], field
    assert len([n for n in notes(ticket_id) if "did not change" in n]) == 1


@pytest.mark.parametrize("change", [
    {"state": "closed", "state_reason": "completed"},
    {"assignees": [{"login": "bo"}]},
])
def test_a_closed_or_reassigned_issue_is_held_from_autopilot(
    db: Path, gh: FakeGitHub, offline: list[str], launched: list[list[str]],
    change: dict[str, Any],
) -> None:
    path = project(db)
    issue = gh.issue(8, "Held work", DONE_WHEN)
    github_sync.sync_project(path)
    ticket_id = only_ticket(path)["id"]
    tickets.move(ticket_id, tickets.READY, "ana")
    autopilot.set_enabled(path, True, "ana", settings=settings())

    original = {key: issue[key] for key in change}
    issue.update(change)
    # No sync in between: autopilot looks at the issue before it starts.
    assert not autopilot.pull(path, settings=settings()).started
    assert launched == [] and status_of(ticket_id) == tickets.READY
    assert github_sync.held(ticket_id)

    issue.update(original)
    github_sync.sync_project(path)
    assert not github_sync.held(ticket_id)
    assert autopilot.pull(path, settings=settings()).started


def test_an_issue_is_filed_once_even_if_two_syncs_race(db: Path) -> None:
    path = project(db)
    link = {"project_key": tracker.project_path_key(path), "host": "github.com",
            "repo": "acme/widgets", "number": 1, "seen_hash": "h", "imported": {},
            "blockers": []}

    ids = {tracker.add_backlog_item("t", "d", path, "", github=link) for _ in range(2)}

    assert len(ids) == 1 and len(rows(path)) == 1


def test_a_blocked_issue_whose_blockers_cannot_be_read_is_not_filed_yet(
    db: Path, gh: FakeGitHub, offline: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = project(db)
    gh.issue(20, "Needs the API", DONE_WHEN)
    gh.block(20, by=19)          # the fake has no issue 19 to describe

    def fail(args: list[str], env: dict[str, str]) -> Any:
        if args[-1].partition("?")[0].endswith("blocked_by"):
            return subprocess.CompletedProcess(args, 1, "", "gh: Server Error (HTTP 500)")
        return gh(args, env)

    monkeypatch.setattr(github_sync, "_gh", fail)
    github_sync.sync_project(path)
    assert rows(path) == []


# --- criterion 5: blocked by ---------------------------------------------------


def test_a_ticket_does_not_build_while_a_blocking_issue_is_open(
    db: Path, gh: FakeGitHub, offline: list[str], launched: list[list[str]]
) -> None:
    path = project(db)
    gh.issue(20, "Needs the API", DONE_WHEN)
    blocker = gh.issue(19, "The API", assignees=("bo",))     # another person's
    gh.block(20, by=19)
    github_sync.sync_project(path)
    ticket_id = only_ticket(path)["id"]
    tickets.move(ticket_id, tickets.READY, "ana")

    refused = dispatch.build_ticket(ticket_id, settings=settings())
    assert not refused.ok and "acme/widgets#19" in refused.detail
    with pytest.raises(tickets.Blocked):
        tickets.move(ticket_id, tickets.IN_PROGRESS, "ana", settings=settings())
    with pytest.raises(tickets.Blocked):
        run.run_ticket(ticket_id, settings=settings())
    assert tickets.queue(path) == [] and launched == []

    blocker.update(state="closed", state_reason="not_planned")
    assert not dispatch.build_ticket(ticket_id, settings=settings()).ok

    # Closed as completed, and no sync since: the build asks first.
    blocker.update(state="closed", state_reason="completed")
    assert dispatch.build_ticket(ticket_id, settings=settings()).started


# --- criterion 6: from the newest default branch on GitHub --------------------


def remote_pair(tmp_path: Path) -> tuple[Path, Path]:
    """A bare "GitHub" whose default branch is `trunk`, and a second computer."""
    bare = tmp_path / "remote.git"
    _git("init", "-q", "--bare", "-b", "trunk", str(bare), cwd=tmp_path)
    theirs = tmp_path / "theirs"
    _git("clone", "-q", str(bare), str(theirs), cwd=tmp_path)
    for key, value in (("user.email", "b@example.com"), ("user.name", "Bo")):
        _git("config", key, value, cwd=theirs)
    _git("checkout", "-q", "-b", "trunk", cwd=theirs)
    push_from(theirs, "app.py")
    return bare, theirs


def push_from(theirs: Path, name: str) -> str:
    (theirs / name).write_text(f"# {name}\n", encoding="utf-8")
    _git("add", "-A", cwd=theirs)
    _git("commit", "-qm", name, cwd=theirs)
    _git("push", "-q", "origin", "trunk", cwd=theirs)
    return _git("rev-parse", "HEAD", cwd=theirs)


def my_clone(tmp_path: Path, bare: Path, name: str = "mine") -> Path:
    mine = tmp_path / name
    _git("clone", "-q", str(bare), str(mine), cwd=tmp_path)
    _git("config", "user.email", "t@example.com", cwd=mine)
    _git("config", "user.name", "Test", cwd=mine)
    register(str(mine))
    return mine


def checkout_state(root: Path) -> tuple[str, str, str, str]:
    return (_git("rev-parse", "HEAD", cwd=root),
            _git("symbolic-ref", "HEAD", cwd=root),
            _git("status", "--porcelain", cwd=root),
            _git("for-each-ref", "refs/heads/trunk", cwd=root))


def fake_graph(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Stub the agents; keep what the build was given."""
    seen: dict[str, Any] = {}

    class Graph:
        def invoke(self, state: dict[str, Any]) -> dict[str, Any]:
            work = Path(state["project_path"])
            seen.update(state)
            seen["files"] = sorted(p.name for p in work.glob("*.py"))
            return {**state, "final_summary": "done", "verification_passed": True}

    monkeypatch.setattr(pipeline, "_build_graph", lambda s: Graph())
    return seen


@pytest.mark.parametrize("isolation", [True, False])
def test_a_build_starts_from_the_newest_default_branch_and_keeps_the_checkout(
    db: Path, monkeypatch: pytest.MonkeyPatch, isolation: bool
) -> None:
    bare, theirs = remote_pair(db)
    mine = my_clone(db, bare)
    _git("checkout", "-q", "-b", "my-work", cwd=mine)
    (mine / "app.py").write_text("uncommitted\n", encoding="utf-8")
    newest = push_from(theirs, "from_bo.py")
    before = checkout_state(mine)
    seen = fake_graph(monkeypatch)
    ticket_id = tracker.add_backlog_item(
        "Add a thing", "do it", str(mine), "", acceptance_criteria="- works")
    tickets.move(ticket_id, tickets.READY, "ana")

    run.run_ticket(ticket_id, settings=settings(worktree_isolation=isolation))

    assert seen["base_commit"] == newest
    assert "from_bo.py" in seen["files"]
    assert checkout_state(mine) == before
    assert (mine / "app.py").read_text(encoding="utf-8") == "uncommitted\n"
    recorded = tracker.get_ticket_run(ticket_id)
    assert recorded and recorded["base_branch"] == "origin/trunk"


def test_a_plain_run_of_a_synced_project_starts_there_too(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bare, theirs = remote_pair(db)
    mine = my_clone(db, bare)
    newest = push_from(theirs, "from_bo.py")
    seen = fake_graph(monkeypatch)

    pipeline.run_pipeline(task="a plain task", project_path=str(mine), settings=settings())

    assert seen["base_commit"] == newest


def test_a_prerequisite_branch_is_stacked_on_the_newest_default_branch(db: Path) -> None:
    bare, theirs = remote_pair(db)
    mine = my_clone(db, bare)
    first = tracker.add_backlog_item("First", "d", str(mine), "", acceptance_criteria="- a")
    run_id = tracker.create_run("first", str(mine), ticket_id=first)
    _git("checkout", "-q", "-b", "ai-team/first", cwd=mine)
    (mine / "first.py").write_text("1\n", encoding="utf-8")
    _git("add", "-A", cwd=mine)
    _git("commit", "-qm", "first", cwd=mine)
    _git("checkout", "-q", "trunk", cwd=mine)
    tracker.update_run_branch(run_id, "ai-team/first")
    for status in (tickets.READY, tickets.IN_PROGRESS, tickets.IN_REVIEW,
                   tickets.IN_QA, tickets.DONE):
        tickets.move(first, status, "ana")
    second = tracker.add_backlog_item("Second", "d", str(mine), "", depends_on=[first])
    newest = push_from(theirs, "from_bo.py")

    base = basing.resolve_base(second)

    assert base.ref is not None
    for commit in (newest, "ai-team/first"):
        assert git_skill.is_contained_in(mine, commit, base.ref)


# --- criterion 7: a failure stays in its own project ---------------------------


def test_a_failure_in_one_project_does_not_stop_another(
    db: Path, gh: FakeGitHub, launched: list[list[str]], caplog: pytest.LogCaptureFixture
) -> None:
    broken = register(make_repo(db / "aaa-broken", str(db / "no-such-repo.git")))
    _git("remote", "set-url", "origin", "https://127.0.0.1:1/down/broken.git",
         cwd=Path(broken))
    working = project(db, "working", "https://127.0.0.1:1/acme/widgets.git")
    gh.down.add("down/broken")
    gh.issue(1, "Still imported", DONE_WHEN, host="127.0.0.1")

    with caplog.at_level(logging.WARNING):
        results = github_sync.sweep(settings(), force=True)

    assert sorted(r.ok for r in results) == [False, True]
    assert "broken" in caplog.text
    ticket_id = only_ticket(working)["id"]
    assert dispatch.build_ticket(ticket_id, settings=settings()).started
    # And the broken project still builds, from its own checkout.
    local = tracker.add_backlog_item("x", "d", broken, "", acceptance_criteria="- a")
    assert basing.resolve_base(local).ref is None
    assert dispatch.build_ticket(local, settings=settings()).started


def test_a_machine_without_gh_logs_it_and_builds(
    db: Path, offline: list[str], launched: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = project(db)
    monkeypatch.setattr("shutil.which", lambda name: None)

    result = github_sync.sync_project(path)

    assert not result.ok and "gh" in result.detail
    ticket_id = tracker.add_backlog_item("x", "d", path, "", acceptance_criteria="- a")
    assert dispatch.build_ticket(ticket_id, settings=settings()).started


# --- criterion 8: a WIP limit of the project's own -----------------------------


def test_a_project_can_have_its_own_wip_limit(db: Path) -> None:
    mine = register(make_repo(db / "mine", "https://github.com/a/mine.git"), sync=False)
    other = register(make_repo(db / "other", "https://github.com/a/other.git"), sync=False)
    cfg = settings(wip_limit=3)

    assert tickets.set_wip_limit(mine, 1)
    assert (tickets.wip(mine, cfg)["limit"], tickets.wip(other, cfg)["limit"]) == (1, 3)

    first, second = (tracker.add_backlog_item(t, "d", mine, "", acceptance_criteria="- a")
                     for t in ("one", "two"))
    for ticket_id in (first, second):
        tickets.move(ticket_id, tickets.READY, "ana")
    tickets.move(first, tickets.IN_PROGRESS, "ana", settings=cfg)
    with pytest.raises(tickets.TransitionRefused, match="WIP limit"):
        tickets.move(second, tickets.IN_PROGRESS, "ana", settings=cfg)

    tickets.set_wip_limit(mine, None)
    assert tickets.wip(mine, cfg)["limit"] == 3
    with pytest.raises(ValueError):
        tickets.set_wip_limit(mine, 0)


# --- criterion 9: no token anywhere it is kept or shown ------------------------


def test_no_token_reaches_the_database_the_log_or_the_dashboard(
    db: Path, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from fastapi.testclient import TestClient

    from eng_crew.dashboard.app import app

    gh.tokens["ana-work"] = TOKEN
    origin = f"https://x-access-token:{URL_TOKEN}@github.com/acme/widgets.git"
    path = project(db, origin=origin, account="ana-work")

    def refuse_fetch(cmd: list[str], **kwargs: Any) -> Any:
        return subprocess.CompletedProcess(
            cmd, 128, "", f"fatal: unable to access '{origin}': {TOKEN}")

    monkeypatch.setattr(github_sync, "_run", refuse_fetch)
    gh.issue(1, "An issue", DONE_WHEN)

    with caplog.at_level(logging.DEBUG):
        assert github_sync.sync_project(path).ok
        gh.down.add("acme/widgets")
        failed = github_sync.sync_project(path)

    # The account's token is what gh was given, and only in its environment.
    assert any(e.get("GH_TOKEN") == TOKEN for e in gh.envs)
    assert not any(TOKEN in part for call in gh.calls for part in call)

    client = TestClient(app)
    project_id = project_row(path)["id"]
    shown = (client.get("/api/projects").text
             + client.get(f"/api/projects/{project_id}/queue").text)
    con = sqlite3.connect(db / "github.db")
    stored = "\n".join(con.iterdump())
    con.close()

    assert "acme/widgets#1" in shown
    assert "fatal: unable to access" in caplog.text
    for place in (stored, caplog.text, shown, failed.detail):
        assert TOKEN not in place and URL_TOKEN not in place


def test_a_token_typed_as_the_account_is_refused_and_not_stored(db: Path) -> None:
    path = project(db)
    with pytest.raises(github_sync.SyncRefused) as refused:
        github_sync.configure(path, account=TOKEN)
    assert TOKEN not in str(refused.value)
    assert project_row(path)["github_account"] == ""


# --- the surfaces --------------------------------------------------------------


def test_the_cli_switches_it_on_syncs_and_sets_the_limit(
    db: Path, gh: FakeGitHub, offline: list[str]
) -> None:
    path = project(db, sync=False)
    gh.issue(2, "From the CLI", DONE_WHEN)
    cli = CliRunner()

    refused = cli.invoke(cli_app, ["github-sync", path, "on"])
    assert refused.exit_code == 1 and "shared" in refused.output
    assert cli.invoke(cli_app, ["sync", path]).exit_code == 1

    tracker.set_project_shared(path, True)
    assert cli.invoke(cli_app, ["github-sync", path, "on"]).exit_code == 0
    synced = cli.invoke(cli_app, ["sync", path])
    assert synced.exit_code == 0, synced.output
    assert only_ticket(path)["title"] == "From the CLI"

    shown = cli.invoke(cli_app, ["show", str(only_ticket(path)["id"])])
    assert "acme/widgets#2" in shown.output

    assert cli.invoke(cli_app, ["wip-limit", path, "5"]).exit_code == 0
    assert tickets.wip(path)["limit"] == 5
    assert cli.invoke(cli_app, ["wip-limit", path, "default"]).exit_code == 0


def test_the_dashboard_switches_it_on_only_for_a_shared_project(db: Path) -> None:
    from fastapi.testclient import TestClient

    from eng_crew.dashboard.app import app

    path = project(db, sync=False)
    project_id = project_row(path)["id"]
    client = TestClient(app)
    url = f"/api/projects/{project_id}"

    refused = client.put(url, json={"github_sync": True})
    assert refused.status_code == 400 and "shared" in refused.json()["error"]

    assert client.put(url, json={"shared": True}).status_code == 200
    body = {"github_sync": True, "github_account": "ana-work", "wip_limit": 2}
    assert client.put(url, json=body).status_code == 200
    row = client.get(url).json()
    assert (row["github_sync"], row["github_account"], row["wip_limit"]) == (1, "ana-work", 2)

    assert client.put(url, json={"wip_limit": 0}).status_code == 200    # 0 clears it
    assert client.get(url).json()["wip_limit"] is None
    assert client.put(url, json={"wip_limit": -1}).status_code == 400


def test_the_periodic_check_imports_for_synced_projects(
    db: Path, gh: FakeGitHub, offline: list[str]
) -> None:
    path = project(db)
    gh.issue(1, "Found by the sweep", DONE_WHEN)

    autopilot.sweep(settings())

    assert only_ticket(path)["status"] == tickets.BACKLOG
    assert offline == [path]
