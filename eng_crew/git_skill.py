from __future__ import annotations

import logging
import os
import re
import stat
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from . import worktree_claims

log = logging.getLogger(__name__)


class GitError(Exception):
    """Raised when a git command fails in the target project."""


def _git(args: list[str], cwd: Path) -> str:
    """Run a git command in cwd and return stdout. Raises GitError on failure."""
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        # Under the stdio MCP server, this process's stdin carries the protocol.
        stdin=subprocess.DEVNULL,
        capture_output=True,
        # Git emits UTF-8; the locale default on Windows is cp1252, which cannot
        # decode an em-dash and left stdout None — so most diffs read as nothing.
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        raise GitError(result.stderr.strip() or result.stdout.strip())
    return result.stdout.strip()


def is_git_repo(project_path: str | Path) -> bool:
    root = Path(project_path).expanduser().resolve()
    try:
        _git(["rev-parse", "--git-dir"], cwd=root)
        return True
    except (GitError, OSError):
        # OSError covers a path that is not there at all: git never starts, and
        # "not a repo" is the right answer rather than a traceback.
        return False


def current_branch(project_path: str | Path) -> str:
    root = Path(project_path).expanduser().resolve()
    return _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=root)


def make_branch_name(prefix: str, slug: str) -> str:
    """Return a timestamped branch name like prefix/20260508-153000-some-slug."""
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    safe_slug = re.sub(r"[^a-z0-9]+", "-", slug.lower()).strip("-")[:48]
    return f"{prefix}/{ts}-{safe_slug}"


def create_branch(project_path: str | Path, branch_name: str, base: str | None = None) -> str:
    """Create and checkout a new branch. Returns the branch name.

    ``base`` is the start point — another branch, a tag, a SHA. Omitted, the
    branch starts at whatever the checkout currently has checked out.
    """
    root = Path(project_path).expanduser().resolve()
    args = ["checkout", "-b", branch_name]
    if base:
        args.append(base)
    _git(args, cwd=root)
    return branch_name


def branch_exists(project_path: str | Path, ref: str) -> bool:
    """True if ``ref`` resolves to a commit in this repo (branch, tag, or SHA)."""
    root = Path(project_path).expanduser().resolve()
    try:
        _git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=root)
        return True
    except (GitError, FileNotFoundError):
        return False


def is_contained_in(project_path: str | Path, ref: str, container: str = "HEAD") -> bool:
    """True when every commit on ``ref`` is already reachable from ``container``.

    How "that branch is already merged" is asked: a done ticket whose branch
    HEAD already contains has nothing left to base a dependent run on.
    """
    root = Path(project_path).expanduser().resolve()
    result = subprocess.run(
        ["git", "merge-base", "--is-ancestor", ref, container],
        cwd=root, capture_output=True, encoding="utf-8", errors="replace",
    )
    return result.returncode == 0


def merges_cleanly(project_path: str | Path, ours: str, theirs: str) -> bool | None:
    """Whether ``theirs`` merges into ``ours`` without a conflict, touching nothing.

    None when this git cannot say (``merge-tree --write-tree`` needs 2.38+):
    the caller has to fall back to whatever it knew without asking.
    """
    root = Path(project_path).expanduser().resolve()
    result = subprocess.run(
        ["git", "merge-tree", "--write-tree", "--quiet", ours, theirs],
        cwd=root, capture_output=True, encoding="utf-8", errors="replace",
    )
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    return None


def adds_nothing(project_path: str | Path, ref: str, container: str) -> bool:
    """True when merging ``ref`` into ``container`` would change no file.

    How a squash merge or a cherry-pick is recognised: the commits are not there,
    the work is. False too when git cannot say (a conflict, or a git older than
    ``merge-tree --write-tree``).
    """
    root = Path(project_path).expanduser().resolve()
    result = subprocess.run(
        ["git", "merge-tree", "--write-tree", container, ref],
        cwd=root, capture_output=True, encoding="utf-8", errors="replace",
    )
    if result.returncode != 0:
        return False
    try:
        tree = _git(["rev-parse", f"{container}^{{tree}}"], cwd=root)
    except GitError:
        return False
    return result.stdout.split("\n", 1)[0].strip() == tree


def never_committed(project_path: str | Path, branch: str) -> bool:
    """True when ``branch`` still points where it was created.

    Read from its reflog; False when the reflog no longer reaches back that far.
    """
    root = Path(project_path).expanduser().resolve()
    try:
        entries = _git(["log", "-g", "--format=%H %gs", f"refs/heads/{branch}", "--"],
                       cwd=root).splitlines()
        tip = _git(["rev-parse", f"refs/heads/{branch}"], cwd=root)
    except GitError:
        return False
    if not entries:
        return False
    created, _, subject = entries[-1].partition(" ")    # newest first
    return created == tip and subject.startswith("branch: Created from")


