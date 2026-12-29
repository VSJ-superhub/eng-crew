"""The line in a run's commit that says which run wrote it.

``Run <id> - <outcome> [eng-crew:<marker>].``

Run ids count up per database, so two computers that build one shared
repository both write "Run 12". The marker is random, stored with the run
(``runs.commit_marker``), and is what identifies it; the id and the outcome
are there for people. A run recorded before markers has none stored and keeps
the old ``Run <id> - <outcome>.`` line.

Standard library only: scripts/eval_file_map.py reads these lines without
opening eng-crew's database.
"""
from __future__ import annotations

import re
import secrets

#: Hex characters in a marker: 96 random bits, so two never collide. Short
#: enough that the whole line stays under the 72 columns at which a squash
#: merge may wrap a commit body.
_HEX_CHARS = 24

_MARKED = re.compile(rf"\[eng-crew:[0-9a-f]{{{_HEX_CHARS}}}\]")


def new_marker() -> str:
    """Random, so it can say nothing about the computer or the person."""
    return secrets.token_hex(_HEX_CHARS // 2)


def commit_line(run_id: int, outcome: str, marker: str = "") -> str:
    tag = f" [eng-crew:{marker}]" if marker else ""
    return f"Run {run_id} - {outcome}{tag}."


def search_pattern(run_id: int, marker: str = "") -> str:
    """The extended regex that asks git for the commits that may be a run's.

    For a marked run, its marker and nothing else. For an unmarked one, the id,
    followed by a non-digit or the end so that ``Run 7`` is not ``Run 77``;
    :func:`matches` then drops the lines that belong to a marked run.
    """
    if marker:
        return f"eng-crew:{marker}"
    return rf"Run {int(run_id)}([^0-9]|$)"


def matches(message: str, run_id: int, marker: str = "") -> bool:
    """Whether this commit message carries this run's work."""
    if marker:
        return f"[eng-crew:{marker}]" in (message or "")
    pattern = search_pattern(run_id)
    return any(re.search(pattern, line) and not _MARKED.search(line)
               for line in (message or "").splitlines())
