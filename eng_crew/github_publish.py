"""Tasks go to GitHub: a draft a person approves, and changes a person has seen.

The other direction of :mod:`eng_crew.github_sync`, with the same rules: only a
shared project with the import on, its ``origin`` repository, its ``gh`` account
and its redaction. GitHub holds the only task list, so a drafted task is never a
ticket; each person's import files the issues assigned to them.

The promises, all kept here and not by whoever calls:

* **Nothing is written without a yes.** :func:`draft` stores the list and shows
  it in full. :func:`publish` wants the approval code of the draft exactly as it
  is now, so a list that changed needs a new yes. :func:`apply_update` wants a
  change that was shown, and refuses it if the issue differs from what was shown.
* **Deterministic writes.** One model call drafts, with no tools. Everything
  that reaches GitHub is assembled and sent by this code.
* **Never twice.** Each issue carries a hidden marker. A retry after a failure
  finds the ones GitHub already has and creates only the rest.
* **Nothing private.** Text with a local path, a cost, a token, an agent prompt
  or another project's data is refused before anything is sent.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import logging
import re
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import config, github_sync, models, planning, prompts, tickets, tracker

log = logging.getLogger(__name__)

_DRAFTS = "issue_drafts"
_CHANGES = "issue_changes"
_LEASE_PREFIX = "github.publish:"

TITLE_MAX = 200
DESCRIPTION_MAX = 1000
ITEM_MAX = 300
ITEMS_MAX = 15
_MAX_CONTEXT_CHARS = 6000

CLOSE_REASONS = ("completed", "not_planned")

_EDITABLE = ("title", "description", "done_when", "area", "assignee", "blocked_by")

_MARKER = re.compile(r"<!-- eng-crew:task [0-9a-f]+ -->")


class PublishRefused(ValueError):
    """A request eng-crew will not carry out. The message says why."""


@dataclass
class Published:
    """What one publish did. ``created`` is the issue numbers it created."""

    ok: bool
    detail: str
    created: list[int] = field(default_factory=list)


# ── Who and where ─────────────────────────────────────────────────────────────

def _person(actor: str) -> str:
    who = (actor or "").strip()
    if not who or who.lower() in tickets.ROBOTS:
        raise PublishRefused(
            f"only a person can approve a write to GitHub — {actor!r} is not a person")
    return who


@contextmanager
def _github_errors() -> Iterator[None]:
    """A ``gh`` failure reaches the caller as a refusal, already redacted."""
    try:
        yield
    except github_sync.GitHubError as exc:
        raise PublishRefused(f"GitHub could not be used: {exc}") from None


def _session(project_path: str) -> github_sync._Session:
    """The project's repository and login. Refused, with no request made, for a
    project that is not shared or has the import off."""
    path = tracker.normalize_project_path(project_path)
    if not github_sync.enabled(path):
        raise PublishRefused(
            "nothing is sent to GitHub for this project: it must be shared and have "
            "the GitHub import on (`eng-crew shared <path> on`, then "
            "`eng-crew github-sync <path> on`)")
    with _github_errors():
        return github_sync._Session(path)


def _assignable(session: github_sync._Session) -> dict[str, str]:
    """The logins GitHub says can be assigned, keyed without case."""
    with _github_errors():
        rows = session.pages(f"repos/{session.repo.name}/assignees")
    return {str(r["login"]).casefold(): str(r["login"]) for r in rows}


def _same_repository(session: github_sync._Session, record: dict[str, Any]) -> None:
    if not session.owns(record):
        raise PublishRefused(
            f"this was made for {record['repo']}, and the project's `origin` is now "
            f"{session.repo.name} — start again")


@contextmanager
def _lease(name: str) -> Iterator[None]:
    """One writer at a time, across processes."""
    key, token = _LEASE_PREFIX + name, uuid.uuid4().hex
    if not tracker.claim_app_state(key, token, stale_after=900.0):
        raise PublishRefused("another process is writing this to GitHub now — try again")
    try:
        yield
    finally:
        tracker.delete_app_state(key, expected=token)


# ── Nothing private ───────────────────────────────────────────────────────────

_LOCAL_PATH = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z]:(?:\\|/(?!/))"             # C:\ or C:/
    r"|\\\\[\w.$-]+\\[\w.$-]"                              # \\server\share
    r"|(?<![\w./-])~[\\/]"
    r"|(?<![\w.:/\\-])/(?:home|Users|root|tmp|var|opt|mnt|srv|etc|usr|private|Volumes)/[\w.-]"
    r"|(?<![\w./-])/[a-z]/(?:Users|home|Projects)/"
    r"|file://"
)
_COST = re.compile(
    r"\$\s?(?:\d{2,}|\d[.,]\d)"                            # not a shell's $1
    r"|\b(?:cost|costs|spent|spend|budget)\b[^\n]{0,40}\$\s?\d"
    r"|\bUSD\s?\d|\d\s?USD\b"
    r"|\b(?:cost|budget)_usd\b",
    re.IGNORECASE,
)
#: Folder names too ordinary to mean "that other project".
_PLAIN_NAMES = frozenset({
    "admin", "backend", "client", "code", "data", "demo", "docs", "frontend", "main",
    "project", "projects", "server", "service", "site", "test", "tests", "tools", "website",
})


def _flat(text: Any) -> str:
    return " ".join(str(text or "").split()).casefold()


def _slashed(text: str) -> str:
    return re.sub(r"/+", "/", text.replace("\\", "/")).casefold()


def leaks(texts: list[str], project_path: str) -> list[str]:
    """Why this text must not go on an issue of this project. Empty when it may."""
    from . import console

    text = "\n".join(t for t in texts if t)
    if not text.strip():
        return []
    found: list[str] = []
    mine = tracker.project_path_key(project_path)
    projects = tracker.list_projects(active_only=False)
    others = [p for p in projects
              if tracker.project_path_key(p.get("project_path")) != mine]

    private = [project_path, str(Path.home()), str(config.DATA_DIR),
               *(str(p.get("project_path") or "") for p in others)]
    slashed = _slashed(text)
    if _LOCAL_PATH.search(text) or any(
            len(p) > 3 and _slashed(p).rstrip("/") in slashed for p in private):
        found.append("it names a path on this computer")
    if _COST.search(text):
        found.append("it states a cost or an amount of money")
    if github_sync._SECRET.search(text) or any(
            secret in text for secret in console.secret_values(project_path)):
        found.append("it holds a token or a secret")

    own_names = _flat(" ".join(
        str(p.get("name") or "") for p in projects if p not in others
    ) + " " + Path(project_path).name)
    for other in others:
        for name in {str(other.get("name") or ""),
                     Path(str(other.get("project_path") or "")).name}:
            if (len(name) < 4 or name.casefold() in _PLAIN_NAMES
                    or name.casefold() in own_names):
                continue
            if re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text, re.IGNORECASE):
                found.append("it names another of your projects")

    flat = _flat(text)
    for row in tracker.all_ticket_texts():
        ours = tracker.project_path_key(row["project_path"]) == mine
        description = str(row["description"] or "")
        imported = json.loads(row["imported"] or "{}").get("description")
        if not (ours and imported == description):          # GitHub's own words
            if any(len(line) >= 40 and line in flat
                   for line in map(_flat, description.splitlines())):
                found.append("it repeats the agent prompt of a ticket" if ours
                             else "it repeats data of another project")
        if not ours and any(
                len(line) >= 30 and line in flat
                for column in ("title", "name", "summary", "acceptance_criteria")
                for line in map(_flat, str(row[column] or "").splitlines())):
            found.append("it repeats data of another project")
    return list(dict.fromkeys(found))


# ── A task and its issue text ─────────────────────────────────────────────────

def _one_line(value: Any) -> str:
    return " ".join(str(value or "").split())


def _items(value: Any) -> list[str]:
    rows = value.splitlines() if isinstance(value, str) else list(value or [])
    cleaned = (re.sub(r"^(?:[-*+]\s+)?(?:\[[ xX]?\]\s*)?", "", _one_line(r)) for r in rows)
    return [item for item in cleaned if item]


def _criteria(task: dict[str, Any]) -> str:
    return "\n".join(f"- {item}" for item in task["done_when"])


def body_of(task: dict[str, Any]) -> str:
    """The issue text of one task, in the shape the import reads."""
    parts = [task["description"]]
    if task["area"]:
        parts.append(f"**Area:** {task['area']}")
    if task["done_when"]:
        parts.append("## Done when\n\n" + "\n".join(f"- [ ] {i}" for i in task["done_when"]))
    parts.append(f"<!-- eng-crew:task {task['marker']} -->")
    return "\n\n".join(p for p in parts if p)


def _task_problems(task: dict[str, Any], project_path: str) -> list[str]:
    found = []
    if not task["title"] or len(task["title"]) > TITLE_MAX:
        found.append(f"it needs a title of {TITLE_MAX} characters at most")
    if len(task["description"]) > DESCRIPTION_MAX:
        found.append(f"its description must be short: {DESCRIPTION_MAX} characters at most")
    if not task["done_when"]:
        found.append("it has no `Done when` item")
    elif (len(task["done_when"]) > ITEMS_MAX
          or any(len(i) > ITEM_MAX for i in task["done_when"])):
        found.append(f"`Done when` takes {ITEMS_MAX} items of {ITEM_MAX} characters at most")
    elif github_sync.criteria_from(body_of(task)) != _criteria(task):
        found.append("the import would not read its `Done when` list as written")
    texts = [task["title"], task["description"], *task["done_when"], task["area"]]
    if any("<!--" in t for t in texts):
        found.append("it holds an HTML comment")
    return found + leaks(texts, project_path)


def problems(draft_: dict[str, Any]) -> list[str]:
    """What stops the approval of a draft. A task that is already an issue is
    not checked again."""
    return [f"task {task['id']}: {problem}"
            for task in draft_["tasks"] if not task["number"]
            for problem in _task_problems(task, draft_["project_path"])]


def _cycle(tasks: list[dict[str, Any]]) -> bool:
    graph = {t["id"]: t["blocked_by"] for t in tasks}
    return any(tickets._find_cycle(graph, t["id"]) for t in tasks)


def _in_order(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Blockers first."""
    by_id = {t["id"]: t for t in tasks}
    ordered: list[dict[str, Any]] = []
    seen: set[int] = set()

    def add(task: dict[str, Any]) -> None:
        if task["id"] in seen:
            return
        seen.add(task["id"])
        for other in task["blocked_by"]:
            if other in by_id:
                add(by_id[other])
        ordered.append(task)

    for task in tasks:
        add(task)
    return ordered