def merge_branches(
    project_path: str | Path,
    branch: str,
    refs: list[str],
    *,
    base: str = "HEAD",
) -> tuple[str | None, list[str]]:
    """Create ``branch`` at ``base`` and merge every ref into it, in order.

    The merging happens in a throwaway worktree, so the checkout the developer
    is sitting in never changes branch and never sees a conflict. Returns
    ``(failed_ref, merged_refs)``: ``failed_ref`` is None when all of them
    merged and ``branch`` now exists, and is the first ref that would not merge
    otherwise — in which case nothing is left behind, neither the branch nor
    the worktree.
    """
    root = repo_root(project_path)
    wt = create_worktree(root, branch, base=base, claim=True, no_track=base != "HEAD")
    merged: list[str] = []
    try:
        for ref in refs:
            result = subprocess.run(
                ["git", "merge", "--no-edit", ref],
                cwd=wt, capture_output=True, encoding="utf-8", errors="replace",
            )
            if result.returncode != 0:
                subprocess.run(["git", "merge", "--abort"], cwd=wt, capture_output=True)
                return ref, merged
            merged.append(ref)
        return None, merged
    finally:
        # The worktree was only ever the place to do the merging; the branch it
        # wrote is the output, and it outlives its worktree.
        try:
            remove_worktree(root, wt, force=True)
        except GitError as exc:
            log.warning("could not remove the merge worktree %s: %s", wt, exc)
        if merged != list(refs):
            try:
                _git(["branch", "-D", branch], cwd=root)
            except GitError:
                pass


def delete_branch(project_path: str | Path, branch_name: str) -> None:
    """Delete a branch, merged or not. For a branch eng-crew made for itself."""
    _git(["branch", "-D", branch_name], cwd=repo_root(project_path))


def checkout_branch(project_path: str | Path, branch_name: str) -> None:
    """Checkout an existing branch."""
    root = Path(project_path).expanduser().resolve()
    _git(["checkout", branch_name], cwd=root)


def is_working_tree_clean(project_path: str | Path) -> bool:
    root = Path(project_path).expanduser().resolve()
    try:
        return not bool(_git(["status", "--porcelain"], cwd=root))
    except GitError:
        return False


def stash(project_path: str | Path, message: str = "eng-crew auto-stash") -> bool:
    """Stash uncommitted changes. Returns True if anything was stashed."""
    root = Path(project_path).expanduser().resolve()
    try:
        out = _git(["stash", "push", "-m", message], cwd=root)
        return "No local changes" not in out
    except GitError:
        return False


def stash_pop(project_path: str | Path) -> None:
    root = Path(project_path).expanduser().resolve()
    _git(["stash", "pop"], cwd=root)


def ensure_branch(
    project_path: str | Path,
    prefix: str,
    slug: str,
    *,
    stash_changes: bool = True,
    base: str | None = None,
) -> str:
    """Create a timestamped branch in the target project.

    Stashes dirty working tree changes if stash_changes is True. ``base`` bases
    the new branch on another branch instead of the checkout's current HEAD.
    Returns the new branch name.
    """
    root = Path(project_path).expanduser().resolve()
    if not is_working_tree_clean(root) and stash_changes:
        stash(root)
    branch = make_branch_name(prefix, slug)
    create_branch(root, branch, base)
    return branch


_LINK_MODE = "120000"    # symlink blob
_GITLINK_MODE = "160000"  # embedded repository


def _registered_submodules(root: Path) -> set[str]:
    """Paths git legitimately tracks as submodules."""
    gitmodules = root / ".gitmodules"
    if not gitmodules.exists():
        return set()
    try:
        out = _git(
            ["config", "-f", ".gitmodules", "--get-regexp", r"^submodule\..*\.path$"],
            cwd=root,
        )
    except GitError:
        return set()
    return {line.split(maxsplit=1)[1] for line in out.splitlines() if " " in line}


def _unstage_dependency_links(root: Path) -> list[str]:
    """Drop staged dependency links from the index. Returns the paths dropped.

    link_into_worktree symlinks .venv and node_modules into a worktree so the
    project's tests can run there. A .gitignore entry like "node_modules/" has a
    trailing slash and so matches a directory, never the symlink standing in for
    one, which leaves `add -A` free to stage the link. Committing it writes the
    main checkout's absolute path into the tree — noise at best, and on another
    machine a path that does not exist.

    Only links to directories and unregistered embedded repos are dropped; a
    symlink to a file is a normal thing to track.
    """
    dropped: list[str] = []
    submodules = _registered_submodules(root)
    for line in _git(["ls-files", "--stage"], cwd=root).splitlines():
        meta, _, path = line.partition("\t")
        if not path:
            continue
        mode = meta.split()[0] if meta.split() else ""
        if mode == _GITLINK_MODE:
            if path in submodules:
                continue
        elif mode == _LINK_MODE:
            # is_dir() follows the link, so it is True for both a POSIX symlink
            # and a Windows junction pointing at a directory.
            if not (root / path).is_dir():
                continue
        else:
            continue
        # Resets the index entry to HEAD, or removes it when it is newly added,
        # without touching what is on disk.
        _git(["reset", "-q", "--", path], cwd=root)
        dropped.append(path)
    return dropped


