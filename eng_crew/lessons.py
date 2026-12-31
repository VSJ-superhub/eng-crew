"""A difficult ticket leaves one lesson for the team, in its own pull request.

The retro (:mod:`eng_crew.retro`) stays in one person's tracker. A team shares a
repository, and every teammate and every build reads its ``CLAUDE.md``. So the
lesson is one line in the "Lessons learned" section of that file, committed on
top of the ticket's pull request branch (:mod:`eng_crew.pull_requests`). The
person who merges the pull request approves the lesson. The default branch and
the person's checkout are never written.

  - **Only a real problem.** A failed build, a repair pass or a request for
    changes. A clean ticket costs no model call. A person can write the lesson
    instead (:func:`set_by_hand`).
  - **One cheap call with no tools**, charged to the ticket, inside its budget.
  - **Checked before it is committed** (:func:`problems`): the line becomes
    prompt text for the builds of every teammate.
  - **Two open pull requests both merge.** Each appends at the same place, so
    git reports a conflict, and GitHub honours no merge driver. When that is the
    only conflict, :func:`keep_both` merges the default branch into the pull
    request branch and keeps both lines.
  - **It stops nothing.** A failure is a note on the ticket.

Where a lesson is stored is decided here alone, so another store can be added.
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import subprocess
import tempfile
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import github_publish, github_sync, hooks, models, prompts, tickets, tracker
from .github_remote import GitHubError, redact

log = logging.getLogger(__name__)

#: Who the ticket history credits. One of :data:`eng_crew.tickets.ROBOTS`.
ACTOR = "lesson"
NOTE_PREFIX = "lesson:"

FILE = "CLAUDE.md"
HEADING = "Lessons learned"
MAX_LESSONS = 30
MAX_CHARS = 200

WRITER_PROVIDER = "claude_cli"
WRITER_MODEL = models.HAIKU
WRITER_EFFORT = "low"
WRITER_ROLE = "lesson_writer"
_EVENT_IDX = -1
_MAX_EVIDENCE_CHARS = 8000

_HAND_KEY = "lesson.hand:"          # + ticket id: a person's lesson
_DRAFT_KEY = "lesson.run:"          # + run id: the model's answer, asked once


class Refused(ValueError):
    """A lesson eng-crew will not store, and why, in words for a person."""


@dataclass
class Outcome:
    """What a pull request carries: its head commit, and the text about a lesson."""
    tip: str
    body: str = ""


# ── The section ──────────────────────────────────────────────────────────────

_HEADING_LINE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)[ \t#]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_ITEM = re.compile(r"^(?:[-*+]|\d{1,3}[.)])[ \t]+(.*?)\s*$")


def _section(lines: list[str]) -> tuple[int, int] | None:
    """(heading line, line after the section), or None when there is none."""
    fence, start, level = "", None, 0
    for index, line in enumerate(lines):
        text = line.rstrip("\r\n").lstrip("\ufeff")
        marker = _FENCE.match(text)
        if fence:
            if marker and marker.group(1).startswith(fence):
                fence = ""
            continue
        if marker:
            fence = marker.group(1)
            continue
        heading = _HEADING_LINE.match(text)
        if not heading:
            continue
        if start is None:
            if heading.group(2).casefold() == HEADING.casefold():
                start, level = index, len(heading.group(1))
        elif len(heading.group(1)) <= level:
            return start, index
    return None if start is None else (start, len(lines))


def entries(text: str) -> list[str]:
    """The lessons in the section of this ``CLAUDE.md`` text."""
    lines = text.splitlines(keepends=True)
    found = _section(lines)
    if not found:
        return []
    return [item.group(1) for line in lines[found[0] + 1:found[1]]
            if (item := _ITEM.match(line.rstrip("\r\n")))]


def _normalized(lesson: str) -> str:
    plain = re.sub(r"[`*\"']", "", lesson).casefold()
    return " ".join(plain.split()).rstrip(" .!;:")


def _has(listed: Iterable[str], lesson: str) -> bool:
    return _normalized(lesson) in {_normalized(item) for item in listed}


def append(text: str, lesson: str) -> str:
    """``text`` with one more lesson. Every other byte stays as it was."""
    eol = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    found = _section(lines)
    item = f"- {lesson}{eol}"
    if not found:
        if text and not text.endswith(("\n", "\r")):
            text += eol
        if text.lstrip("\ufeff") and not text.endswith(eol + eol):
            text += eol
        return f"{text}## {HEADING}{eol}{eol}{item}"
    start, end = found
    last = max(i for i in range(start, end) if lines[i].strip())
    if not lines[last].endswith(("\n", "\r")):
        lines[last] += eol
    lines[last + 1:last + 1] = [item] if last > start else [eol, item]
    return "".join(lines)


def _filled(lines: list[str]) -> list[str]:
    """The lines that are not blank; the line end of the last one is left out."""
    filled = [line for line in lines if line.strip()]
    return filled[:-1] + [filled[-1].rstrip("\r\n")] if filled else []


def _without(text: str, added: list[str], base: str) -> str:
    """``text`` without the lessons it added to ``base``.

    What :func:`append` put around them goes too: a blank line or a line end
    left behind is a change in the place where the other lesson was added, and
    so a conflict.
    """
    lines = text.splitlines(keepends=True)
    found = _section(lines)
    if not found:
        return text
    start, end = found
    drop = {i for i in range(start + 1, end)
            if (item := _ITEM.match(lines[i].rstrip("\r\n"))) and _has(added, item.group(1))}
    kept = [line for i, line in enumerate(lines) if i not in drop]
    end -= len(drop)
    section, tail = kept[start:end], kept[end:]
    eol = "\r\n" if "\r\n" in text else "\n"
    base_lines = base.splitlines(keepends=True)
    was = _section(base_lines)
    if was:
        before = base_lines[was[0]:was[1]]
        if _filled(section) == _filled(before):
            section = before
            if tail and not section[-1].endswith(("\n", "\r")):
                section = [*section[:-1], section[-1] + eol, eol]
        return "".join(kept[:start] + section + tail)
    if any(line.strip() for line in section[1:]):
        return "".join(kept)
    # The section is new and now empty: take its heading away too.
    head = "".join(kept[:start]).rstrip("\r\n")
    if tail:
        return head + (eol + eol if head else "") + "".join(tail)
    ending = base[len(base.rstrip("\r\n")):]
    if _filled(kept[:start])[-1:] == _filled(base_lines)[-1:]:
        return head + ending
    return head + (eol if head else "")


# ── Git, with exact bytes and no checkout ────────────────────────────────────

def _git(path: str, *args: str, stdin: bytes | None = None,
         env: dict[str, str] | None = None, ok: tuple[int, ...] = (0,)) -> tuple[int, str]:
    done = subprocess.run(
        ["git", *args], cwd=Path(path).expanduser(), env=env, capture_output=True,
        # Under the stdio MCP server, this process's stdin carries the protocol.
        input=stdin, stdin=subprocess.DEVNULL if stdin is None else None,
    )
    if done.returncode not in ok:
        error = done.stderr.decode("utf-8", "replace").strip()
        raise OSError(error or f"git {args[0]} failed")
    return done.returncode, done.stdout.decode("utf-8", "surrogateescape")


def _entry(path: str, tree: str) -> tuple[str, str] | None:
    """(mode, blob) of ``CLAUDE.md`` in a commit or tree, or None when absent."""
    listed = _git(path, "ls-tree", tree, "--", FILE)[1].split()
    if not listed:
        return None
    if listed[0] not in ("100644", "100755"):
        raise OSError(f"{FILE} is not a regular file")
    return listed[0], listed[2]


def _read(path: str, ref: str) -> str | None:
    found = _entry(path, ref)
    return _git(path, "cat-file", "blob", found[1])[1] if found else None


def _commit_file(path: str, tree: str, parents: list[str], text: str, message: str,
                 *, like: str, author: tuple[str, str] | None = None) -> str:
    """A commit of ``tree`` with ``CLAUDE.md`` set to ``text``.

    Dates (and the author, unless given) come from the commit ``like``, so a
    repeat makes the same commit. No checkout and no index of the person's is used.
    """
    mode = (_entry(path, tree) or ("100644", ""))[0]
    blob = _git(path, "hash-object", "-w", "--stdin", "--no-filters",
                stdin=text.encode("utf-8", "surrogateescape"))[1].strip()
    with tempfile.TemporaryDirectory() as scratch:
        index = {**os.environ, "GIT_INDEX_FILE": str(Path(scratch) / "index")}
        _git(path, "read-tree", tree, env=index)
        _git(path, "update-index", "--add", "--cacheinfo", f"{mode},{blob},{FILE}", env=index)
        new_tree = _git(path, "write-tree", env=index)[1].strip()
    an, ae, ad, cn, ce, cd = _git(
        path, "log", "-1", "--format=%an%x00%ae%x00%aI%x00%cn%x00%ce%x00%cI", like
    )[1].rstrip("\n").split("\0")
    if author:
        an, ae = cn, ce = author
    env = {**os.environ, "GIT_AUTHOR_NAME": an, "GIT_AUTHOR_EMAIL": ae, "GIT_AUTHOR_DATE": ad,
           "GIT_COMMITTER_NAME": cn, "GIT_COMMITTER_EMAIL": ce, "GIT_COMMITTER_DATE": cd}
    return _git(path, "commit-tree", new_tree, *[a for p in parents for a in ("-p", p)],
                stdin=(message + "\n").encode("utf-8"), env=env)[1].strip()


def keep_both(path: str, head: str, default: str) -> str | None:
    """A merge of ``default`` into ``head`` that keeps the lessons of both.

    None when the two do not conflict, or when the conflict is more than two
    lists of lessons: that one is for a person.
    """
    code, out = _git(path, "merge-tree", "--write-tree", "--name-only", head, default,
                     ok=(0, 1))
    if code == 0:
        return None
    tree, *rest = out.splitlines()
    conflicted = rest[:rest.index("")] if "" in rest else rest
    if conflicted != [FILE]:
        return None
    base_commit = _git(path, "merge-base", head, default)[1].strip()
    base = _read(path, base_commit) or ""
    ours, theirs = _read(path, head), _read(path, default)
    if ours is None or theirs is None:
        return None
    added = [item for item in entries(ours) if not _has(entries(base), item)]
    if not added:
        return None

    # Everything but the new lessons must merge by itself.
    mine = _without(ours, added, base)
    merged = theirs
    if mine != base:
        with tempfile.TemporaryDirectory() as scratch:
            files = []
            for name, text in (("ours", mine), ("base", base), ("theirs", theirs)):
                files.append(Path(scratch) / name)
                files[-1].write_bytes(text.encode("utf-8", "surrogateescape"))
            code, merged = _git(path, "merge-file", "-p", *map(str, files),
                                ok=tuple(range(128)))
        if code:
            return None
    for lesson in added:
        if not _has(entries(merged), lesson):
            merged = append(merged, lesson)
    default_sha = _git(path, "rev-parse", f"{default}^{{commit}}")[1].strip()
    return _commit_file(
        path, tree, [head, default_sha], merged,
        "eng-crew: keep the lessons of both pull requests", like=default_sha,
        # Nobody's own address: whoever merges the pull request did not write it.
        author=("eng-crew", "eng-crew@localhost"),
    )


def mergeable(path: str, head: str, default: str) -> str:
    """:func:`keep_both` where it applies, else ``head``. Never raises."""
    try:
        return keep_both(path, head, default) or head
    except Exception as exc:
        log.warning("could not merge the lessons of %s: %s", path, redact(str(exc)))
        return head


# ── What must not be in a lesson ─────────────────────────────────────────────

_MENTION = re.compile(r"@(?=[\w~./\\])")
_PROMPT_WINDOW = 60


def _clean(text: Any) -> str:
    """The lesson without the spaces and the list marker around it."""
    return re.sub(r"^(?:[-*+]|\d{1,3}[.)])[ \t]+", "", str(text or "").strip())


def _repeats_prompt(lesson: str, project_path: str) -> bool:
    """A piece of a long prompt line, which the whole-line check does not see."""
    flat = " ".join(lesson.split()).casefold()
    windows = [flat[i:i + _PROMPT_WINDOW]
               for i in range(max(0, len(flat) - _PROMPT_WINDOW + 1))]
    mine = tracker.project_path_key(project_path)
    for row in tracker.all_ticket_texts():
        description = str(row["description"] or "")
        imported = json.loads(row["imported"] or "{}").get("description")
        if tracker.project_path_key(row["project_path"]) == mine and imported == description:
            continue                                        # GitHub's own words
        text = " ".join(description.split()).casefold()
        if len(flat) >= _PROMPT_WINDOW and any(w in text for w in windows):
            return True
    return False


def problems(lesson: str, project_path: str) -> list[str]:
    """Why this text must not become a lesson of this project. Empty when it may."""
    if not lesson:
        return ["it is empty"]
    if len(lesson.splitlines()) > 1:
        return ["it is more than one line"]
    found = []
    if len(lesson) > MAX_CHARS:
        found.append(f"it is longer than {MAX_CHARS} characters")
    if any(unicodedata.category(char) in ("Cc", "Cf") for char in lesson):
        found.append("it holds hidden characters")
    if "<!--" in lesson or "-->" in lesson:
        found.append("it holds an HTML comment")
    if lesson.startswith("#"):
        found.append("it is a heading")
    if _MENTION.search(lesson):
        found.append("it holds a mention")
    found += github_publish.leaks([lesson], project_path)
    if _repeats_prompt(lesson, project_path):
        found.append("it repeats the agent prompt of a ticket")
    return list(dict.fromkeys(found))


# ── What the ticket's history shows ──────────────────────────────────────────

#: A crash that says more about one computer than about the project.
_ONE_COMPUTER = re.compile(
    r"timed? ?out|command not found|not recognized as|not installed|could not launch"
    r"|not logged in|/login|sign(?:ed)?[ -]?in|authenticat|unauthori[sz]ed|\b401\b"
    r"|api[ _-]?key|credit balance|ECONN|ENOTFOUND|network|connection (?:refused|reset|error)"
    r"|could not make a worktree|interrupted", re.IGNORECASE)
#: The gate ran the project's checks, so the text around these is about the work.
_GATE_MARKS = ("[VERIFICATION FAILED]", "[RED]", "[UNTESTED]", "[TEST LOCK]")


def _stamp(value: Any) -> str:
    return str(value or "").replace("T", " ").rstrip("Z")


def _tail(text: Any, limit: int) -> str:
    return str(text or "").strip()[-limit:]


def _evidence(ticket_id: int) -> list[str]:
    """What shows that the ticket was difficult. Empty for a clean ticket."""
    from . import review, triage
    from .agents.verifier import ENVIRONMENT_EVENT, TEST_LOCK_EVENT

    events = tickets.events(ticket_id)
    runs = tracker.get_ticket_runs(ticket_id)
    found: list[str] = []
    gate_notes: list[str] = []
    for index, run in enumerate(runs):
        rows = tracker.get_run_events(run["id"])
        if any(r["agent_name"] == ENVIRONMENT_EVENT for r in rows):
            continue
        # Only "failed": a `usage_limit` or `resumed` run is a pause.
        if run.get("status") == "failed":
            after = _stamp(run.get("started_at"))
            before = _stamp(runs[index + 1]["started_at"]) if index + 1 < len(runs) else "9"
            diagnoses = [str(e["note"]) for e in events
                         if e.get("actor") == triage.ACTOR
                         and after <= _stamp(e.get("created_at")) <= before]
            summary = str(run.get("final_summary") or "")
            if (diagnoses and diagnoses[-1].startswith(f"{triage.NOTE_PREFIX} environment")
                    or not any(mark in summary for mark in _GATE_MARKS)
                    and _ONE_COMPUTER.search(summary)):
                continue
            found.append(f"A build failed: {_tail(summary, 1500)}")
            found += [_tail(note, 500) for note in diagnoses[-1:]]
        for row in rows:
            name = str(row["agent_name"])
            if name.startswith("verify_repair_"):
                found.append(f"A repair pass was needed: {_tail(row['result_text'], 800)}")
            elif name in ("verify_red_phase", TEST_LOCK_EVENT):
                gate_notes.append(f"The gate found: {_tail(row['result_text'], 500)}")
    changes = f"{review.NOTE_PREFIX} {review.CHANGES_REQUESTED}"
    found += [f"The reviewer asked for changes: {_tail(e['note'][len(changes):], 1000)}"
              for e in events
              if e.get("actor") == review.REVIEWER_ACTOR
              and str(e.get("note") or "").startswith(changes)]
    # In warn mode the gate leaves a note on a build that passed: it can explain
    # a problem, but it is not one.
    return found + gate_notes if found else []


# ── The one model call ───────────────────────────────────────────────────────

def _draft(ticket: dict[str, Any], run_id: int, evidence: list[str],
           existing: list[str], remaining_usd: float) -> str:
    """The model's lesson, or "" when it says there is none. Raises on failure."""
    from .agents.base import BaseAgent
    from .review import SANDBOX_KWARGS

    text = redact("\n\n".join(evidence))[-_MAX_EVIDENCE_CHARS:]
    prompt = prompts.render(
        "write-lesson", nonce=secrets.token_hex(8), max_chars=MAX_CHARS,
        title=tickets.display_name(ticket), summary=tickets.display_summary(ticket),
        criteria=tickets.criteria_of(ticket), evidence=text,
        existing="\n".join(f"- {item}" for item in existing) or "(none)",
    )
    result = BaseAgent().call(
        prompt, role=WRITER_ROLE, run_id=run_id, subtask_idx=_EVENT_IDX,
        override={"provider": WRITER_PROVIDER, "model": WRITER_MODEL},
        # Run outside any project: the list it needs is in the prompt.
        extra={**SANDBOX_KWARGS, "effort": WRITER_EFFORT, "cwd": tempfile.gettempdir(),
               "max_budget_usd": remaining_usd},
    )
    tracker.recalculate_run_cost(run_id)
    match = re.search(r"\{[\s\S]*\}", result.text or "")
    answer = json.loads(match.group(0))["lesson"] if match else False
    if answer is None:
        return ""
    if not isinstance(answer, str):
        raise ValueError("the model gave no usable answer")
    return _clean(answer)


