"""Which worktrees are in use right now.

A worktree a run has only just made is clean and fully merged, exactly like a
spent one, so nothing in git can tell the two apart. Whoever works in one says
so: it holds an OS file lock for as long as it works there. The lock file lives
under the repository's git directory, so every eng-crew process sees it,
whatever its data directory. The OS drops the lock when a process ends, however
it ends, so a crashed run holds nothing.

Anything that deletes a worktree takes the same lock first, so the check and the
delete cannot race a run. Not getting the lock — held, or impossible to tell —
always means "keep the directory".
"""
from __future__ import annotations

import hashlib
import logging
import os
import sys
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

#: Where the lock files are, under the repository's shared git directory.
CLAIMS_DIR = "eng-crew-claims"

_held: dict[str, Claim] = {}
_held_lock = threading.Lock()


if sys.platform == "win32":
    import msvcrt

    def _lock(fd: int) -> None:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _unlock(fd: int) -> None:
        # Explicitly: Windows releases a closed handle's locks "when it can".
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


def _key(worktree: str | Path) -> str:
    return os.path.normcase(str(Path(worktree).expanduser().resolve()))


def _lock_file(project_path: str | Path, worktree: str | Path) -> Path:
    from . import git_skill

    root = git_skill.repo_root(project_path)
    common = root / git_skill._git(["rev-parse", "--git-common-dir"], cwd=root)
    name = hashlib.sha1(_key(worktree).encode("utf-8", "surrogateescape")).hexdigest()
    return common / CLAIMS_DIR / f"{name}.lock"


class Claim:
    """One held lock. ``release`` is safe to call more than once."""

    def __init__(self, fd: int, lock_file: Path, worktree: Path) -> None:
        self._fd: int | None = fd
        self._lock_file = lock_file
        self._worktree = worktree

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        # The lock file goes with its worktree. POSIX removes it while still
        # locked; Windows cannot remove an open file, and refuses afterwards if
        # anybody else has opened it in between.
        spent = not self._worktree.exists()
        try:
            if spent and os.name != "nt":
                self._lock_file.unlink(missing_ok=True)
            _unlock(fd)
        except OSError as exc:
            log.info("could not release %s: %s", self._lock_file, exc)
        finally:
            os.close(fd)
        if spent and os.name == "nt":
            try:
                self._lock_file.unlink(missing_ok=True)
            except OSError:
                pass


def claim(project_path: str | Path, worktree: str | Path) -> Claim | None:
    """Take the worktree for oneself. None: in use, or there is no telling."""
    from .git_skill import GitError

    fd: int | None = None
    try:
        lock_file = _lock_file(project_path, worktree)
        lock_file.parent.mkdir(exist_ok=True)
        fd = os.open(lock_file, os.O_RDWR | os.O_CREAT, 0o666)
        _lock(fd)
        # On POSIX the previous holder may have removed the file between our
        # open and our lock, which would leave us locking nothing anyone sees.
        if os.name != "nt" and os.fstat(fd).st_ino != os.stat(lock_file).st_ino:
            raise OSError("the claim file was replaced while it was being locked")
    except (OSError, GitError) as exc:
        if fd is not None:
            os.close(fd)
        log.debug("no claim on %s: %s", worktree, exc)
        return None
    return Claim(fd, lock_file, Path(worktree).expanduser().resolve())


def in_use(project_path: str | Path, worktree: str | Path) -> bool:
    """Whether someone works there — True too when that cannot be checked."""
    taken = claim(project_path, worktree)
    if taken is None:
        return True
    taken.release()
    return False


def hold(project_path: str | Path, worktree: str | Path, *, wait: float = 0.0) -> bool:
    """Claim a worktree until :func:`release` is called with the same path.

    ``wait`` retries for that many seconds: a prune in another process holds a
    claim for a moment while it looks.
    """
    deadline = time.monotonic() + wait
    while True:
        taken = claim(project_path, worktree)
        if taken is not None:
            with _held_lock:
                _held[_key(worktree)] = taken
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


def release(worktree: str | Path | None) -> None:
    """Let go of a worktree :func:`hold` took. Nothing to do if it did not."""
    if not worktree:
        return
    with _held_lock:
        taken = _held.pop(_key(worktree), None)
    if taken is not None:
        taken.release()