def commit_all(
    project_path: str | Path,
    message: str,
    *,
    add_all: bool = True,
) -> Optional[str]:
    """Stage all changes and commit. Returns the commit SHA or None if nothing to commit."""
    root = Path(project_path).expanduser().resolve()
    if add_all:
        _git(["add", "-A"], cwd=root)
        dropped = _unstage_dependency_links(root)
        if dropped:
            log.info("commit_all: left dependency links unstaged: %s", ", ".join(dropped))
    if not _git(["diff", "--cached", "--name-only"], cwd=root):
        return None
    _git(["commit", "-m", message], cwd=root)
    return _git(["rev-parse", "HEAD"], cwd=root)


# ── Worktree isolation ──────────────────────────────────────────────────────────
#
# Without this, a run calls ensure_branch(), which stashes the developer's
# uncommitted work and switches the checkout they are sitting in onto a new
# branch. A worktree gives the run its own directory and branch, and leaves the
# main checkout — branch, working tree, and stash — untouched.

def _is_plain_top(folder: Path) -> bool:
    """Whether the disk alone shows that ``folder`` is its checkout's top level.

    True for an ordinary checkout and for a linked worktree. False means "ask
    git": a subfolder, a submodule, a redirected or bare repository, a changed
    environment, or anything that cannot be read.
    """
    if "GIT_DIR" in os.environ or "GIT_WORK_TREE" in os.environ:
        return False
    dot_git = folder / ".git"
    try:
        if dot_git.is_dir():
            config = (dot_git / "config").read_text("utf-8", "replace").lower()
            return (not any(word in config for word in ("worktree", "include"))
                    and not re.search(r"bare\s*=\s*(true|yes|on|1)", config)
                    and (dot_git / "HEAD").is_file()
                    and (dot_git / "objects").is_dir()
                    and (dot_git / "refs").is_dir())
        pointer = dot_git.read_text("utf-8").strip()
        if not pointer.startswith("gitdir: "):
            return False
        own = folder / pointer.removeprefix("gitdir: ")
        # Only a linked worktree has "commondir"; a submodule does not.
        return (own / "HEAD").is_file() and (own / "commondir").is_file()
    except (OSError, UnicodeError):
        return False


def repo_root(project_path: str | Path) -> Path:
    """Absolute path of the repository's top level.

    Asked many times in every build, so the usual answer is read from the disk
    instead of starting git for it.
    """
    root = Path(project_path).expanduser().resolve()
    if _is_plain_top(root):
        return root
    return Path(_git(["rev-parse", "--show-toplevel"], cwd=root))


def head_commit(project_path: str | Path) -> str:
    """Full SHA of the commit HEAD points at."""
    return _git(["rev-parse", "HEAD"], cwd=repo_root(project_path))


def rev_parse(project_path: str | Path, ref: str) -> str | None:
    """Full SHA of ``ref``, or None when this repo has no such ref.

    "Is there a branch called that?" and "what commit is it?" are one question
    for anything asking whether a branch's work has landed, so they are one
    call. Raises :class:`GitError` only when git itself failed — a ref that is
    simply not there is an answer, not a failure.
    """
    root = Path(project_path).expanduser().resolve()
    result = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        cwd=root, capture_output=True, encoding="utf-8", errors="replace",
        stdin=subprocess.DEVNULL,
    )
    sha = (result.stdout or "").strip()
    if result.returncode == 0 and sha:
        return sha
    if result.returncode == 1 and not (result.stderr or "").strip():
        return None             # --quiet: "no such ref", which is an answer
    raise GitError((result.stderr or result.stdout or "").strip()
                   or f"git rev-parse {ref} failed")


#: Field and record separators for a --format that has to carry a whole commit
#: message: anything a human would type is fair game inside one.
_FIELD = "\x1f"
_RECORD = "\x1e"


def search_commits(project_path: str | Path, ref: str, patterns: list[str],
                   *, limit: int = 500) -> list[tuple[str, str]]:
    """``(sha, message)`` for commits on ``ref`` matching any of ``patterns``.

    How a run's own commit is found wherever it ended up — on the branch, on
    the trunk after a merge, or as the squashed commit that carries its
    message. The patterns are extended regular expressions and git ORs them,
    so one call answers for every run a sweep is asking about rather than one
    git process per ticket.
    """
    if not patterns:
        return []
    root = Path(project_path).expanduser().resolve()
    out = _git(
        ["log", f"--max-count={int(limit)}",
         f"--format=%H{_FIELD}%B{_RECORD}", "--extended-regexp",
         *[f"--grep={p}" for p in patterns], ref],
        cwd=root,
    )
    found: list[tuple[str, str]] = []
    for record in out.split(_RECORD):
        sha, _, message = record.partition(_FIELD)
        sha = sha.strip()
        if sha:
            found.append((sha, message))
    return found


