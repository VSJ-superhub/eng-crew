"""A finished ticket gets one GitHub pull request in the projects that opt in.

GitHub is a fake that answers the `gh` calls; git is real, against a local bare
repository, so what was pushed (and what was not) is checked and not assumed.
The `origin` address is a github.com one that git rewrites to the bare repo.
"""
from __future__ import annotations

import json
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import repo_templates
from typer.testing import CliRunner

from eng_crew import (
    config,
    git_skill,
    github_sync,
    hooks,
    notify,
    pipeline,
    pull_requests,
    review,
    shipping,
    tickets,
    tracker,
)
from eng_crew.cli import app as cli_app
from eng_crew.config import Settings

ORIGIN = "https://github.com/acme/widgets.git"
CRITERIA = "- The page loads in 1 s\n- Fixes #999 is mentioned by @someone"
AGENT_PROMPT = "SECRET AGENT PROMPT: rewrite the loader in the hidden way"


def _git(*args: str, cwd: Path) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    assert done.returncode == 0, f"git {args}: {done.stderr}"
    return done.stdout.strip()


class FakeGitHub:
    """Answers the `gh api` calls about pull requests."""

    def __init__(self) -> None:
        self.pulls: list[dict[str, Any]] = []
        self.calls: list[list[str]] = []
        self.fail_create = ""

    def __call__(self, args: list[str], env: dict[str, str]) -> Any:
        self.calls.append(list(args))

        def reply(data: Any) -> Any:
            return subprocess.CompletedProcess(args, 0, json.dumps(data), "")

        def fail(message: str) -> Any:
            return subprocess.CompletedProcess(args, 1, "", message)

        assert args[:3] == ["api", "--hostname", "github.com"], args
        if args[3] == "user":
            return reply({"login": "ana"})
        if "--method" in args:
            assert args[args.index("--method") + 1] == "POST", args
            assert args[args.index("--method") + 2] == "repos/acme/widgets/pulls", args
            if self.fail_create:
                return fail(self.fail_create)
            data = json.loads(Path(args[args.index("--input") + 1]).read_text("utf-8"))
            number = 100 + len(self.pulls)
            pull = {**data, "number": number, "state": "open", "merged_at": None,
                    "html_url": f"https://github.com/acme/widgets/pull/{number}"}
            self.pulls.append(pull)
            return reply(pull)
        route, _, query = args[3].partition("?")
        if route == "repos/acme/widgets/pulls":
            head = dict(p.split("=", 1) for p in query.split("&"))["head"]
            owner, _, branch = head.partition(":")
            assert owner == "acme"
            return reply([p for p in self.pulls if p["head"] == branch])
        number = int(route.rsplit("/", 1)[1])
        return reply(next(p for p in self.pulls if p["number"] == number))


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "pulls.db")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    tracker.close_connection()
    tracker._init_db()
    notify.forget_posted()
    yield tmp_path
    pull_requests.wait(30)
    tracker.close_connection()