# ── For the pull request ─────────────────────────────────────────────────────

def _note(ticket_id: int, text: str) -> None:
    """Once: a retry of the same pull request finds the same thing again."""
    note = f"{NOTE_PREFIX} {text}"
    if not any(str(e.get("note")) == note for e in tickets.events(ticket_id)):
        tickets.note(ticket_id, ACTOR, note)


def _listed(path: str, *refs: str) -> list[str]:
    """The lessons of these commits together, each one once."""
    found: dict[str, str] = {}
    for ref in refs:
        for item in entries(_read(path, ref) or ""):
            found.setdefault(_normalized(item), item)
    return list(found.values())


def _add(ticket: dict[str, Any], run: dict[str, Any], tip: str, base: str,
         settings: Any) -> Outcome:
    from . import budget, pull_requests

    ticket_id, path = int(ticket["id"]), str(ticket["project_path"])
    by_hand = tracker.get_app_state(f"{_HAND_KEY}{ticket_id}") or ""
    evidence = [] if by_hand else _evidence(ticket_id)
    if not by_hand and not evidence:
        return Outcome(tip)
    existing = _listed(path, base, tip)
    if len(existing) >= MAX_LESSONS:
        full = (f"`{FILE}` already has {len(existing)} lessons (the limit is {MAX_LESSONS}) "
                f"— delete old ones to make room")
        _note(ticket_id, f"not added — {full}")
        return Outcome(tip, f"No lesson was added: {full}.")

    lesson = by_hand
    if not lesson:
        key = f"{_DRAFT_KEY}{run['id']}"
        stored = tracker.get_app_state(key)
        if stored is None:
            state = budget.status(ticket_id, settings) or {}
            if state.get("exhausted"):
                _note(ticket_id, "not added — the ticket's budget is spent")
                return Outcome(tip)
            stored = _draft(ticket, int(run["id"]), evidence, existing,
                            state.get("remaining_usd", 0.0))
            tracker.set_app_state(key, stored)
        lesson = stored
        if not lesson:
            return Outcome(tip)

    wrong = problems(lesson, path)
    if not wrong and _has(existing, lesson):
        wrong = ["it is already in the section"]
    if wrong:
        # The text itself is not repeated: it may be what must not be shown.
        _note(ticket_id, f"not added — {'; '.join(wrong)}")
        return Outcome(tip)

    new_tip = _commit_file(path, tip, [tip], append(_read(path, tip) or "", lesson),
                           f"eng-crew: add a lesson to {FILE}", like=tip)
    return Outcome(new_tip, (
        f"## Lesson for the team\n\nThis pull request adds this line to \"{HEADING}\" in "
        f"`{FILE}`. A merge approves it. Delete the line there if you do not want it.\n\n"
        f"- {pull_requests.defang(lesson)}"))