def default_worktree_dir(project_path: str | Path) -> Path:
    """Where worktrees live: a sibling of the repo, never inside it.

    Inside the repo they would show up as untracked files in the main checkout.
    """
    root = repo_root(project_path)
    return root.parent / ".eng-crew-worktrees" / root.name


def create_worktree(
    project_path: str | Path,
    branch: str,
    *,
    worktree_dir: str | Path | None = None,
    base: str = "HEAD",
    claim: bool = False,
    no_track: bool = False,
) -> Path:
    """Create a worktree on a new branch. Returns its path.

    ``no_track`` keeps a branch made from a remote ref from tracking it.

    ``claim`` says the caller is going to work in it: no prune or cleanup, in
    any process, touches it until ``worktree_claims.release(path)``,
    ``remove_worktree`` or the end of this process.
    """
    root = repo_root(project_path)
    parent = Path(worktree_dir).expanduser().resolve() if worktree_dir else default_worktree_dir(root)
    parent.mkdir(parents=True, exist_ok=True)
    target = parent / branch.replace("/", "_")

    if target.exists():
        raise GitError(f"worktree path already exists: {target}")

    tracking = ["--no-track"] if no_track else []
    _add_worktree(root, target, [*tracking, "-b", branch, str(target), base], claim=claim)
    return target


def _add_worktree(root: Path, target: Path, args: list[str], *, claim: bool) -> None:
    """``git worktree add``, claimed before the directory exists if asked."""
    if claim and not worktree_claims.hold(root, target):
        raise GitError(f"could not claim the worktree path: {target}")
    try:
        _git(["worktree", "add", *args], cwd=root)
    except BaseException:
        if claim:
            worktree_claims.release(target)
        raise


def discard_stale_worktree_path(
    project_path: str | Path,
    branch: str,
    *,
    worktree_dir: str | Path | None = None,
) -> bool:
    """Delete a leftover directory where create_worktree would put ``branch``.

    A ``git worktree remove`` that fails part-way (on Windows, a file held open
    by a test process) can leave the directory behind with git no longer
    tracking it, and create_worktree then refuses that path forever. A directory
    git still lists as a worktree is left alone — that is a live checkout, not
    debris — and so is one somebody has claimed. Returns True when something
    was deleted.
    """
    root = repo_root(project_path)
    parent = Path(worktree_dir).expanduser().resolve() if worktree_dir else default_worktree_dir(root)
    target = parent / branch.replace("/", "_")
    if not target.exists():
        return False
    try:
        _git(["worktree", "prune"], cwd=root)
    except GitError:
        pass
    registered = {Path(e["path"]).resolve() for e in list_worktrees(root)}
    if target.resolve() in registered:
        return False

    taken = worktree_claims.claim(root, target)
    if taken is None:
        return False
    try:
        unlink_dependency_links(target)   # never follow a junction into the main checkout
        _rmtree(target)
    finally:
        taken.release()
    return True


def list_worktrees(project_path: str | Path) -> list[dict]:
    """Return [{path, branch}] for every worktree of this repo."""
    root = repo_root(project_path)
    out = _git(["worktree", "list", "--porcelain"], cwd=root)
    entries: list[dict] = []
    current: dict = {}
    for line in out.splitlines():
        if line.startswith("worktree "):
            if current:
                entries.append(current)
            current = {"path": line[len("worktree "):]}
        elif line.startswith("branch "):
            current["branch"] = line[len("branch "):].replace("refs/heads/", "")
    if current:
        entries.append(current)
    return entries


def is_directory_link(path: str | Path) -> bool:
    """True for a link that stands in for a directory.

    Covers a POSIX symlink and a Windows junction alike — is_symlink() reports
    False for a junction, which is what link_into_worktree falls back to when
    Windows refuses symlinks, so asking that alone misses them.
    """
    entry = Path(path)
    try:
        if entry.is_symlink():
            return entry.is_dir()
        if os.name == "nt":
            attrs = getattr(os.lstat(entry), "st_file_attributes", 0)
            return bool(attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT) and entry.is_dir()
    except OSError:
        return False
    return False


def unlink_dependency_links(worktree: str | Path) -> list[str]:
    """Drop the links link_into_worktree left in a worktree.

    Removing the worktree directory tree with these still in place risks
    following a junction into the main checkout's .venv and deleting the real
    thing. Unlinking first removes the link, never its target. Returns the names
    unlinked.
    """
    wt = Path(worktree).expanduser().resolve()
    unlinked: list[str] = []
    if not wt.is_dir():
        return unlinked
    # One level down too: link_into_worktree links api/.venv and the like.
    entries = list(wt.iterdir())
    entries += [c for p in entries if p.is_dir() and not is_directory_link(p)
                for c in p.iterdir()]
    for entry in entries:
        if not is_directory_link(entry):
            continue
        try:
            os.rmdir(entry)         # junction, or a dir symlink on Windows
        except OSError:
            try:
                entry.unlink()      # POSIX symlink
            except OSError:
                continue
        unlinked.append(entry.name)
    return unlinked


