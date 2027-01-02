"""Which tests a failed check names, as a short record a person can read.

The verification gate keeps one line, "FAILED (pytest)", for a failed run. This
module reads the failed test names from a check's output and turns them into the
record the run keeps: a bounded list for each failed check, with the number of
names it left out, or the end of the output when no name can be read. It decides
nothing about pass or fail.

An entry is ``{"check": str, "names": [str], "left_out": int, "end": str}``.
"""
from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .verify import CheckResult

Entry = dict[str, Any]

MAX_NAMES = 20
MAX_NAME_CHARS = 200
#: The whole record as text.
MAX_TEXT_CHARS = 2000
#: The end of the output, for a check that names no test.
MAX_END_CHARS = 600
MAX_END_LINES = 15
#: How much of a check's raw output is kept to take that end from.
KEPT_END_CHARS = 4000
#: An end is not cut below this while there is a name that can be left out.
_MIN_END_CHARS = 200

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_SHORT_SUMMARY = re.compile(r"^=+ short test summary info =+\s*$")
_SUMMARY_LINE = re.compile(r"^(?:FAILED|ERROR) (.+)$")
#: pytest's lines while it runs (verbose and xdist), for a run with no summary,
#: such as one stopped at its time limit.
_RUNNING_LINES = (
    re.compile(r"^(?:\[gw\d+\] \[\s*\d+%\] )?(?:FAILED|ERROR) (\S+::\S.*?)\s*$"),
    re.compile(r"^(\S+::.+?) (?:FAILED|ERROR)(?:\s+\[\s*\d+%\])?\s*$"),
)
_CARGO = (
    re.compile(r"^test (\S+) \.\.\. FAILED\s*$"),
    re.compile(r"^---- (\S+) stdout ----\s*$"),
)
_GO = re.compile(r"^\s*--- FAIL: (\S+)")
_NODE = (
    re.compile("^\\s*\u25cf (?!Console\\b|Test suite failed)(.+?)\\s*$"),   # jest
    re.compile(r"^\s*FAIL\s+(\S.*? > .+?)\s*$"),                             # vitest
    re.compile(r"^\s*not ok \d+ - (.+?)\s*$"),                               # TAP
)


def _node_id(rest: str) -> str:
    """The test id of a summary line, without the " - message" after it.

    A parameter may hold " - " itself, so only one outside brackets ends the id.
    """
    depth = 0
    for at, char in enumerate(rest):
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
        elif depth <= 0 and rest.startswith(" - ", at):
            return rest[:at].strip()
    head, mark, _ = rest.partition("] - ")
    return (head + "]" if mark else rest).strip()


def _pytest(lines: list[str]) -> list[str]:
    starts = [i for i, line in enumerate(lines) if _SHORT_SUMMARY.match(line)]
    if not starts:
        return [m[1] for line in lines for pattern in _RUNNING_LINES
                if (m := pattern.match(line))]
    ids = (_node_id(m[1]) for line in lines[starts[-1] + 1:]
           if (m := _SUMMARY_LINE.match(line)))
    # A line of a long message can start with ERROR too; a test id names a file.
    return [i for i in ids if "::" in i or re.fullmatch(r"\S+\.\w+", i)]


def _cargo(lines: list[str]) -> list[str]:
    names = []
    listing = False
    for line in lines:
        names += [m[1] for pattern in _CARGO if (m := pattern.match(line))]
        if line.strip() == "failures:":
            listing = True
        elif listing and (m := re.match(r"^ {4}(\S+)$", line)):
            names.append(m[1])
        elif line.strip():
            listing = False
    return names


def _go(lines: list[str]) -> list[str]:
    return [m[1] for line in lines if (m := _GO.match(line))]


def _node(lines: list[str]) -> list[str]:
    return [m[1] for line in lines for pattern in _NODE if (m := pattern.match(line))]


_PARSERS = {"pytest": _pytest, "cargo test": _cargo, "go test": _go, "npm test": _node}