def _new_task(task_id: int) -> dict[str, Any]:
    return {"id": task_id, "title": "", "description": "", "done_when": [], "area": "",
            "assignee": "", "blocked_by": [], "marker": uuid.uuid4().hex[:16],
            "number": None, "issue_id": None, "tried": False, "linked": False, "note": ""}


# ── The draft ─────────────────────────────────────────────────────────────────

def _ask(prompt: str, settings: Any) -> str:
    """One drafting call. A CLI provider gets no tools, no MCP server and no
    project folder, so it reads this project's context and nothing else."""
    from . import review
    from .agents.base import BaseAgent

    cfg = dict((settings or config.settings).get_agent_config("architect"))
    extra: dict[str, Any] = {}
    if cfg["provider"] in review._EDITING_PROVIDERS:
        model = cfg["model"] if cfg["provider"] == "claude_cli" else models.SONNET
        cfg = {"provider": "claude_cli", "model": model}
        extra = {**review.SANDBOX_KWARGS, "cwd": tempfile.gettempdir()}
    result = BaseAgent(settings).call(prompt, role="architect", override=cfg, extra=extra)
    return result.text or ""


def draft(project_path: str, goal: str, *, settings: Any = None,
          actor: str = "user") -> dict[str, Any]:
    """Draft small tasks for a goal and store them. Writes nothing to GitHub."""
    from .project_context import load_project_context

    if not (goal or "").strip():
        raise PublishRefused("say what the goal is")
    session = _session(project_path)
    path = session.path
    people = _assignable(session)
    areas = list(dict.fromkeys(
        str(t["area"]) for t in tracker.list_project_tickets(path) if t.get("area")))
    prompt = prompts.render(
        "draft-issues",
        project_context=load_project_context(path).render()[:_MAX_CONTEXT_CHARS],
        goal=goal.strip(),
        people=", ".join(people.values()) or "(nobody)",
        areas=", ".join(areas) or "(none yet)",
    )
    try:
        raw = planning._extract_json(_ask(prompt, settings)).get("tasks")
    except Exception as exc:
        raise PublishRefused(f"the tasks could not be drafted: {exc}") from exc
    if not isinstance(raw, list) or not raw:
        raise PublishRefused("the tasks could not be drafted: the planner wrote none")

    tasks: list[dict[str, Any]] = []
    rows = [r for r in raw if isinstance(r, dict)][:planning._MAX_TICKETS]
    for index, row in enumerate(rows):
        task = _new_task(index + 1)
        area = tickets.canonical_area(row.get("area"), areas)
        if area and area not in areas:
            areas.append(area)
        task.update(
            title=_one_line(row.get("title")),
            description=str(row.get("description") or "").strip(),
            done_when=_items(row.get("done_when")),
            area=area,
            assignee=people.get(_one_line(row.get("assignee")).casefold(), ""),
        )
        tasks.append(task)
        # An edge that points nowhere or closes a cycle is dropped, as in a plan.
        for other in planning._positions(row.get("blocked_by"), index):
            if other <= len(rows):
                task["blocked_by"].append(other)
                if _cycle(tasks):
                    task["blocked_by"].remove(other)

    record = {"project_path": path, "host": session.repo.host, "repo": session.repo.name,
              "goal": goal.strip(), "tasks": tasks, "drafted_by": actor, "approved_by": ""}
    draft_id = tracker.add_issue_record(_DRAFTS, tracker.project_path_key(path), record)
    return get_draft(draft_id)


