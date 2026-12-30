"""Install eng-crew's user skills for Claude Code (``eng-crew install-skills``).

These are skills for a person's own session, shipped in ``eng_crew/user_skills``
— not the prompt templates in ``.claude/skills``, which eng-crew renders itself.
The sessions eng-crew starts load project settings only, so no build sees them.

A file the person changed is never overwritten: the hash of each installed file
is kept beside it, and only a file that still has that hash is updated.
"""
from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator
from pathlib import Path

SOURCE_DIR = Path(__file__).resolve().parent / "user_skills"
_MANIFEST = ".eng-crew-installed.json"

CURRENT, MISSING, OUTDATED, CHANGED = "current", "missing", "outdated", "changed"


def default_target() -> Path:
    """Claude Code's personal skills folder."""
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base).expanduser() if base else Path.home() / ".claude") / "skills"


def _lf(data: bytes) -> bytes:
    """Line endings are not a change a person made: a checkout may convert them."""
    return data.replace(b"\r\n", b"\n")


def _digest(data: bytes) -> str:
    return hashlib.sha256(_lf(data)).hexdigest()


def _files(target: Path) -> Iterator[tuple[Path, str, Path, bytes, str, dict[str, str]]]:
    """Every shipped skill file beside its installed copy, changing nothing:
    the skill's folder, the file's name in it, the installed path, the shipped
    bytes, the outcome :func:`install` gives it and the recorded hashes."""
    for skill in sorted(p for p in SOURCE_DIR.iterdir() if p.is_dir()):
        folder = target / skill.name
        try:
            known = dict(json.loads((folder / _MANIFEST).read_text(encoding="utf-8")))
        except (OSError, ValueError):
            known = {}
        for source in sorted(p for p in skill.rglob("*") if p.is_file()):
            name = source.relative_to(skill).as_posix()
            data = _lf(source.read_bytes())
            path = folder / name
            current = path.read_bytes() if path.exists() else None
            if current is not None and _lf(current) == data:
                outcome = "unchanged"
            elif current is None:
                outcome = "installed"
            elif known.get(name) == _digest(current):
                outcome = "updated"
            else:
                outcome = "kept"
            yield folder, name, path, data, outcome, known


def install(target: Path | None = None) -> list[tuple[Path, str]]:
    """Copy the skills into ``target``. Returns each file with what happened:
    "installed", "updated", "unchanged" or "kept"."""
    target = Path(target) if target else default_target()
    done: list[tuple[Path, str]] = []
    records: dict[Path, dict[str, str]] = {}
    for folder, name, path, data, outcome, known in _files(target):
        known = records.setdefault(folder, known)
        if outcome in ("installed", "updated"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        if outcome != "kept":
            known[name] = _digest(data)
        done.append((path, outcome))
    for folder, known in records.items():
        folder.mkdir(parents=True, exist_ok=True)
        (folder / _MANIFEST).write_text(json.dumps(known, indent=2), encoding="utf-8")
    return done


#: What a skill is when its files differ; the first of these that any file is wins.
_STATES = (("kept", CHANGED), ("updated", OUTDATED), ("installed", OUTDATED))


def status(target: Path | None = None) -> list[tuple[str, Path, str]]:
    """Each shipped skill with its folder and whether it is :data:`CURRENT`,
    :data:`MISSING`, :data:`OUTDATED` or :data:`CHANGED` by the person. Writes
    nothing."""
    target = Path(target) if target else default_target()
    found: dict[Path, set[str]] = {}
    for folder, _name, _path, _data, outcome, _known in _files(target):
        found.setdefault(folder, set()).add(outcome)
    result = []
    for folder, outcomes in found.items():
        if outcomes == {"installed"}:
            state = MISSING
        else:
            state = next((s for o, s in _STATES if o in outcomes), CURRENT)
        result.append((folder.name, folder, state))
    return result