@pytest.fixture
def gh(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fake = FakeGitHub()
    monkeypatch.setattr(github_sync, "_gh", fake)
    return fake


@pytest.fixture(autouse=True)
def github_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    """`git remote get-url` expands `insteadOf`: show eng-crew the real address."""
    real = github_sync._git

    def ask(path: str, *args: str) -> str:
        if args[:2] == ("remote", "get-url"):
            return ORIGIN
        return real(path, *args)

    monkeypatch.setattr(github_sync, "_git", ask)


@pytest.fixture
def pushes(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Every `git push` eng-crew runs. It still runs, against the bare repo."""
    seen: list[list[str]] = []
    real = github_sync._run

    def record(cmd: list[str], **kwargs: Any) -> Any:
        if "push" in cmd:
            seen.append(list(cmd))
        return real(cmd, **kwargs)

    monkeypatch.setattr(github_sync, "_run", record)
    return seen


def project(tmp_path: Path, *, auto_pr: bool = True) -> str:
    """A shared, synced project whose github.com origin is a local bare repo."""
    repo_templates.copy("pull-requests", _build_project, tmp_path)
    root = tmp_path / "widgets"
    path = str(root)
    tracker.add_project("widgets", path, str(root / "CLAUDE.md"))
    tracker.set_project_shared(path, True)
    github_sync.configure(path, on=True)
    if auto_pr:
        pull_requests.configure(path, on=True)
    return path


def _build_project(tmp_path: Path) -> None:
    """The repositories of :func:`project`, built once."""
    bare = tmp_path / "origin.git"
    _git("init", "-q", "--bare", "-b", "main", str(bare), cwd=tmp_path)
    root = tmp_path / "widgets"
    root.mkdir()
    _git("init", "-q", "-b", "main", cwd=root)
    _git("config", "user.email", "t@example.com", cwd=root)
    _git("config", "user.name", "Test", cwd=root)
    _git("config", f"url.{bare.as_posix()}.insteadOf", ORIGIN, cwd=root)
    (root / "app.py").write_text("print('v1')\n", encoding="utf-8")
    _git("add", "-A", cwd=root)
    _git("commit", "-qm", "init", cwd=root)
    _git("remote", "add", "origin", ORIGIN, cwd=root)
    _git("push", "-q", "origin", "main", cwd=root)
    _git("fetch", "-q", "origin", cwd=root)


def bare_refs(tmp_path: Path) -> dict[str, str]:
    out = _git("for-each-ref", "--format=%(refname) %(objectname)",
               cwd=tmp_path / "origin.git")
    return dict(line.split() for line in out.splitlines())


def build(path: str, *, filename: str = "loader.py", name: str = "Load the page faster",
          base: str = "origin/main", gate: str = "completed",
          depends_on: list[int] | None = None, issue: int | None = 7,
          content: str = "FAST = True\n",
          before_run: Any = None) -> tuple[int, int]:
    """A ticket in review whose run left one commit on its own branch."""
    github = None
    if issue is not None:
        github = {"project_key": tracker.project_path_key(path), "host": "github.com",
                  "repo": "acme/widgets", "number": issue, "seen_hash": "",
                  "imported": {}, "blockers": []}
    ticket_id = tracker.add_backlog_item(
        name, AGENT_PROMPT, path, "", acceptance_criteria=CRITERIA,
        name=name, summary="The page opens sooner.", github=github,
    )
    if depends_on:
        tickets.set_dependencies(ticket_id, depends_on)
    tickets.move(ticket_id, tickets.READY, "ana")
    tickets.move(ticket_id, tickets.IN_PROGRESS, "ana", settings=Settings(wip_limit=20))
    if before_run:
        before_run(ticket_id)                       # an earlier build of the ticket
    run_id = tracker.create_run(f"{name} {AGENT_PROMPT}", path, ticket_id=ticket_id)
    branch = f"ai-team/{run_id}-{filename.replace('.', '-')}"
    worktree = Path(path).parent / f"wt-{run_id}"
    _git("worktree", "add", "-q", "--no-track", "-b", branch, str(worktree), base,
         cwd=Path(path))
    (worktree / filename).write_text(content, encoding="utf-8", newline="")
    _git("add", "-A", cwd=worktree)
    marker = (tracker.get_run_detail(run_id) or {})["commit_marker"]
    _git("commit", "-qm",
         f"eng-crew: {name} {AGENT_PROMPT}\n\nbuilt in {worktree}\n\n"
         f"Run {run_id} - verified [eng-crew:{marker}].", cwd=worktree)
    tracker.update_run_branch(run_id, branch)
    tracker.update_run_base(run_id, base, "test")
    tracker.finish_run(run_id, status=gate)
    tickets.move(ticket_id, tickets.IN_REVIEW, "ana")
    return ticket_id, run_id


def finish(ticket_id: int, verdict: str = review.APPROVE) -> None:
    """The reviewer's answer, then the moves it makes on an approval."""
    tickets.note(ticket_id, review.REVIEWER_ACTOR, f"review: {verdict} — reasons")
    if verdict == review.APPROVE:
        review._advance(ticket_id, "reasons")
    assert pull_requests.wait(60)


def status_of(ticket_id: int) -> str:
    return str((tracker.get_backlog_item(ticket_id) or {})["status"])


def notes(ticket_id: int) -> list[str]:
    return [str(e["note"]) for e in tickets.events(ticket_id)]


# --- criterion 1: off by default; off never pushes -----------------------------


def test_off_by_default_and_a_project_with_it_off_never_pushes(
    db: Path, gh: FakeGitHub, pushes: list[list[str]]
) -> None:
    path = project(db, auto_pr=False)
    assert not (tracker.get_project_by_path(path) or {}).get("auto_pr")
    before = bare_refs(db)

    ticket_id, _ = build(path)
    finish(ticket_id)

    assert status_of(ticket_id) == tickets.DONE
    with pytest.raises(pull_requests.Refused):
        pull_requests.open_pull_request(ticket_id, "ana")
    assert pushes == [] and gh.pulls == [] and bare_refs(db) == before
    # The import is on, so its "in progress" label may be set. Nothing else is asked.
    github_sync.wait_for_labels()
    assert [c for c in gh.calls
            if c[3] != "user" and not any("/labels" in part for part in c)] == []


def test_the_switch_needs_the_github_sync_and_goes_off_with_it(db: Path) -> None:
    path = project(db)
    assert pull_requests.enabled(path)
    github_sync.configure(path, on=False)
    assert not pull_requests.enabled(path)
    with pytest.raises(pull_requests.Refused):
        pull_requests.configure(path, on=True)
    github_sync.configure(path, on=True)
    assert not pull_requests.enabled(path)      # it does not come back by itself


# --- criterion 2: one pull request, found again --------------------------------


def test_a_done_ticket_gets_one_pull_request_and_a_repeat_finds_it(
    db: Path, gh: FakeGitHub, pushes: list[list[str]]
) -> None:
    path = project(db)
    ticket_id, run_id = build(path)
    finish(ticket_id)

    assert len(gh.pulls) == 1
    url = gh.pulls[0]["html_url"]
    again = pull_requests.open_pull_request(ticket_id, "ana")
    assert (again.url, again.created) == (url, False)
    assert len(gh.pulls) == 1 and len(pushes) == 1

    # The local record lost (a reply that never arrived): GitHub still has it.
    tracker.update_run_pull_request(run_id, pr_url="", pr_number=None)
    found = pull_requests.open_pull_request(ticket_id, "ana")
    assert (found.url, found.created) == (url, False)
    assert len(gh.pulls) == 1


def test_remote_branch_names_carry_the_run_marker(db: Path, gh: FakeGitHub) -> None:
    path = project(db)
    ticket_id, run_id = build(path)
    finish(ticket_id)

    marker = (tracker.get_run_detail(run_id) or {})["commit_marker"]
    head = gh.pulls[0]["head"]
    assert head.startswith("eng-crew/") and head.endswith(marker[:12])


# --- criterion 3: a failed check or requested changes --------------------------


def test_a_request_for_changes_or_a_failed_check_opens_nothing(
    db: Path, gh: FakeGitHub, pushes: list[list[str]]
) -> None:
    path = project(db)
    changes, _ = build(path, filename="a.py", issue=1)
    finish(changes, review.CHANGES_REQUESTED)
    # A person overrules the reviewer: done, but nothing opens by itself.
    review.approve_to_done(changes, "ana")
    assert pull_requests.wait(60)

    failed, _ = build(path, filename="b.py", gate="failed", issue=2)
    tickets.note(failed, review.REVIEWER_ACTOR, "review: approve — fine")
    tickets.move(failed, tickets.IN_QA, "ana")
    tickets.move(failed, tickets.DONE, "ana")
    assert pull_requests.wait(60)

    assert status_of(changes) == status_of(failed) == tickets.DONE
    assert gh.pulls == [] and pushes == []
    with pytest.raises(pull_requests.Refused, match="checks"):
        pull_requests.open_pull_request(failed, "ana")


def test_a_person_can_open_one_after_overruling_the_reviewer(
    db: Path, gh: FakeGitHub
) -> None:
    path = project(db)
    ticket_id, _ = build(path)
    finish(ticket_id, review.CHANGES_REQUESTED)
    review.approve_to_done(ticket_id, "ana")

    with pytest.raises(pull_requests.Refused):
        pull_requests.open_pull_request(ticket_id, "reviewer")    # a robot
    assert pull_requests.open_pull_request(ticket_id, "ana").created
    assert "asked for changes" in gh.pulls[0]["body"]


# --- criterion 4: only the ticket branch, no force, no merge -------------------


def test_only_the_ticket_branch_is_pushed_without_force(
    db: Path, gh: FakeGitHub, pushes: list[list[str]]
) -> None:
    path = project(db)
    before = bare_refs(db)
    ticket_id, _ = build(path)
    finish(ticket_id)

    after = bare_refs(db)
    head = gh.pulls[0]["head"]
    assert gh.pulls[0]["base"] == "main"
    assert after.pop(f"refs/heads/{head}")
    assert after == before                              # main did not move

    (push,) = pushes
    refspec = push[-1]
    assert refspec.endswith(f":refs/heads/{head}") and not refspec.startswith("+")
    assert not any(a.startswith("--force") or a in ("-f", "--mirror", "--all", "--tags")
                   for a in push)
    assert not any("merge" in " ".join(call) for call in gh.calls)


def test_unpushed_commits_of_the_local_main_are_never_published(
    db: Path, gh: FakeGitHub, pushes: list[list[str]]
) -> None:
    path = project(db)
    (Path(path) / "private.txt").write_text("not for GitHub\n", encoding="utf-8")
    _git("add", "-A", cwd=Path(path))
    _git("commit", "-qm", "private work", cwd=Path(path))

    ticket_id, _ = build(path, base="main")
    finish(ticket_id)

    assert pushes == [] and gh.pulls == []
    assert status_of(ticket_id) == tickets.DONE
    assert any("main" in n and n.startswith("pull request:") for n in notes(ticket_id))


# --- criterion 5: an agent still cannot push -----------------------------------


def test_an_agent_session_still_cannot_run_git_push(tmp_path: Path) -> None:
    for command in ("git push origin ai-team/x", "git push", "git -c a=b push"):
        reason = hooks.guard_decision(
            {"tool_name": "Bash", "tool_input": {"command": command}},
            {"work_dir": str(tmp_path), "main_project_path": str(tmp_path)},
        )
        assert reason and "push" in reason, command


# --- criterion 6: the body and the commits -------------------------------------


def test_the_pull_request_closes_its_issue_and_leaks_nothing(
    db: Path, gh: FakeGitHub
) -> None:
    path = project(db)
    other = str(db / "secret-project")
    tracker.add_project("secret-project", other, str(Path(other) / "CLAUDE.md"))
    ticket_id, _ = build(path)
    finish(ticket_id)

    pull = gh.pulls[0]
    body = pull["body"]
    assert "Closes #7" in body
    assert "Load the page faster" in pull["title"]
    assert "The page opens sooner." in body and "The page loads in 1 s" in body
    assert "Tests and build: passed" in body
    assert "different person" in body
    # An issue number or a login in the criteria must not act on GitHub.
    assert "#999" not in body and "@someone" not in body

    log = _git("log", "--format=%B", f"main..{pull['head']}", cwd=db / "origin.git")
    for text in (pull["title"], body, log):
        assert AGENT_PROMPT not in text
        assert str(db) not in text and db.as_posix() not in text
        assert "secret-project" not in text and "$" not in text
    # The line the merged-work check reads is still there.
    assert "[eng-crew:" in log and "[eng-crew:" in body


def test_a_published_run_commits_under_the_ticket_name_only(
    db: Path, gh: FakeGitHub
) -> None:
    path = project(db)
    ticket_id, run_id = build(path)
    task = tickets.task_text(tracker.get_backlog_item(ticket_id) or {})
    (Path(path).parent / f"wt-{run_id}" / "more.py").write_text("x = 1\n", "utf-8")

    pipeline._commit_run_output(
        str(Path(path).parent / f"wt-{run_id}"), task, run_id,
        {"verification_passed": True})
    finish(ticket_id)

    branch = (tracker.get_run_detail(run_id) or {})["git_branch"]
    subject = _git("log", "-1", "--format=%s", branch, cwd=Path(path))
    assert subject == "eng-crew: Load the page faster"


def test_a_change_that_holds_a_local_path_is_not_pushed(
    db: Path, gh: FakeGitHub, pushes: list[list[str]]
) -> None:
    path = project(db)
    ticket_id, _ = build(path, content=f"ROOT = r'{path}'\n")
    finish(ticket_id)

    assert pushes == [] and gh.pulls == []
    assert any("local path" in n for n in notes(ticket_id))


def test_an_unmerged_prerequisite_is_named_in_the_pull_request(
    db: Path, gh: FakeGitHub
) -> None:
    path = project(db)
    first, first_run = build(path, filename="first.py", name="Add the cache", issue=1)
    finish(first)
    branch = (tracker.get_run_detail(first_run) or {})["git_branch"]
    second, _ = build(path, filename="second.py", name="Use the cache", issue=2,
                      base=branch, depends_on=[first])
    finish(second)

    body = gh.pulls[1]["body"]
    assert "Add the cache" in body and gh.pulls[0]["html_url"] in body
    assert "not merged" in body


# --- criterion 7: shipped after a person merges --------------------------------


@pytest.mark.parametrize("how", ["merge", "squash"])
def test_the_ticket_ships_after_a_person_merges(
    db: Path, gh: FakeGitHub, how: str
) -> None:
    path = project(db)
    ticket_id, _ = build(path)
    finish(ticket_id)
    pull = gh.pulls[0]
    shipping.sweep(path, force=True)
    assert status_of(ticket_id) == tickets.DONE            # not before the merge

    person = db / "person"
    _git("clone", "-q", str(db / "origin.git"), str(person), cwd=db)
    _git("config", "user.email", "b@example.com", cwd=person)
    _git("config", "user.name", "Bo", cwd=person)
    if how == "merge":
        _git("merge", "-q", "--no-ff", "-m", "Merge pull request",
             f"origin/{pull['head']}", cwd=person)
    else:   # "pull request title and description"
        _git("merge", "-q", "--squash", f"origin/{pull['head']}", cwd=person)
        _git("commit", "-qm", f"{pull['title']} (#100)\n\n{pull['body']}", cwd=person)
    _git("push", "-q", "origin", "main", cwd=person)
    assert github_sync.fetch(path)

    shipping.sweep(path, force=True)
    assert status_of(ticket_id) == tickets.SHIPPED


# --- criterion 8: a failure keeps the ticket done ------------------------------


def test_a_failed_push_keeps_the_ticket_done_and_says_why(
    db: Path, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = project(db)
    real = github_sync._run

    def refuse(cmd: list[str], **kwargs: Any) -> Any:
        if "push" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "remote: permission denied")
        return real(cmd, **kwargs)

    monkeypatch.setattr(github_sync, "_run", refuse)
    ticket_id, _ = build(path)
    finish(ticket_id)

    assert status_of(ticket_id) == tickets.DONE and gh.pulls == []
    assert any(n.startswith("pull request:") and "permission denied" in n
               for n in notes(ticket_id))


def test_an_api_failure_keeps_the_ticket_done_and_a_retry_opens_it(
    db: Path, gh: FakeGitHub
) -> None:
    path = project(db)
    gh.fail_create = "gh: Validation Failed (HTTP 422)"
    ticket_id, _ = build(path)
    finish(ticket_id)

    assert status_of(ticket_id) == tickets.DONE
    assert any("HTTP 422" in n for n in notes(ticket_id))
    gh.fail_create = ""
    assert pull_requests.open_pull_request(ticket_id, "ana").created


# --- the webhook, a conflict and the surfaces ----------------------------------


def test_one_message_is_posted_with_the_link_and_the_conflict(
    db: Path, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = project(db)
    ticket_id, _ = build(path, filename="app.py", content="print('mine')\n")
    (Path(path) / "app.py").write_text("print('theirs')\n", encoding="utf-8")
    _git("commit", "-qam", "theirs", cwd=Path(path))
    _git("push", "-q", "origin", "main", cwd=Path(path))

    posted: list[str] = []
    monkeypatch.setattr(config.settings, "discord_webhook_url",
                        "https://discord.invalid/api/webhooks/1/abcdefghijk")

    def post(payload: dict[str, Any], settings: Any = None) -> bool:
        posted.append(payload["content"])
        return True

    monkeypatch.setattr(notify, "post", post)
    finish(ticket_id)
    pull_requests.open_pull_request(ticket_id, "ana")

    about = [p for p in posted if "/pull/100" in p]
    assert len(about) == 1 and "conflict" in about[0]
    assert any("conflict" in n for n in notes(ticket_id))


def test_the_cli_and_the_dashboard_open_and_show_it(db: Path, gh: FakeGitHub) -> None:
    from fastapi.testclient import TestClient

    from eng_crew.dashboard.app import app

    path = project(db, auto_pr=False)
    ticket_id, _ = build(path)
    finish(ticket_id)
    cli = CliRunner()
    client = TestClient(app)
    project_id = (tracker.get_project_by_path(path) or {})["id"]

    assert cli.invoke(cli_app, ["pr", str(ticket_id)]).exit_code == 1
    assert client.post(f"/api/tickets/{ticket_id}/pull-request").status_code == 409

    assert cli.invoke(cli_app, ["auto-pr", path, "on"]).exit_code == 0
    assert client.put(f"/api/projects/{project_id}",
                      json={"auto_pr": False}).status_code == 200
    assert client.get(f"/api/projects/{project_id}").json()["auto_pr"] == 0
    assert client.put(f"/api/projects/{project_id}",
                      json={"auto_pr": True}).status_code == 200

    queue = client.get(f"/api/projects/{project_id}/queue").json()
    assert queue["tickets"][0]["can_open_pr"] is True

    reply = client.post(f"/api/tickets/{ticket_id}/pull-request")
    assert reply.status_code == 200, reply.text
    url = gh.pulls[0]["html_url"]
    assert reply.json()["url"] == url

    card = client.get(f"/api/projects/{project_id}/queue").json()["tickets"][0]
    assert card["pull_request"]["url"] == url and card["can_open_pr"] is False

    opened = cli.invoke(cli_app, ["pr", str(ticket_id)])
    assert opened.exit_code == 0 and url in opened.output
    assert url in cli.invoke(cli_app, ["show", str(ticket_id)]).output
    assert len(gh.pulls) == 1
    assert git_skill.branch_exists(path, "main")