def remove_worktree(project_path: str | Path, worktree_path: str | Path, *, force: bool = False) -> None:
    """Remove a worktree. force discards uncommitted changes inside it.

    Does not ask whether the worktree is in use: this is for its own user, and
    for a caller that has claimed it. Drops the claim this process holds on it.
    """
    root = repo_root(project_path)
    target = Path(worktree_path).expanduser().resolve()
    try:
        _remove_worktree(root, target, force=force)
    finally:
        worktree_claims.release(target)


def _remove_worktree(root: Path, target: Path, *, force: bool) -> None:
    unlink_dependency_links(target)
    # core.longpaths: a real pnpm install nests past MAX_PATH, and without it
    # git dies part-way with "Filename too long", leaving the directory behind.
    args = ["-c", "core.longpaths=true", "worktree", "remove"]
    if force:
        args.append("--force")
    args.append(str(target))
    try:
        _git(args, cwd=root)
    except GitError as exc:
        # A refusal (dirty tree, locked) is a decision and is passed on; a
        # deletion that failed part-way is finished here.
        if not target.exists() or not _DELETE_FAILED.search(str(exc)):
            raise
        log.info("git could not delete %s (%s) — removing it directly", target, exc)
        _rmtree(target)
        _git(["worktree", "prune"], cwd=root)


_DELETE_FAILED = re.compile(r"failed to delete|too long|Permission denied|not empty", re.I)


def _rmtree(target: Path) -> None:
    """Delete a directory tree, read-only files and over-long paths included.

    Callers unlink dependency links first, so this never follows a junction
    into the main checkout.
    """
    import shutil

    def _writable(func, path, _exc):
        os.chmod(path, stat.S_IWRITE)
        func(path)

    path = str(target)
    if os.name == "nt" and not path.startswith("\\\\?\\"):
        path = "\\\\?\\" + path   # extended-length path: no MAX_PATH limit
    shutil.rmtree(path, onerror=_writable)


def pnpm_install(worktree: str | Path, *, timeout: int = 600,
                 env: dict[str, str] | None = None) -> bool:
    """A real ``pnpm install`` in a worktree, offline first. True on success.

    Offline uses only what pnpm's store already holds, which is everything the
    main checkout installed; it falls back to a network install when the
    worktree's lockfile asks for something the store lacks.
    """
    import shutil

    pnpm = shutil.which("pnpm")   # a .cmd shim on Windows; which() applies PATHEXT
    if not pnpm:
        return False
    for mode in ("--offline", "--prefer-offline"):
        try:
            proc = subprocess.run(
                [pnpm, "install", "--frozen-lockfile", mode],
                cwd=str(worktree), capture_output=True, encoding="utf-8",
                errors="replace", timeout=timeout, stdin=subprocess.DEVNULL,
                env={**(os.environ if env is None else env), "CI": "1"},   # never prompt
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            log.warning("pnpm install %s in %s: %s", mode, worktree, exc)
            continue
        if proc.returncode == 0:
            return True
        log.info("pnpm install %s in %s failed: %s", mode, worktree,
                 (proc.stderr or proc.stdout).strip()[-500:])
    return False


def _link_candidates(worktree: Path, names: list[str], pnpm_workspace: bool) -> list[str]:
    """Each name at the root, then one level down (``api/.venv``).

    A monorepo keeps its Python env beside the code that uses it, not at the
    root. Only directories the worktree checked out are searched, so this is
    one directory listing, not a walk. In a pnpm workspace the nested
    node_modules are left to the install, which writes every one of them.
    """
    out = [n for n in names]
    subdirs = sorted(
        p.name for p in worktree.iterdir()
        if p.is_dir() and not p.name.startswith(".") and not is_directory_link(p)
    ) if worktree.is_dir() else []
    for name in names:
        if "/" in name or (pnpm_workspace and name == "node_modules"):
            continue
        out.extend(f"{d}/{name}" for d in subdirs)
    return out


def link_into_worktree(main_root: str | Path, worktree: str | Path, names: list[str],
                       *, env: dict[str, str] | None = None) -> list[str]:
    """Link build/dependency dirs from the main checkout into a worktree.

    A fresh worktree has no .venv or node_modules, so a project's tests cannot
    run there. Linking rather than copying keeps it cheap. Best-effort: a name
    that is missing, already present, or unlinkable is skipped, since a missing
    link degrades verification rather than breaking the run.

    ``env`` is what an install step (pnpm) runs with, for a worktree whose
    content must not see this process's environment.

    Returns the names actually linked.
    """
    main_root = Path(main_root).expanduser().resolve()
    worktree = Path(worktree).expanduser().resolve()
    linked: list[str] = []
    pnpm_workspace = (worktree / "pnpm-lock.yaml").is_file()

    for name in _link_candidates(worktree, names, pnpm_workspace):
        source = main_root / name
        dest = worktree / name
        if not source.is_dir() or dest.exists():
            continue
        if name == "node_modules" and pnpm_workspace:
            # pnpm 12 refuses a linked root node_modules outright
            # (ERR_PNPM_UNSAFE_TASK_RUN_STATE_PATH), and Turbopack will not
            # compile across one. pnpm installs from its content store by
            # hard-linking, so a real install costs seconds, not a download.
            if pnpm_install(worktree, env=env):
                linked.append(name)
                continue
            log.warning("pnpm install failed in %s — linking node_modules instead", worktree)
        try:
            os.symlink(source, dest, target_is_directory=True)
            linked.append(name)
            continue
        except (OSError, NotImplementedError):
            pass
        # Windows without developer mode refuses symlinks; junctions need no
        # elevation and behave the same for directory reads.
        if os.name == "nt":
            result = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(dest), str(source)],
                capture_output=True, text=True, stdin=subprocess.DEVNULL,
            )
            if result.returncode == 0:
                linked.append(name)
    return linked