def names_in(check: str, output: str) -> list[str]:
    """The failed tests a check's output names, in order, or [] when it cannot
    be read."""
    parser = _PARSERS.get(check)
    if not parser:
        return []
    return list(dict.fromkeys(parser(_ANSI.sub("", output or "").splitlines())))


def redact(text: str, project_path: str) -> str:
    """``text`` with no colour codes, no token and no value from a ``.env``."""
    from . import console, github_remote

    plain = _ANSI.sub("", str(text or ""))
    return github_remote.redact(console.redact(plain, console.secret_values(project_path)))


def record(results: list[CheckResult], project_path: str) -> list[Entry]:
    """The entries for the failed checks in ``results``, redacted and bounded."""
    from . import console, github_remote, verify

    secrets = console.secret_values(project_path)

    def clean(text: str) -> str:
        return github_remote.redact(console.redact(_ANSI.sub("", text), secrets))

    entries: list[Entry] = []
    room = MAX_NAMES
    for result in results:
        if result.status != verify.FAILED:
            continue
        names = []
        for name in result.failed_names:
            name = clean(name)
            names.append(name if len(name) <= MAX_NAME_CHARS
                         else name[:MAX_NAME_CHARS - 1] + "…")
        end = ""
        if not names:
            tail = clean(result.output_end or result.output).strip()
            end = "\n".join(tail.splitlines()[-MAX_END_LINES:])[-MAX_END_CHARS:]
        shown = names[:room]
        room -= len(shown)
        entries.append({"check": result.name, "names": shown,
                        "left_out": len(names) - len(shown), "end": end})
    return _fit(entries, MAX_TEXT_CHARS)


def _render(entries: list[Entry]) -> str:
    lines = []
    for entry in entries:
        if entry["names"] or entry["left_out"]:
            lines.append(f"Failed tests ({entry['check']}):")
            lines += [f"- {name}" for name in entry["names"]]
            left = entry["left_out"]
            if left:
                lines.append(f"[{left} more failed test{'s' if left != 1 else ''} not shown]")
        else:
            lines.append(f"{entry['check']}: no failed test name could be read. "
                         "The end of its output:")
            # Indented, so no line of output reads as one of the gate's own.
            lines += [f"  {line}" for line in entry["end"].splitlines()]
    return "\n".join(lines)


def _fit(entries: list[Entry], limit: int) -> list[Entry]:
    """Copies of ``entries`` whose text is at most ``limit`` characters where
    that can be done: long ends are cut first, then names are left out."""
    entries = [{**e, "names": list(e["names"])} for e in entries]

    def over() -> int:
        return len(_render(entries)) - limit

    def cut_ends(floor: int) -> None:
        while entries and over() > 0:
            longest = max(entries, key=lambda e: len(e["end"]))
            if len(longest["end"]) <= floor:
                return
            keep = max(floor, len(longest["end"]) - over())
            longest["end"] = longest["end"][-keep:] if keep else ""

    cut_ends(_MIN_END_CHARS)
    for entry in reversed(entries):
        while entry["names"] and over() > 0:
            entry["names"].pop()
            entry["left_out"] += 1
    cut_ends(0)
    return entries


def as_text(entries: list[Entry], limit: int = MAX_TEXT_CHARS) -> str:
    """The record as text of at most ``limit`` characters; "" for no entries."""
    return _render(_fit(entries, limit))[:max(limit, 0)]


def dumps(entries: list[Entry]) -> str:
    """The value the run row stores; "" when no check failed."""
    return json.dumps(entries) if entries else ""


def load(value: Any) -> list[Entry]:
    """The entries a run row holds, or [] when it holds none."""
    try:
        data = json.loads(value) if value else []
        return [{"check": str(e["check"]), "names": [str(n) for n in e["names"]],
                 "left_out": int(e["left_out"]), "end": str(e["end"])} for e in data]
    except (ValueError, TypeError, KeyError):
        return []
