"""eng-crew's skills for a person's own Claude Code sessions.

They ship inside the package (``claude_skills/``), apart from the prompt
templates in ``.claude/skills`` that eng-crew's own agents read.
``eng-crew install-skills`` copies them into the person's Claude Code folder.
A skill holds no rule: it says which eng-crew tool or command to call.

A file the person changed is never overwritten. Beside each installed file is
the hash of what eng-crew wrote; only a file that still matches it takes a
newer version.
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

SOURCE = Path(__file__).resolve().parent / "claude_skills"

#: The file beside an installed skill that holds what eng-crew wrote.
MARK = ".eng-crew-installed"


@dataclass
class Installed:
    name: str
    path: Path
    state: str      # installed | updated | current | kept


def claude_dir() -> Path:
    """Claude Code's own folder: ``CLAUDE_CONFIG_DIR``, else ``~/.claude``."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()


def _digest(data: bytes) -> str:
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def install() -> list[Installed]:
    """Copy each shipped skill into the person's Claude Code folder."""
    results = []
    for source in sorted(SOURCE.glob("*/SKILL.md")):
        name = source.parent.name
        content = source.read_bytes().replace(b"\r\n", b"\n")
        target = claude_dir() / "skills" / name / "SKILL.md"
        mark = target.parent / MARK
        if target.exists():
            present = _digest(target.read_bytes())
            wrote = mark.read_text(encoding="utf-8").strip() if mark.is_file() else ""
            if present == _digest(content):
                state = "current"
            elif present == wrote:
                state = "updated"
            else:
                state = "kept"
        else:
            state = "installed"
        if state in ("installed", "updated"):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            mark.write_text(_digest(content), encoding="utf-8")
        results.append(Installed(name, target, state))
    return results