def for_pull_request(ticket: dict[str, Any], run: dict[str, Any], tip: str, base: str,
                     settings: Any) -> Outcome:
    """The head commit to push for this ticket, with its lesson. Never raises.

    ``tip`` is the run's work as it will be pushed and ``base`` the default branch.
    """
    try:
        return _add(ticket, run, tip, base, settings)
    except Exception as exc:
        reason = redact(" ".join(str(exc).split()))[:300]
        log.warning("no lesson for ticket %s: %s", ticket.get("id"), reason)
        _note(int(ticket["id"]), f"not added — {reason}")
        return Outcome(tip)


# ── By hand ──────────────────────────────────────────────────────────────────

def _refuse_open(ticket: dict[str, Any], path: str) -> None:
    """A lesson goes into a pull request that is not there yet."""
    from . import pull_requests

    run = tracker.get_ticket_run(int(ticket["id"])) or {}
    url = str(run.get("pr_url") or "")
    record = pull_requests.info(ticket)
    if not url and (record or run.get("pr_branch")):
        # An earlier build's, or one whose reply was lost: ask GitHub.
        try:
            session = github_sync._Session(path)
            found = [pull_requests._find(session, run["pr_branch"])
                     if run.get("pr_branch") else None]
            if record:
                found.append(session.api(f"repos/{session.repo.name}/pulls/{record['number']}"))
        except GitHubError as exc:
            raise Refused(f"could not ask GitHub about the pull request: {exc}") from None
        url = next((str(p["html_url"]) for p in found
                    if p and (p.get("state") == "open" or p.get("merged_at"))), "")
    if url:
        raise Refused(f"the pull request is already open ({url}) — edit the line in "
                      f"{FILE} on its branch")


