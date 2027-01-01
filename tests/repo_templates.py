"""Git repositories for tests: build each one once, then copy its directory.

``git init``, ``config``, ``add``, ``commit`` and ``push`` each start a program,
and on Windows that is most of a test's time. A template is built by the first
test of a session that asks for it (each pytest-xdist worker is a session of its
own) and every test gets a copy, so no test can see another's changes, in any
order. A copy's config names the copy, never the template: a ``url.insteadOf``
rewrite holds the absolute path of the bare origin.

A template must not hold a linked worktree: the links between it and its
repository are absolute paths in files this module does not rewrite.
"""
from __future__ import annotations

import atexit
import os
import shutil
import stat
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")

_built: dict[str, tuple[Path, Any]] = {}


def _remove(path: Path) -> None:
    def writable(func: Callable[[str], object], name: str, _exc: object) -> None:
        os.chmod(name, stat.S_IWRITE)       # git's objects are read-only
        func(name)

    shutil.rmtree(path, onerror=writable)


def copy(key: str, build: Callable[[Path], T], into: Path) -> T:
    """Put the template ``key`` into ``into`` and return what ``build`` returned.

    ``build`` makes the repositories inside the empty directory it is given. It
    runs once for a session, so it must depend on nothing a test can change.
    """
    if key not in _built:
        template = Path(tempfile.mkdtemp(prefix="engcrew_template_")).resolve()
        atexit.register(_remove, template)
        result = build(template)
        # The sample hooks are a dozen files that every copy would pay for.
        for sample in template.rglob("*.sample"):
            sample.unlink()
        _built[key] = (template, result)
    template, result = _built[key]
    shutil.copytree(template, into, dirs_exist_ok=True)
    for config in into.rglob("config"):
        text = config.read_bytes()
        moved = text.replace(template.as_posix().encode(), into.resolve().as_posix().encode())
        if moved != text:
            config.write_bytes(moved)
    return result


def read_ref(repo: Path, name: str = "HEAD") -> str:
    """What ``name`` holds, read from the files, with no ``git rev-parse``.

    ``repo`` is a checkout or a bare repository (not a linked worktree). A
    symbolic ref is followed to its commit.
    """
    git_dir = repo / ".git" if (repo / ".git").is_dir() else repo
    loose = git_dir / name
    if loose.is_file():
        value = loose.read_text(encoding="utf-8").strip()
        return read_ref(repo, value[5:]) if value.startswith("ref: ") else value
    packed = git_dir / "packed-refs"
    if packed.is_file():
        for line in packed.read_text(encoding="utf-8").splitlines():
            sha, _, ref = line.partition(" ")
            if ref == name:
                return sha
    raise KeyError(f"{repo} has no ref {name}")


def head_branch(repo: Path) -> str:
    """The branch the checkout is on, as ``rev-parse --abbrev-ref HEAD`` says it."""
    value = (repo / ".git" / "HEAD").read_text(encoding="utf-8").strip()
    return value.removeprefix("ref: refs/heads/") if value.startswith("ref: ") else "HEAD"