def get_draft(draft_id: int) -> dict[str, Any]:
    record = tracker.get_issue_record(_DRAFTS, int(draft_id))
    if not record:
        raise PublishRefused(f"there is no draft {draft_id}")
    return record


def approval_code(draft_: dict[str, Any]) -> str:
    """Names exactly what a person approves: the repository and every field."""
    content = [draft_["host"], draft_["repo"],
               [[t["id"], *(t[k] for k in _EDITABLE)] for t in draft_["tasks"]]]
    return hashlib.sha256(json.dumps(content).encode()).hexdigest()[:12]


def render_draft(draft_id: int) -> str:
    """The whole list, as a person approves it."""
    record = get_draft(draft_id)
    made = sum(1 for t in record["tasks"] if t["number"])
    state = (f"{made} already on GitHub" if made else "nothing is on GitHub yet")
    lines = [f"Draft {record['id']} for {record['repo']} — {len(record['tasks'])} task(s), "
             f"{state}", f"Goal: {record['goal']}"]
    for task in record["tasks"]:
        blocked = ", ".join(f"task {i}" for i in task["blocked_by"])
        meta = [f"Area: {task['area'] or 'none'}", f"Assignee: {task['assignee'] or 'nobody'}"]
        if blocked:
            meta.append(f"blocked by {blocked}")
        lines += ["", f"{task['id']}. {task['title']}", "   " + " · ".join(meta)]
        if task["number"]:
            lines.append(f"   Created: {record['repo']}#{task['number']}")
        lines += [f"   {line}" for line in task["description"].splitlines()]
        lines.append("   Done when:")
        lines += [f"     - {item}" for item in task["done_when"]] or ["     (nothing)"]
        if task["note"]:
            lines.append(f"   Note: {task['note']}")
    found = problems(record)
    if found:
        lines += ["", "Change these before the list can be approved:"]
        lines += [f"  - {p}" for p in found]
    code = approval_code(record)
    lines += ["", f"Approval code: {code}",
              f"Create these only after a person says yes: `eng-crew issues publish "
              f"{record['id']}`, or publish_issues({record['id']}, \"{code}\")."]
    return "\n".join(lines)


