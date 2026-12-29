"""A goal becomes a draft, a person approves it, eng-crew creates the GitHub issues.

GitHub is the import's fake with the write calls added; the planner's one model
call is stubbed.
"""
# ruff: noqa: F811  — fixtures imported from the import's tests are arguments here
from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from test_github_import import (  # noqa: F401  (fixtures)
    FakeGitHub,
    db,
    launched,
    make_repo,
    offline,
    project,
    register,
    rows,
    settings,
    status_of,
)
from typer.testing import CliRunner

from eng_crew import (
    config,
    console,
    dispatch,
    github_publish,
    github_sync,
    mcp_server,
    skill_install,
    tickets,
    tracker,
)
from eng_crew.cli import app as cli_app
from eng_crew.providers.base import LLMResult


class WritableGitHub(FakeGitHub):
    """The import's fake, which also takes writes."""

    def __init__(self) -> None:
        super().__init__()
        self.assignable = ["ana", "bo"]
        self.writes: list[tuple[str, str, Any]] = []
        self.comments: dict[int, list[str]] = {}
        #: (method, path, payload) -> "fail" | "lost" (done, but the reply is lost) | None
        self.fault: Any = None

    def __call__(self, args: list[str], env: dict[str, str]) -> Any:
        if args[:2] == ["api", "--hostname"] and args[3] == "--method":
            return self._write(args, env)
        if args[:2] == ["api", "--hostname"]:
            route, _, query = args[3].partition("?")
            parts = route.split("/")
            if route != "user" and "/".join(parts[1:3]) not in self.down:
                host, repo = args[2], "/".join(parts[1:3])
                if parts[3:] == ["assignees"]:
                    self.calls.append(list(args))
                    found = [{"login": a} for a in self.assignable]
                    return self._reply(args, found if query.endswith("&page=1") else [])
                if parts[3:] == ["issues"] and "state=all" in query:
                    self.calls.append(list(args))
                    found = [self._view(k) for k in sorted(self.issues) if k[:2] == (host, repo)]
                    return self._reply(args, found if query.endswith("&page=1") else [])
        return super().__call__(args, env)

    @staticmethod
    def _reply(args: list[str], data: Any) -> Any:
        return subprocess.CompletedProcess(args, 0, json.dumps(data), "")

    def _view(self, key: tuple[str, str, int]) -> dict[str, Any]:
        row = super()._view(key)
        row.setdefault("id", 1000 + key[2])
        row.setdefault("labels", [])
        return row

    def labels(self, number: int) -> list[str]:
        issue = self.issues[("github.com", "acme/widgets", number)]
        return [label["name"] for label in issue.get("labels", [])]

    def numbers(self) -> list[int]:
        return sorted(key[2] for key in self.issues)

    def body(self, number: int) -> str:
        return str(self.issues[("github.com", "acme/widgets", number)]["body"])

    def blocked_by(self, number: int) -> list[int]:
        return sorted(k[2] for k in
                      self.blockers.get(("github.com", "acme/widgets", number), []))

    def _write(self, args: list[str], env: dict[str, str]) -> Any:
        self.calls.append(list(args))
        self.envs.append(dict(env))
        host, method, path = args[2], args[4], args[5]
        payload = (json.loads(Path(args[args.index("--input") + 1]).read_text(encoding="utf-8"))
                   if "--input" in args else None)
        fault = self.fault(method, path, payload) if self.fault else None
        if fault == "fail":
            return subprocess.CompletedProcess(args, 1, "", "gh: Server Error (HTTP 502)")
        self.writes.append((method, path, payload))
        data = self._apply(host, method, path.split("/"), payload)
        if fault == "lost":
            return subprocess.CompletedProcess(args, 124, "", "timed out after 30s")
        if data is None:
            return subprocess.CompletedProcess(args, 1, "", "gh: Not Found (HTTP 404)")
        return self._reply(args, data)

    def _apply(self, host: str, method: str, parts: list[str], payload: Any) -> Any:
        repo = "/".join(parts[1:3])
        rest = parts[3:]
        if rest == ["labels"]:
            return {"name": payload["name"]}
        if rest == ["issues"]:
            number = max(self.numbers(), default=0) + 1
            self.issue(number, payload["title"], payload["body"], repo=repo, host=host,
                       assignees=tuple(payload.get("assignees") or ()))
            return self._view((host, repo, number))
        key = (host, repo, int(rest[1]))
        issue = self.issues[key]
        if len(rest) == 2 and method == "PATCH":
            if "assignees" in payload:
                payload = {**payload,
                           "assignees": [{"login": a} for a in payload["assignees"]]}
            issue.update(payload)
            return self._view(key)
        if rest[2] == "comments":
            self.comments.setdefault(key[2], []).append(payload["body"])
            return {"id": 1}
        if rest[2] == "labels":
            labels = issue.setdefault("labels", [])
            if method == "POST":
                labels += [{"name": n} for n in payload["labels"]]
                return labels
            name = rest[3].replace("%20", " ")
            if name not in [label["name"] for label in labels]:
                return None
            issue["labels"] = [label for label in labels if label["name"] != name]
            return issue["labels"]
        assert rest[2:4] == ["dependencies", "blocked_by"], parts
        blockers = self.blockers.setdefault(key, [])
        other = int(payload["issue_id"] if method == "POST" else rest[4]) - 1000
        if method == "POST":
            assert (host, repo, other) not in blockers, "added twice"
            blockers.append((host, repo, other))
        else:
            blockers.remove((host, repo, other))
        return {"number": key[2]}