def _has_real_changes(worktree: Path, porcelain: str) -> bool:
    """Whether a worktree's status is the run's work rather than its plumbing.

    link_into_worktree drops a .venv/node_modules link into every worktree, and
    a .gitignore entry like ".venv/" matches a directory, never the link
    standing in for one — so git reports it as untracked. Counting that as
    uncommitted work marked every worktree dirty, which held all of them back
    from pruning forever.
    """
    for line in porcelain.splitlines():
        if not line.strip():
            continue
        if line.startswith("?? "):
            rel = line[3:].strip().strip('"')
            if is_directory_link(worktree / rel):
                continue
        return True
    return False


def worktree_status(project_path: str | Path, worktree_path: str | Path) -> dict:
    """Describe a worktree well enough to decide whether losing it is safe.

    ``dirty``    — uncommitted changes. On the single-agent tier nothing commits,
                   so these ARE the run's output. Never discard them silently.
    ``unmerged`` — commits on its branch that no other branch contains.
    ``age_days`` — age of the worktree directory.
    """
    root = repo_root(project_path)
    wt = Path(worktree_path).expanduser().resolve()
    info: dict = {"path": str(wt), "exists": wt.is_dir(), "dirty": False,
                  "unmerged": 0, "age_days": 0.0, "branch": None}
    if not info["exists"]:
        return info

    try:
        info["branch"] = _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=wt)
        # Said outright: a status.showUntrackedFiles=no config would hide new files.
        porcelain = _git(["status", "--porcelain", "--untracked-files=normal"], cwd=wt)
        info["dirty"] = _has_real_changes(wt, porcelain)
        # Commits on this branch that exist on no other branch. Ask by branch
        # name, not HEAD — this runs in the main checkout, where HEAD is its own
        # branch, and would always report zero.
        branch = info["branch"]
        if branch and branch != "HEAD":
            out = _git(
                ["log", "--oneline", branch, "--not", "--exclude=" + branch, "--branches"],
                cwd=root,
            )
            info["unmerged"] = len([ln for ln in out.splitlines() if ln.strip()])
    except GitError:
        # An unreadable worktree is not a safe deletion candidate.
        info["dirty"] = True

    try:
        info["age_days"] = (time.time() - wt.stat().st_mtime) / 86400.0
    except OSError:
        pass
    return info


def prunable_worktrees(
    project_path: str | Path,
    *,
    keep_last: int = 5,
    max_age_days: float = 7.0,
    exclude: list[str | Path] | None = None,
) -> list[dict]:
    """Worktrees that are safe to delete, oldest first.

    Safe means: not the main worktree, nobody working in it (see
    ``worktree_claims``), no uncommitted changes, no commits that exist nowhere
    else, and older than max_age_days. The newest ``keep_last``
    are held back regardless of age so recent work stays reviewable. ``exclude``
    spares specific paths — a caller pruning while a run holds a worktree open
    passes that worktree here.
    """
    root = repo_root(project_path)
    spared = {Path(p).expanduser().resolve() for p in (exclude or [])}
    entries = []
    for wt in list_worktrees(project_path):
        path = Path(wt["path"]).resolve()
        if path == root.resolve():
            continue                      # never the checkout you work in
        if path in spared:
            continue
        entries.append(worktree_status(root, path))

    entries.sort(key=lambda e: e["age_days"])          # newest first
    candidates = entries[keep_last:]                   # hold back the newest N
    return sorted(
        [
            e for e in candidates
            if not e["dirty"] and e["unmerged"] == 0 and e["age_days"] >= max_age_days
            and not worktree_claims.in_use(root, e["path"])
        ],
        key=lambda e: -e["age_days"],
    )