def edit(draft_id: int, tasks: list[dict[str, Any]]) -> dict[str, Any]:
    """Replace the draft's task list. An entry with the ``id`` of a task keeps
    every field it does not give; an entry with no id is a new task."""
    record = get_draft(draft_id)
    session = _session(record["project_path"])
    _same_repository(session, record)
    with _lease(f"draft:{record['id']}"):
        record = get_draft(draft_id)
        with _github_errors():
            _reconcile(session, record)
        people = _assignable(session)
        old = {t["id"]: t for t in record["tasks"]}
        next_id = max(old, default=0) + 1
        new: list[dict[str, Any]] = []
        for row in tasks:
            unknown = sorted(set(row) - {"id", *_EDITABLE})
            if unknown:
                raise PublishRefused(f"a task has no field {', '.join(unknown)}")
            if row.get("id") is None:
                task, next_id = _new_task(next_id), next_id + 1
            elif row["id"] in old and row["id"] not in {t["id"] for t in new}:
                task = dict(old[row["id"]])
            else:
                raise PublishRefused(f"the draft has no task {row['id']}, or it is twice")
            before = {k: task[k] for k in _EDITABLE}
            _apply_fields(task, row, people)
            if task["number"] and {k: task[k] for k in _EDITABLE} != before:
                raise PublishRefused(
                    f"task {task['id']} is already issue #{task['number']} — change it "
                    f"with an update")
            new.append(task)
        kept = {t["id"] for t in new}
        for task in old.values():
            if task["number"] and task["id"] not in kept:
                raise PublishRefused(
                    f"task {task['id']} is already issue #{task['number']} and stays")
        for task in new:
            if any(i not in kept or i == task["id"] for i in task["blocked_by"]):
                raise PublishRefused(
                    f"task {task['id']} is blocked by a task that is not in the list")
        if not new:
            raise PublishRefused("a draft needs at least one task")
        if _cycle(new):
            raise PublishRefused("the tasks block each other in a circle")
        record["tasks"] = new
        tracker.save_issue_record(_DRAFTS, record)
    return get_draft(draft_id)