def set_by_hand(ticket_id: int, text: str, actor: str) -> str:
    """A person's lesson for a ticket whose pull request is not open yet.

    It takes the place of the drafted one. Raises :class:`Refused`.
    """
    from . import pull_requests

    who = (actor or "").strip()
    if not who or who.lower() in tickets.ROBOTS:
        raise Refused(f"only a person can write a lesson — {actor!r} is not a person")
    if hooks.in_agent_session():
        raise Refused("only a person can write a lesson — this is an eng-crew agent session")
    ticket = tracker.get_backlog_item(ticket_id)
    if not ticket:
        raise Refused(f"no ticket {ticket_id}")
    path = str(ticket.get("project_path") or "")
    if not pull_requests.enabled(path):
        raise Refused("this project opens no pull requests, so a lesson has nowhere to go "
                      "(`eng-crew auto-pr <path> on`)")
    lesson = _clean(text)
    try:
        with pull_requests.lease(ticket_id):
            _refuse_open(ticket, path)
            wrong = problems(lesson, path)
            if wrong:
                raise Refused(f"eng-crew does not store this lesson: {'; '.join(wrong)}")
            base = github_sync.default_ref(path)
            existing = _listed(path, base) if base else []
            if _has(existing, lesson):
                raise Refused(f"that lesson is already in {FILE}")
            if len(existing) >= MAX_LESSONS:
                raise Refused(f"{FILE} already has {len(existing)} lessons (the limit is "
                              f"{MAX_LESSONS}) — delete old ones first")
            tracker.set_app_state(f"{_HAND_KEY}{ticket_id}", lesson)
            tickets.note(ticket_id, who, f"{NOTE_PREFIX} written by {who} — {lesson}")
    except pull_requests.Refused as exc:
        raise Refused(str(exc)) from None
    return lesson