def prune_worktrees(
    project_path: str | Path,
    *,
    keep_last: int = 5,
    max_age_days: float = 7.0,
    dry_run: bool = False,
    exclude: list[str | Path] | None = None,
) -> list[str]:
    """Remove worktrees that are safe to remove. Returns the paths handled."""
    root = repo_root(project_path)
    removed: list[str] = []
    for entry in prunable_worktrees(
        root, keep_last=keep_last, max_age_days=max_age_days, exclude=exclude
    ):
        if dry_run:
            removed.append(entry["path"])
            continue
        # Held while deleting, so no run can take it up in between.
        taken = worktree_claims.claim(root, entry["path"])
        if taken is None:
            continue
        try:
            # Looked at again now nobody can be in it: it may have been worked
            # in, and let go, since the list was made.
            now = worktree_status(root, entry["path"])
            if now["dirty"] or now["unmerged"]:
                continue
            remove_worktree(root, entry["path"])
            removed.append(entry["path"])
        except GitError as exc:
            print(f"[git_skill] could not remove {entry['path']}: {exc}", file=sys.stderr)
        finally:
            taken.release()

    if not dry_run:
        try:
            # Clear admin records for directories deleted outside git.
            _git(["worktree", "prune"], cwd=root)
        except GitError:
            pass
    return removed


def prune_spent_worktrees(
    project_path: str | Path,
    *,
    exclude: list[str | Path] | None = None,
    dry_run: bool = False,
) -> list[str]:
    """Remove every worktree that is clean and fully merged, whatever its age.

    Run this when a run finishes. Age is the wrong guard at that moment: a
    worktree whose branch holds nothing another branch does not already hold has
    no output left to review, so keeping it for a week only makes them pile up.
    The safety checks are the same ones prune_worktrees uses — anything in use,
    dirty or unmerged (which is what a run's output looks like) is still kept.
    """
    return prune_worktrees(
        project_path,
        keep_last=0,
        max_age_days=0.0,
        dry_run=dry_run,
        exclude=exclude,
    )


#: What branch_diff appends when it cuts a diff short. Readers that need to
#: know whether they were handed the whole change look for this.
TRUNCATION_NOTE = "\n... [diff truncated]"


def _merged_through(root: Path, branch: str, base: str) -> str | None:
    """What to read a merged branch's work against, or None if it is not merged.

    Once ``branch`` is merged into ``base`` the merge base *is* the branch tip,
    so ``base...branch`` is empty — the normal state once somebody merges a
    run's branch. The branch's work is then read off the merge commit that
    brought it in, against that merge's first parent: ``base`` as it stood
    before the merge.
    """
    merges = _git(
        ["rev-list", "--merges", "--ancestry-path", "--reverse", f"{branch}..{base}"],
        cwd=root,
    ).split()
    return f"{merges[0]}^1" if merges else None


def branch_diff(
    project_path: str | Path,
    branch: str,
    base: str = "HEAD",
    *,
    max_chars: int = 0,
) -> str:
    """The diff a branch adds on top of ``base`` — what a run produced.

    Three dots, not two: the comparison is against the merge base, so commits
    that landed on ``base`` after the run forked do not show up as the run's
    work. ``max_chars`` truncates, for a reader with a context window.

    A branch already merged into ``base`` falls back to the merge commit's
    first parent, like :func:`branch_files` — otherwise a review that runs
    after the merge judges an empty diff.
    """
    root = repo_root(project_path)
    text = _git(["diff", f"{base}...{branch}"], cwd=root)
    if not text:
        merged = _merged_through(root, branch, base)
        if merged:
            text = _git(["diff", f"{merged}...{branch}"], cwd=root)
    if max_chars and len(text) > max_chars:
        return text[:max_chars] + TRUNCATION_NOTE
    return text


def branch_files(project_path: str | Path, branch: str, base: str = "HEAD") -> list[str]:
    """The paths a branch changed on top of ``base`` — the shape of a run's work.

    The name-only companion to :func:`branch_diff`, and against the merge base
    for the same reason. Used by the retro, which wants to say *where* a ticket
    landed without carrying the whole diff around.

    Once the branch is merged into ``base`` the merge base *is* the branch tip
    and that diff is empty — which is the normal state by the time a ticket
    ships. In that case the branch's work is read off the merge commit that
    brought it in, against that merge's first parent.
    """
    root = repo_root(project_path)
    text = _git(["diff", "--name-only", f"{base}...{branch}"], cwd=root)
    if not text:
        merged = _merged_through(root, branch, base)
        if merged:
            text = _git(["diff", "--name-only", f"{merged}...{branch}"], cwd=root)
    return sorted({line.strip() for line in text.splitlines() if line.strip()})