def _apply_fields(task: dict[str, Any], row: dict[str, Any], people: dict[str, str]) -> None:
    if "title" in row:
        task["title"] = _one_line(row["title"])
    if "description" in row:
        task["description"] = str(row["description"] or "").strip()
    if "done_when" in row:
        task["done_when"] = _items(row["done_when"])
    if "area" in row:
        task["area"] = tickets.normalize_area(row["area"])
    if "assignee" in row:
        wanted = _one_line(row["assignee"]).lstrip("@")
        if wanted and wanted.casefold() not in people:
            raise PublishRefused(
                f"GitHub cannot assign {wanted} here — it can assign: "
                f"{', '.join(people.values()) or 'nobody'}")
        task["assignee"] = people.get(wanted.casefold(), "")
    if "blocked_by" in row:
        task["blocked_by"] = sorted(set(tickets.parse_dependencies(row["blocked_by"])))


# ── Creating the issues ───────────────────────────────────────────────────────

def _reconcile(session: github_sync._Session, record: dict[str, Any]) -> None:
    """Find the issues of creations whose outcome nobody saw: a lost reply, or a
    process that died between the request and its record."""
    unsure = [t for t in record["tasks"] if t["tried"] and not t["number"]]
    if not unsure:
        return
    created = datetime.fromisoformat(str(record["created_at"]).replace("Z", "+00:00"))
    since = (created.astimezone(UTC) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = session.pages(f"repos/{session.repo.name}/issues?state=all&since={since}")
    for task in unsure:
        marker = f"<!-- eng-crew:task {task['marker']} -->"
        match = next((r for r in rows
                      if "pull_request" not in r and marker in str(r.get("body") or "")), None)
        if not match:
            continue
        task.update(number=int(match["number"]), issue_id=int(match["id"]))
        if (match.get("title") != task["title"]
                or str(match.get("body") or "").replace("\r\n", "\n") != body_of(task)):
            task["note"] = "GitHub has this issue with a different text — check it"
    tracker.save_issue_record(_DRAFTS, record)


def _create(session: github_sync._Session, record: dict[str, Any],
            task: dict[str, Any]) -> None:
    task["tried"] = True
    tracker.save_issue_record(_DRAFTS, record)      # before the request, not after
    issue = session.send("POST", f"repos/{session.repo.name}/issues", {
        "title": task["title"], "body": body_of(task),
        "assignees": [task["assignee"]] if task["assignee"] else [],
    })
    task.update(number=int(issue["number"]), issue_id=int(issue["id"]))
    got = {str(a.get("login") or "").casefold() for a in issue.get("assignees") or []}
    if task["assignee"] and task["assignee"].casefold() not in got:
        task["note"] = f"GitHub did not assign {task['assignee']} — assign it with an update"
    tracker.save_issue_record(_DRAFTS, record)


def _blockers_path(session: github_sync._Session, number: int) -> str:
    return f"repos/{session.repo.name}/issues/{number}/dependencies/blocked_by"


def _link(session: github_sync._Session, record: dict[str, Any],
          task: dict[str, Any]) -> None:
    by_id = {t["id"]: t for t in record["tasks"]}
    path = _blockers_path(session, task["number"])
    have = {int(row["id"]) for row in session.pages(path)}
    for other in task["blocked_by"]:
        if by_id[other]["issue_id"] not in have:
            session.send("POST", path, {"issue_id": by_id[other]["issue_id"]})
    task["linked"] = True
    tracker.save_issue_record(_DRAFTS, record)


def _unfinished(record: dict[str, Any]) -> list[dict[str, Any]]:
    return [t for t in record["tasks"]
            if not t["number"] or (t["blocked_by"] and not t["linked"])]


def publish(draft_id: int, approval: str, actor: str) -> Published:
    """Create the issues of an approved draft, their assignees and ``blocked by``.

    Safe to repeat: it creates only what GitHub does not have yet.
    """
    who = _person(actor)
    record = get_draft(draft_id)
    session = _session(record["project_path"])
    if (approval or "").strip() != approval_code(record):
        raise PublishRefused(
            "that is not the approval code of the draft as it is now — show the draft "
            "again and get the person's approval of it")
    if not _unfinished(record):
        numbers = ", ".join(f"#{t['number']}" for t in record["tasks"])
        return Published(True, f"all of draft {record['id']} is on GitHub already: {numbers}")
    _same_repository(session, record)

    created: list[int] = []
    with _lease(f"draft:{record['id']}"):
        record = get_draft(draft_id)
        if approval.strip() != approval_code(record):
            raise PublishRefused("the draft changed — show it again and get an approval")
        found = problems(record)
        if found:
            raise PublishRefused("nothing was sent. " + "; ".join(found))
        pending = [t for t in record["tasks"] if not t["number"]]
        people = _assignable(session)
        gone = sorted({t["assignee"] for t in pending
                       if t["assignee"] and t["assignee"].casefold() not in people})
        if gone:
            raise PublishRefused(
                f"nothing was sent. GitHub cannot assign {', '.join(gone)} — change the "
                f"draft and approve it again")
        record["approved_by"] = who
        tracker.save_issue_record(_DRAFTS, record)
        try:
            _reconcile(session, record)
            for task in _in_order(record["tasks"]):
                if not task["number"]:
                    _create(session, record, task)
                    created.append(task["number"])
            for task in record["tasks"]:
                if task["blocked_by"] and not task["linked"]:
                    _link(session, record, task)
        except github_sync.GitHubError as exc:
            missing = ", ".join(str(t["id"]) for t in record["tasks"] if not t["number"])
            done = ", ".join(f"#{n}" for n in created) or "none"
            return Published(False, (
                f"GitHub stopped it: {exc}. Created now: {done}. "
                + (f"Not created: task {missing}. " if missing else
                   "Every issue exists; some `blocked by` are missing. ")
                + f"Publish draft {record['id']} again with the same code to add only "
                  f"what is missing."), created)

    lines = [f"{record['repo']}: created {len(created)} issue(s)."]
    for task in record["tasks"]:
        lines.append(f"  #{task['number']} {task['title']} → {task['assignee'] or 'nobody'}"
                     + (f" ({task['note']})" if task["note"] else ""))
    lines.append("Each person's import files the issues assigned to them "
                 "(`eng-crew sync <path>` imports yours now).")
    return Published(True, "\n".join(lines), created)


# ── Changing an issue ─────────────────────────────────────────────────────────

def _snapshot(session: github_sync._Session, number: int) -> dict[str, Any]:
    """The parts of an issue a person decides about."""
    with _github_errors():
        issue = session.issue(number)
        if issue is None or "pull_request" in issue:
            raise PublishRefused(f"{session.repo.name} has no issue #{number}")
        blockers = session.pages(_blockers_path(session, number))
    return {
        "title": str(issue.get("title") or ""),
        "body": str(issue.get("body") or "").replace("\r\n", "\n"),
        "state": issue.get("state"),
        "state_reason": issue.get("state_reason"),
        "assignees": sorted(str(a["login"]) for a in issue.get("assignees") or []),
        "labels": sorted(str(label["name"]) for label in issue.get("labels") or []),
        "blocked_by": sorted(
            ({"repo": github_sync._repo_of(row) or session.repo.name,
              "number": int(row["number"]), "id": int(row["id"])} for row in blockers),
            key=lambda b: (b["repo"], b["number"])),
    }


def _fingerprint(snapshot: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()


def _added_text(before: dict[str, Any], changes: dict[str, Any]) -> list[str]:
    """What a change would put on GitHub that is not there yet."""
    old = set(before["body"].splitlines())
    return [changes.get("title", ""), changes.get("comment", ""),
            *(line for line in changes.get("body", "").splitlines() if line not in old)]


def plan_update(project_path: str, number: int, *, title: str | None = None,
                body: str | None = None, assignee: str | None = None,
                blocked_by: list[int] | None = None, close_reason: str | None = None,
                comment: str | None = None) -> dict[str, Any]:
    """Store a change to one issue so that a person can see it. Writes nothing to
    GitHub. ``None`` leaves a part as it is; ``assignee=""`` unassigns; with no
    change at all, the record has no id and only shows the issue."""
    session = _session(project_path)
    number = int(number)
    before = _snapshot(session, number)
    changes: dict[str, Any] = {}

    if title is not None and _one_line(title) != before["title"]:
        if not _one_line(title) or len(_one_line(title)) > TITLE_MAX:
            raise PublishRefused(f"a title has 1 to {TITLE_MAX} characters")
        changes["title"] = _one_line(title)
    if body is not None:
        text = body.replace("\r\n", "\n").strip()
        marker = _MARKER.search(before["body"])
        if marker and marker.group() not in text:
            text = f"{text}\n\n{marker.group()}"
        if text != before["body"].strip():
            changes["body"] = text
    if assignee is not None:
        wanted = _one_line(assignee).lstrip("@")
        if wanted:
            people = _assignable(session)
            if wanted.casefold() not in people:
                raise PublishRefused(
                    f"GitHub cannot assign {wanted} here — it can assign: "
                    f"{', '.join(people.values()) or 'nobody'}")
            wanted = people[wanted.casefold()]
        new = [wanted] if wanted else []
        if [a.casefold() for a in new] != [a.casefold() for a in before["assignees"]]:
            changes["assignees"] = new
    if blocked_by is not None:
        wanted_numbers = set(tickets.parse_dependencies(blocked_by))
        if number in wanted_numbers:
            raise PublishRefused("an issue cannot block itself")
        # A blocker in another repository stays: only this one's are managed.
        have = {b["number"]: b["id"] for b in before["blocked_by"]
                if b["repo"].lower() == session.repo.name.lower()}
        add = []
        for other in sorted(wanted_numbers - set(have)):
            with _github_errors():
                issue = session.issue(other)
            if issue is None or "pull_request" in issue:
                raise PublishRefused(f"{session.repo.name} has no issue #{other}")
            add.append({"number": other, "id": int(issue["id"])})
        remove = [{"number": n, "id": have[n]} for n in sorted(set(have) - wanted_numbers)]
        if add or remove:
            changes["block"] = add
            changes["unblock"] = remove
    reason = (close_reason or "").strip().lower().replace(" ", "_")
    if reason:
        if reason not in CLOSE_REASONS:
            raise PublishRefused(f"a close reason is one of: {', '.join(CLOSE_REASONS)}")
        if before["state"] != "open":
            raise PublishRefused(f"issue #{number} is closed already")
        changes["close"] = reason
    if (comment or "").strip():
        if not reason:
            raise PublishRefused("a comment is only for a close — give a close reason")
        changes["comment"] = str(comment).strip()

    found = leaks(_added_text(before, changes), session.path)
    if "<!--" in _MARKER.sub("", "\n".join(_added_text(before, changes))):
        found.append("it holds an HTML comment")
    if found:
        raise PublishRefused("nothing was stored or sent: " + "; ".join(found))

    record = {"project_path": session.path, "host": session.repo.host,
              "repo": session.repo.name, "number": number, "before": before,
              "changes": changes, "fingerprint": _fingerprint(before), "applied_by": ""}
    if not changes:
        return {**record, "id": None}
    change_id = tracker.add_issue_record(
        _CHANGES, tracker.project_path_key(session.path), record)
    return get_change(change_id)


def get_change(change_id: int) -> dict[str, Any]:
    record = tracker.get_issue_record(_CHANGES, int(change_id))
    if not record:
        raise PublishRefused(f"there is no change {change_id}")
    return record


def _numbers(rows: list[dict[str, Any]], repo: str) -> str:
    return ", ".join(
        f"#{r['number']}" if r.get("repo", repo).lower() == repo.lower()
        else f"{r['repo']}#{r['number']}" for r in rows) or "nothing"


def render_change(change: dict[str, Any] | int) -> str:
    """What a change would do, against the issue as it was read."""
    record = get_change(change) if isinstance(change, int) else change
    before, changes, repo = record["before"], record["changes"], record["repo"]
    name = f"{repo}#{record['number']}"
    people = ", ".join(before["assignees"]) or "nobody"
    if not changes:
        return "\n".join([
            f"{name} \"{before['title']}\" — no change",
            f"State: {before['state']}", f"Assignee: {people}",
            f"Blocked by: {_numbers(before['blocked_by'], repo)}", "", before["body"],
        ])
    lines = [f"Change {record['id']} to {name} \"{before['title']}\" — nothing is written yet"]
    if "title" in changes:
        lines.append(f"Title: \"{before['title']}\" → \"{changes['title']}\"")
    if "assignees" in changes:
        lines.append(f"Assignee: {people} → {', '.join(changes['assignees']) or 'nobody'}")
    if "block" in changes:
        gone = {r["number"] for r in changes["unblock"]}
        after = [r for r in before["blocked_by"]
                 if r["repo"].lower() != repo.lower() or r["number"] not in gone]
        lines.append(f"Blocked by: {_numbers(before['blocked_by'], repo)} → "
                     f"{_numbers([*after, *changes['block']], repo)}")
    if "close" in changes:
        lines.append(f"State: open → closed ({changes['close'].replace('_', ' ')})")
    if "comment" in changes:
        lines.append(f"Comment: {changes['comment']}")
    if "body" in changes:
        lines.append("Text:")
        lines += list(difflib.unified_diff(
            before["body"].splitlines(), changes["body"].splitlines(),
            "on GitHub", "new", lineterm=""))
        if not github_sync.criteria_from(changes["body"]):
            lines.append("Warning: the new text has no `Done when` list, so an import "
                         "of it has no acceptance criteria.")
    lines += ["", f"Apply it only after a person says yes: `eng-crew issues apply "
                  f"{record['id']}`, or apply_issue_update({record['id']})."]
    return "\n".join(lines)


def apply_update(change_id: int, actor: str) -> str:
    """Write a change that was shown, if the issue is still as it was shown."""
    who = _person(actor)
    record = get_change(change_id)
    session = _session(record["project_path"])
    _same_repository(session, record)
    with _lease(f"issue:{record['repo']}#{record['number']}".lower()):
        record = get_change(change_id)
        if record["applied_by"]:
            raise PublishRefused(f"change {change_id} is already applied")
        number, before, changes = record["number"], record["before"], record["changes"]
        if _fingerprint(_snapshot(session, number)) != record["fingerprint"]:
            raise PublishRefused(
                f"issue #{number} changed on GitHub after this change was shown — nothing "
                f"was written. Show the change again.")
        found = leaks(_added_text(before, changes), session.path)
        if found:
            raise PublishRefused("nothing was sent: " + "; ".join(found))
        wanted = changes.get("assignees") or []
        people = _assignable(session) if wanted else {}
        if any(a.casefold() not in people for a in wanted):
            raise PublishRefused(f"GitHub cannot assign {', '.join(wanted)} any more")

        issue = f"repos/{session.repo.name}/issues/{number}"
        patch = {k: changes[k] for k in ("title", "body", "assignees") if k in changes}
        if "close" in changes:
            patch.update(state="closed", state_reason=changes["close"])
        try:
            if patch:
                session.send("PATCH", issue, patch)
            for other in changes.get("block", []):
                session.send("POST", _blockers_path(session, number),
                             {"issue_id": other["id"]})
            for other in changes.get("unblock", []):
                session.send("DELETE", f"{_blockers_path(session, number)}/{other['id']}")
            if "comment" in changes:
                session.send("POST", f"{issue}/comments", {"body": changes["comment"]})
        except github_sync.GitHubError as exc:
            raise PublishRefused(
                f"GitHub stopped the change, and part of it may be written: {exc}. Show "
                f"the change again to see what is left.") from None
        record["applied_by"] = who
        tracker.save_issue_record(_CHANGES, record)

    parts = {"title": "title", "body": "text", "assignees": "assignee", "block": "blocked by",
             "close": "closed", "comment": "comment"}
    done = ", ".join(word for key, word in parts.items() if key in changes)
    return f"Updated {record['repo']}#{record['number']}: {done}."