@pytest.fixture
def gh(monkeypatch: pytest.MonkeyPatch) -> WritableGitHub:
    fake = WritableGitHub()
    monkeypatch.setattr(github_sync, "_gh", fake)
    return fake


TASKS: list[dict[str, Any]] = [
    {"title": "Add the export button", "description": "A button on the report page.",
     "done_when": ["The report page shows an export button", "A test covers the button"],
     "area": "Website", "assignee": "ana", "blocked_by": []},
    {"title": "Write the CSV file", "description": "The export writes a CSV file.",
     "done_when": ["The file has a header row"], "area": "Engine", "assignee": "bo",
     "blocked_by": []},
    {"title": "Email the export", "description": "A person can mail the file.",
     "done_when": ["The mail has the file as an attachment"], "area": "Engine",
     "assignee": "ana", "blocked_by": [1, 2]},
]


@pytest.fixture
def planner(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The one model call. ``reply`` is what it answers; ``prompts`` what it read."""
    seen: dict[str, Any] = {"reply": {"tasks": TASKS}, "prompts": [], "kwargs": []}

    def call(provider: str, model: str, prompt: str, **kwargs: Any) -> LLMResult:
        if "GOAL:" in prompt:
            seen["prompts"].append(prompt)
            seen["kwargs"].append(kwargs)
            text = json.dumps(seen["reply"])
        else:                                   # the importer's ticket namer
            text = "{}"
        return LLMResult(text=text, input_tokens=1, output_tokens=1, cost_usd=0.0,
                         model=model, provider=provider)

    monkeypatch.setattr("eng_crew.agents.base.call_llm", call)
    return seen


def draft(path: str) -> dict[str, Any]:
    return github_publish.draft(path, "Let people export reports", actor="ana")


def publish(drafted: dict[str, Any]) -> github_publish.Published:
    return github_publish.publish(
        drafted["id"], github_publish.approval_code(drafted), "ana")


# --- criterion 1: the whole list is shown, and nothing is created before a yes --


def test_no_issue_is_created_before_the_person_approves_the_shown_list(
    db: Path, gh: WritableGitHub, offline: list[str], planner: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = project(db)

    drafted = draft(path)
    shown = github_publish.render_draft(drafted["id"])

    for task in TASKS:
        assert task["title"] in shown and task["description"] in shown
        for item in task["done_when"]:
            assert item in shown
    assert "Website" in shown and "bo" in shown and "blocked by task 1, task 2" in shown
    assert github_publish.approval_code(drafted) in shown
    assert gh.writes == [] and gh.issues == {}
    assert rows(path) == [], "a drafted task is not a buildable local ticket"

    # A changed draft needs a new yes: the old code approves nothing.
    old = github_publish.approval_code(drafted)
    changed = github_publish.edit(drafted["id"], [
        {"id": 1, "title": "Add an export menu"}, {"id": 2}, {"id": 3}])
    assert github_publish.approval_code(changed) != old
    for wrong in (old, "", "yes"):
        with pytest.raises(github_publish.PublishRefused, match="approv"):
            github_publish.publish(drafted["id"], wrong, "ana")
    # No agent of eng-crew's own approves a list.
    with pytest.raises(github_publish.PublishRefused, match="person"):
        github_publish.publish(drafted["id"], github_publish.approval_code(changed), "builder")
    # The command line asks, and no is the answer when there is none.
    result = CliRunner().invoke(cli_app, ["issues", "publish", str(drafted["id"])], input="n\n")
    assert "Add an export menu" in result.output
    assert gh.writes == []

    result = CliRunner().invoke(cli_app, ["issues", "publish", str(drafted["id"])], input="y\n")
    assert result.exit_code == 0, result.output
    assert gh.numbers() == [1, 2, 3]
    assert rows(path) == []


def test_the_draft_is_made_with_no_tools_and_only_real_people(
    db: Path, gh: WritableGitHub, offline: list[str], planner: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config.Settings, "get_agent_config", lambda self, role: {
        "provider": "claude_cli", "model": "claude-sonnet-5-6"})
    path = project(db)
    planner["reply"] = {"tasks": [{**TASKS[0], "assignee": "mallory"}]}

    drafted = draft(path)

    assert drafted["tasks"][0]["assignee"] == ""
    assert "ana" in planner["prompts"][0] and "bo" in planner["prompts"][0]
    assert planner["kwargs"][0]["no_mcp"] and "Read" in planner["kwargs"][0]["disallowed_tools"]
    assert str(Path(path)) not in planner["prompts"][0]
    with pytest.raises(github_publish.PublishRefused, match="mallory"):
        github_publish.edit(drafted["id"], [{"id": 1, "assignee": "mallory"}])


def test_a_person_who_stopped_being_assignable_stops_the_whole_list(
    db: Path, gh: WritableGitHub, offline: list[str], planner: dict[str, Any]
) -> None:
    path = project(db)
    drafted = draft(path)
    gh.assignable = ["ana"]

    with pytest.raises(github_publish.PublishRefused, match="bo"):
        publish(drafted)
    assert gh.writes == []


# --- criterion 2: every issue has a Done when list the import reads --------------


def test_each_created_issue_has_done_when_that_the_import_reads(
    db: Path, gh: WritableGitHub, offline: list[str], planner: dict[str, Any]
) -> None:
    path = project(db)

    result = publish(draft(path))

    assert result.ok and result.created == [1, 2, 3], result.detail
    for number, task in enumerate(TASKS, start=1):
        assert "## Done when" in gh.body(number)
        assert github_sync.criteria_from(gh.body(number)) == "\n".join(
            f"- {item}" for item in task["done_when"])
    assert gh.blocked_by(3) == [1, 2]
    assert [a["login"] for a in gh.issues[("github.com", "acme/widgets", 2)]["assignees"]] == ["bo"]

    github_sync.sync_project(path)
    button = next(t for t in rows(path) if t["title"] == "Add the export button")
    assert button["acceptance_criteria"] == (
        "- The report page shows an export button\n- A test covers the button")
    assert button["area"] == "Website"
    assert "eng-crew:task" not in button["description"]


def test_a_task_with_no_done_when_item_cannot_be_approved(
    db: Path, gh: WritableGitHub, offline: list[str], planner: dict[str, Any]
) -> None:
    path = project(db)
    planner["reply"] = {"tasks": [{**TASKS[0], "done_when": []}]}
    drafted = draft(path)

    assert "Done when" in github_publish.render_draft(drafted["id"])
    with pytest.raises(github_publish.PublishRefused, match="Done when"):
        publish(drafted)
    assert gh.writes == []


# --- criterion 3: a second attempt creates only the missing issues ----------------


@pytest.mark.parametrize("fault", ["fail", "lost"])
def test_a_second_attempt_creates_only_the_missing_issues(
    db: Path, gh: WritableGitHub, offline: list[str], planner: dict[str, Any], fault: str
) -> None:
    path = project(db)
    drafted = draft(path)

    def second_create(method: str, route: str, payload: Any) -> str | None:
        if method == "POST" and route.endswith("/issues") and payload["title"] == TASKS[1]["title"]:
            return fault
        return None

    gh.fault = second_create
    first = publish(drafted)
    assert not first.ok
    assert gh.numbers() == ([1, 2] if fault == "lost" else [1])

    gh.fault = None
    second = publish(drafted)

    assert second.ok, second.detail
    titles = sorted(issue["title"] for issue in gh.issues.values())
    assert titles == sorted(t["title"] for t in TASKS), "one issue for each task"
    assert gh.blocked_by(3) == [1, 2]

    writes = len(gh.writes)
    third = publish(drafted)
    assert third.ok and third.created == [] and len(gh.writes) == writes


def test_a_failed_blocked_by_is_added_later_without_a_new_issue(
    db: Path, gh: WritableGitHub, offline: list[str], planner: dict[str, Any]
) -> None:
    path = project(db)
    drafted = draft(path)
    gh.fault = lambda method, route, payload: "fail" if route.endswith("blocked_by") else None

    assert not publish(drafted).ok
    gh.fault = None
    assert publish(drafted).ok
    assert gh.numbers() == [1, 2, 3] and gh.blocked_by(3) == [1, 2]


# --- criterion 4: somebody else's task is not a ticket here -----------------------


def test_a_task_for_a_different_person_is_not_a_ticket_on_this_computer(
    db: Path, gh: WritableGitHub, offline: list[str], planner: dict[str, Any]
) -> None:
    path = project(db)
    publish(draft(path))

    github_sync.sync_project(path)
    github_sync.sync_project(path)

    assert sorted(t["title"] for t in rows(path)) == [
        "Add the export button", "Email the export"]


# --- criterion 5: an update of a changed issue is refused -------------------------


def test_an_update_shows_the_change_and_is_refused_if_the_issue_changed(
    db: Path, gh: WritableGitHub, offline: list[str], planner: dict[str, Any]
) -> None:
    path = project(db)
    publish(draft(path))
    writes = len(gh.writes)

    change = github_publish.plan_update(path, 3, title="Send the export", assignee="bo",
                                        blocked_by=[1])
    shown = github_publish.render_change(change["id"])

    assert "Email the export" in shown and "Send the export" in shown
    assert "bo" in shown and "#2" in shown
    assert len(gh.writes) == writes, "showing a change writes nothing"

    gh.issues[("github.com", "acme/widgets", 3)]["body"] += "\nA teammate added this."
    with pytest.raises(github_publish.PublishRefused, match="changed"):
        github_publish.apply_update(change["id"], "ana")
    assert len(gh.writes) == writes

    fresh = github_publish.plan_update(path, 3, title="Send the export", assignee="bo",
                                       blocked_by=[1])
    github_publish.apply_update(fresh["id"], "ana")
    issue = gh.issues[("github.com", "acme/widgets", 3)]
    assert issue["title"] == "Send the export"
    assert [a["login"] for a in issue["assignees"]] == ["bo"]
    assert gh.blocked_by(3) == [1]
    assert "A teammate added this." in issue["body"]
    with pytest.raises(github_publish.PublishRefused, match="already"):
        github_publish.apply_update(fresh["id"], "ana")


@pytest.mark.parametrize("edit", [
    lambda issue: issue.update(state="closed", state_reason="completed"),
    lambda issue: issue.update(assignees=[{"login": "bo"}]),
    lambda issue: issue.update(labels=[{"name": "urgent"}]),
])
def test_any_change_on_github_refuses_the_update(
    db: Path, gh: WritableGitHub, offline: list[str], edit: Any
) -> None:
    path = project(db)
    issue = gh.issue(7, "Old", "Text.\n\n## Done when\n\n- [ ] It works\n")
    change = github_publish.plan_update(path, 7, title="New")
    edit(issue)

    with pytest.raises(github_publish.PublishRefused, match="changed"):
        github_publish.apply_update(change["id"], "ana")
    assert gh.writes == []


def test_an_issue_is_closed_with_a_reason(
    db: Path, gh: WritableGitHub, offline: list[str]
) -> None:
    path = project(db)
    gh.issue(7, "Old", "Text.")
    change = github_publish.plan_update(path, 7, close_reason="not_planned",
                                        comment="We do not need it now.")
    shown = github_publish.render_change(change["id"])
    assert "not planned" in shown and "We do not need it now." in shown

    github_publish.apply_update(change["id"], "ana")

    issue = gh.issues[("github.com", "acme/widgets", 7)]
    assert (issue["state"], issue["state_reason"]) == ("closed", "not_planned")
    assert gh.comments == {7: ["We do not need it now."]}


# --- criterion 6: in progress, and a GitHub failure does not stop a build ---------


def imported(path: str, gh: WritableGitHub) -> int:
    gh.issue(4, "Build me", "Text.\n\n## Done when\n\n- [ ] It works\n")
    github_sync.sync_project(path)
    return int(rows(path)[0]["id"])


def test_the_issue_shows_in_progress_after_a_build_starts(
    db: Path, gh: WritableGitHub, offline: list[str], launched: list[list[str]]
) -> None:
    path = project(db)
    ticket_id = imported(path, gh)
    assert gh.labels(4) == []

    assert dispatch.build_ticket(ticket_id, settings=settings()).started
    github_sync.wait_for_labels()
    assert gh.labels(4) == ["in progress"]

    tickets.move(ticket_id, tickets.READY, "ana")            # back to the queue
    github_sync.wait_for_labels()
    assert gh.labels(4) == []

    tickets.move(ticket_id, tickets.IN_PROGRESS, "ana")
    tickets.move(ticket_id, tickets.REJECTED, "ana")
    github_sync.wait_for_labels()
    assert gh.labels(4) == []

    tickets.move(ticket_id, tickets.READY, "ana")
    tickets.move(ticket_id, tickets.IN_PROGRESS, "ana")
    tickets.move(ticket_id, tickets.IN_REVIEW, "ana")
    github_sync.wait_for_labels()
    assert gh.labels(4) == ["in progress"]                   # still not finished
    tickets.change_status(ticket_id, tickets.BACKLOG, "ana", "stopped it")   # by hand
    github_sync.wait_for_labels()
    assert gh.labels(4) == []


def test_a_github_failure_does_not_fail_or_delay_a_build(
    db: Path, gh: WritableGitHub, offline: list[str], launched: list[list[str]]
) -> None:
    path = project(db)
    ticket_id = imported(path, gh)
    release = threading.Event()

    def stuck(method: str, route: str, payload: Any) -> str:
        release.wait(20)
        return "fail"

    gh.fault = stuck
    began = time.monotonic()
    try:
        result = dispatch.build_ticket(ticket_id, settings=settings())
        took = time.monotonic() - began
    finally:
        release.set()
    github_sync.wait_for_labels()

    assert result.started and took < 10
    assert status_of(ticket_id) == tickets.IN_PROGRESS
    assert gh.labels(4) == []

    gh.fault = None                             # the next sync puts it right
    github_sync.sync_project(path)
    assert gh.labels(4) == ["in progress"]


# --- criterion 7: not shared, or import off, sends nothing ------------------------


@pytest.mark.parametrize("state", ["off", "not shared"])
def test_a_project_that_is_not_shared_or_has_the_import_off_sends_nothing(
    db: Path, gh: WritableGitHub, offline: list[str], planner: dict[str, Any],
    launched: list[list[str]], state: str,
) -> None:
    path = project(db)
    ticket_id = imported(path, gh)
    drafted = draft(path)
    change = github_publish.plan_update(path, 4, title="New")
    if state == "off":
        github_sync.configure(path, on=False)
    else:
        tracker.set_project_shared(path, False)
    gh.calls.clear()
    planner["prompts"].clear()

    for action in (
        lambda: draft(path),
        lambda: publish(drafted),
        lambda: github_publish.edit(drafted["id"], [{"id": 1}]),
        lambda: github_publish.plan_update(path, 4, title="Newer"),
        lambda: github_publish.apply_update(change["id"], "ana"),
    ):
        with pytest.raises(github_publish.PublishRefused, match="shared"):
            action()
    assert dispatch.build_ticket(ticket_id, settings=settings()).started
    github_sync.wait_for_labels()

    assert gh.calls == [] and planner["prompts"] == []


# --- criterion 8: no local path, cost, agent prompt or other project --------------


SECRET_PROMPT = ("Rewrite the ledger reconciliation in ledger/core.py so that each "
                 "row is matched by its posting reference.")


def private_project(root: Path) -> str:
    path = register(make_repo(root / "moonvault", "https://github.com/me/moonvault.git"),
                    sync=False)
    tracker.add_backlog_item(
        "Rebuild the private settlement ledger for the family trust", SECRET_PROMPT,
        path, "", acceptance_criteria="- ok")
    return path


@pytest.mark.parametrize("leak", [
    r"See C:\Users\ana\Projects\widgets\app.py",
    "See /home/ana/widgets/app.py",
    "See ~/notes/plan.md",
    "PROJECT_FOLDER",
    "OTHER_FOLDER",
    "The last build cost $4.20.",
    SECRET_PROMPT,
    "Copy what moonvault does.",
    "Rebuild the private settlement ledger for the family trust",
    "Use the token ghp_abcdefghij0123456789",
    "OWN_PROMPT",
])
def test_an_issue_carries_no_local_path_cost_prompt_or_other_project(
    db: Path, gh: WritableGitHub, offline: list[str], planner: dict[str, Any], leak: str
) -> None:
    path = project(db)
    other = private_project(db)
    own = ("Refactor the report renderer in report.py to stream rows instead of "
           "loading them all.")
    tracker.add_backlog_item("Local work", own, path, "")
    leak = {"PROJECT_FOLDER": f"Edit {Path(path).as_posix()}/app.py",
            "OTHER_FOLDER": f"Look in {other}", "OWN_PROMPT": own}.get(leak, leak)
    planner["reply"] = {"tasks": [{**TASKS[0], "description": leak}]}

    drafted = draft(path)
    with pytest.raises(github_publish.PublishRefused):
        publish(drafted)
    gh.issue(7, "Old", "Text.")
    with pytest.raises(github_publish.PublishRefused):
        github_publish.plan_update(path, 7, body=f"Text.\n{leak}")
    with pytest.raises(github_publish.PublishRefused):
        github_publish.plan_update(path, 7, close_reason="completed", comment=leak)

    assert gh.writes == []


def test_ordinary_text_is_not_mistaken_for_a_leak(
    db: Path, gh: WritableGitHub, offline: list[str], planner: dict[str, Any]
) -> None:
    path = project(db)
    private_project(db)
    planner["reply"] = {"tasks": [{**TASKS[0], "description": (
        "GET /api/users/{id} returns the row. See src/app.py and "
        "https://example.com/home/page for the shape.")}]}

    assert publish(draft(path)).ok


def test_a_hand_written_line_already_on_the_issue_does_not_block_an_update(
    db: Path, gh: WritableGitHub, offline: list[str]
) -> None:
    path = project(db)
    gh.issue(7, "Old", r"A teammate wrote C:\temp\x here.")

    change = github_publish.plan_update(
        path, 7, body="A teammate wrote C:\\temp\\x here.\nMore.")
    github_publish.apply_update(change["id"], "ana")

    assert gh.body(7).endswith("More.")


# --- criterion 9: the skill is installed, and a changed file is kept --------------


def test_the_documented_command_installs_the_skill_and_keeps_a_changed_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    installed = home / "skills" / "eng-crew-issues" / "SKILL.md"
    readme = (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8")
    assert "eng-crew install-skills" in readme

    assert CliRunner().invoke(cli_app, ["install-skills"]).exit_code == 0
    shipped = installed.read_text(encoding="utf-8")
    assert shipped.startswith("---") and "publish_issues" in shipped

    installed.write_text(shipped + "\nMy own rule.\n", encoding="utf-8")
    result = CliRunner().invoke(cli_app, ["install-skills"])
    assert installed.read_text(encoding="utf-8").endswith("My own rule.\n")
    assert "kept" in result.output.lower()


def test_an_unchanged_skill_is_updated_and_a_file_of_unknown_origin_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source" / "a-skill"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text("one", encoding="utf-8")
    monkeypatch.setattr(skill_install, "SOURCE_DIR", source.parent)
    target = tmp_path / "skills"
    skill_install.install(target)

    (source / "SKILL.md").write_text("two", encoding="utf-8")
    skill_install.install(target)
    assert (target / "a-skill" / "SKILL.md").read_text(encoding="utf-8") == "two"

    theirs = tmp_path / "other"
    (theirs / "a-skill").mkdir(parents=True)
    (theirs / "a-skill" / "SKILL.md").write_text("mine", encoding="utf-8")
    skill_install.install(theirs)
    skill_install.install(theirs)
    assert (theirs / "a-skill" / "SKILL.md").read_text(encoding="utf-8") == "mine"


def test_the_skill_is_in_the_package_and_apart_from_the_prompt_templates() -> None:
    assert skill_install.SOURCE_DIR.parent.name == "eng_crew"
    assert (skill_install.SOURCE_DIR / "eng-crew-issues" / "SKILL.md").is_file()
    prompts_dir = Path(__file__).parents[1] / ".claude" / "skills"
    assert not (prompts_dir / "eng-crew-issues").exists()


# --- the MCP server and the Console -----------------------------------------------


WRITE_TOOLS = ("publish_issues", "apply_issue_update")


def test_the_mcp_tools_draft_show_and_publish(
    db: Path, gh: WritableGitHub, offline: list[str], planner: dict[str, Any]
) -> None:
    path = project(db)

    shown = mcp_server.draft_issues(path, "Let people export reports")
    drafted = github_publish.get_draft(1)
    code = github_publish.approval_code(drafted)

    assert code in shown and code in mcp_server.show_issue_draft(1)
    assert "Refused" in mcp_server.publish_issues(1, "wrong")
    assert gh.writes == []
    assert "#1" in mcp_server.publish_issues(1, code)
    preview = mcp_server.preview_issue_update(path, 1, title="Renamed")
    assert "Renamed" in preview
    assert "Updated" in mcp_server.apply_issue_update(1)


def test_in_the_console_a_github_write_offers_only_allow_once_and_deny() -> None:
    for name in (*WRITE_TOOLS, "edit_issue_draft", "preview_issue_update", "draft_issues"):
        tool = f"mcp__project-starter__{name}"
        assert console.always_rules(tool, {}) == (frozenset(), None), name
        assert not console.session_allows(tool, {}, {tool}), name
    for command in ("eng-crew issues publish 1 --approve abc", "eng-crew issues apply 2"):
        assert console.always_rules("Bash", {"command": command}) == (frozenset(), None)
    assert console.always_rules("Bash", {"command": "eng-crew status"})[0]