def changed_paths(project_path: str | Path, base: str = "HEAD") -> list[str]:
    """Repo-relative paths this working tree changed since ``base``.

    Covers tracked modifications and untracked files alike — the execution
    tiers leave their output uncommitted, so a brand new test file shows up
    only as untracked. Deleted paths are omitted: there is nothing to replay.
    """
    root = repo_root(project_path)
    paths: set[str] = set()

    for line in _git(["diff", "--name-only", "--diff-filter=d", base], cwd=root).splitlines():
        if line.strip():
            paths.add(line.strip())

    # -uall lists files inside untracked directories, not just the directory.
    for line in _git(["status", "--porcelain", "-uall"], cwd=root).splitlines():
        if line.startswith("?? "):
            paths.add(line[3:].strip().strip('"'))

    return sorted(p for p in paths if (root / p).is_file())


def added_lines(project_path: str | Path, base: str = "HEAD") -> dict[str, list[str]]:
    """The lines this working tree added since ``base``, per repo-relative path.

    Companion to :func:`changed_paths` for a question a path cannot answer:
    *what* did the run write into a file it already had. An untracked file is
    wholly new, so every line of it is an added line. Removed lines and
    deleted files are omitted.
    """
    root = repo_root(project_path)
    added: dict[str, list[str]] = {}

    # --unified=0 drops the context lines, so every "+" line is really new.
    diff = _git(
        ["diff", "--unified=0", "--no-color", "--diff-filter=d", base],
        cwd=root,
    )
    current: list[str] | None = None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            path = line[4:].strip()
            if path == "/dev/null":
                current = None
            else:
                if path.startswith('"') and path.endswith('"'):
                    path = path[1:-1]
                rel = path[2:] if path[:2] in ("a/", "b/") else path
                current = added.setdefault(rel, [])
        elif line.startswith(("diff --git ", "--- ", "index ", "@@ ")):
            continue
        elif current is not None and line.startswith("+"):
            current.append(line[1:])

    for line in _git(["status", "--porcelain", "-uall"], cwd=root).splitlines():
        if not line.startswith("?? "):
            continue
        rel = line[3:].strip().strip('"')
        full = root / rel
        if not full.is_file():
            continue
        try:
            added[rel] = full.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            log.info("added_lines: could not read %s (%s)", rel, exc)

    return added


def create_detached_worktree(
    project_path: str | Path,
    base: str = "HEAD",
    *,
    worktree_dir: str | Path | None = None,
    name: str = "redphase",
    claim: bool = False,
) -> Path:
    """Add a throwaway detached worktree at ``base``. Returns its path.

    Detached rather than on a branch: this is a scratch checkout used to
    replay tests against pre-change code, and it must not leave a branch
    behind when it is torn down. ``claim`` is as for :func:`create_worktree`.
    """
    root = repo_root(project_path)
    parent = Path(worktree_dir).expanduser().resolve() if worktree_dir else default_worktree_dir(root)
    parent.mkdir(parents=True, exist_ok=True)
    target = parent / f"{name}-{int(time.time() * 1000)}"

    _add_worktree(root, target, ["--detach", str(target), base], claim=claim)
    return target


# ----------------------------------------------------------------------
# Mainline
#
# A run stacked on an earlier ticket's unmerged branch cannot be judged
# against that branch: it already carries the earlier work. What it can be
# judged against is the point where that branch left the project's own
# long-lived branch. Finding that branch is a guess, so it is made once,
# here, and every caller gets the same answer.
# ----------------------------------------------------------------------

MAINLINE_NAMES = ("main", "master", "develop", "trunk")


def mainline_branch(project_path: str | Path) -> str | None:
    """The project's long-lived integration branch, or None if unidentifiable.

    ``origin/HEAD`` is what the remote itself says, so it wins. Without one,
    the conventional names are tried in order, local branches before remote
    ones. A repository with none of them has no mainline to speak of.
    """
    try:
        root = repo_root(project_path)
    except (GitError, OSError):
        return None

    try:
        ref = _git(["symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"], cwd=root)
    except (GitError, OSError):
        ref = ""
    if ref.startswith("refs/remotes/origin/"):
        # The local branch of that name wins over the remote-tracking ref: a
        # ref nobody has fetched lately is behind the checkout, and reading a
        # stale one as the mainline makes work already on it look unmerged.
        name = ref[len("refs/remotes/origin/"):]
        if branch_exists(root, f"refs/heads/{name}"):
            return name
        return f"origin/{name}"

    for name in MAINLINE_NAMES:
        for candidate, full in ((name, f"refs/heads/{name}"),
                                (f"origin/{name}", f"refs/remotes/origin/{name}")):
            if branch_exists(root, full):
                return candidate
    return None


def merge_base(project_path: str | Path, ref: str, other: str) -> str | None:
    """The best common ancestor of two refs, or None when there is not one."""
    try:
        return _git(["merge-base", ref, other], cwd=repo_root(project_path)) or None
    except (GitError, OSError):
        return None
