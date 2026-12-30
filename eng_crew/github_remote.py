"""What it takes to talk to GitHub for a project, with no tracker behind it.

The address of a repository, a ``gh`` call, the environment of a ``gh`` account
and the redaction of what comes back. :mod:`eng_crew.github_sync` uses these.
They are here, apart from it, because importing the tracker creates and migrates
the database, and ``eng-crew doctor`` must change nothing.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

GH_TIMEOUT_SECONDS = 30.0

_TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
_SECRET = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{6,}|github_pat_[A-Za-z0-9_]{10,})")
_URL_AUTH = re.compile(r"(?<=://)[^/\s'\"]+@")

GhCall = Callable[[list[str], dict[str, str]], "subprocess.CompletedProcess[str]"]


class GitHubError(Exception):
    """A ``gh`` call or an origin that could not be used. Already redacted."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def redact(text: str, secrets: tuple[str, ...] = ()) -> str:
    """``text`` with no token and no credential from a URL in it."""
    out = str(text or "")
    for secret in secrets:
        if secret:
            out = out.replace(secret, "[redacted]")
    return _SECRET.sub("[redacted]", _URL_AUTH.sub("", out))


# ── Processes ─────────────────────────────────────────────────────────────────

def run(cmd: list[str], *, cwd: str | Path | None = None,
        env: dict[str, str] | None = None,
        timeout: float = GH_TIMEOUT_SECONDS) -> subprocess.CompletedProcess[str]:
    """One command that talks to the network. Never raises, never prompts.

    Output goes to files, not pipes: on a timeout a surviving grandchild (ssh,
    a credential helper) would otherwise hold the pipe open and the wait.
    """
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            code = subprocess.run(
                cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                stdout=out, stderr=err, timeout=timeout,
            ).returncode
            failure = ""
        except subprocess.TimeoutExpired:
            code, failure = 124, f"timed out after {timeout:.0f}s"
        except OSError as exc:
            code, failure = 127, str(exc)
        out.seek(0)
        err.seek(0)
        return subprocess.CompletedProcess(
            cmd, code, out.read().decode("utf-8", "replace"),
            failure or err.read().decode("utf-8", "replace"),
        )


def gh(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """One ``gh`` call."""
    exe = shutil.which("gh")
    if not exe:
        return subprocess.CompletedProcess(
            args, 127, "", "the GitHub CLI (gh) is not installed or not on PATH")
    return run([exe, *args], env=env)


def base_env() -> dict[str, str]:
    return {**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1",
            "NO_COLOR": "1", "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}


def environment(host: str, account: str,
                call: GhCall = gh) -> tuple[dict[str, str], tuple[str, ...]]:
    """The environment a call runs in, and the secrets to redact from it."""
    env = base_env()
    if not account:
        return env, ()
    for name in _TOKEN_VARS:                    # they would win over --user
        env.pop(name, None)
    done = call(["auth", "token", "--hostname", host, "--user", account], env)
    token = (done.stdout or "").strip()
    if done.returncode != 0 or not token:
        raise GitHubError(f"gh has no login for the account {account} on {host} — "
                          f"run `gh auth login`")
    name = ("GH_TOKEN" if host == "github.com" or host.endswith(".ghe.com")
            else "GH_ENTERPRISE_TOKEN")
    env[name] = token
    return env, (token,)


# ── The repository ──────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Repo:
    host: str
    name: str          # owner/repo


def _ssh_host(alias: str) -> str:
    """The real host behind an ssh alias, as several-login setups use. No network."""
    exe = shutil.which("ssh")
    if not exe:
        return alias
    done = run([exe, "-G", alias], timeout=5)
    for line in (done.stdout or "").splitlines():
        key, _, value = line.partition(" ")
        if key == "hostname" and value.strip():
            return value.strip().lower()
    return alias


def parse_origin(url: str) -> Repo | None:
    """The host and owner/repo a remote address names, or None.

    A local path or an address with any other shape is not guessed at.
    """
    text = str(url or "").strip()
    ssh = False
    if "://" in text:
        try:
            parts = urlsplit(text)
            host, path = parts.hostname or "", parts.path
        except ValueError:
            return None
        if parts.scheme not in ("http", "https", "ssh", "git", "git+ssh", "ssh+git"):
            return None
        ssh = "ssh" in parts.scheme
    else:
        # scp style. Two characters at least, so `C:\repo` is not a host.
        match = re.match(r"^(?:[^@/\\:]+@)?([^@/\\:]{2,}):(?!//)(.+)$", text)
        if not match:
            return None
        host, path, ssh = match.group(1), match.group(2), True
    segments = [s for s in path.strip("/").split("/") if s]
    if len(segments) != 2 or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", host):
        return None
    owner, name = segments[0], segments[1].removesuffix(".git")
    if not all(re.fullmatch(r"[A-Za-z0-9_.-]+", s) and s.strip(".") for s in (owner, name)):
        return None
    host = host.lower()
    if ssh:
        host = _ssh_host(host)
    if host in ("ssh.github.com", "www.github.com"):
        host = "github.com"
    return Repo(host, f"{owner}/{name}")
