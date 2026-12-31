"""Deterministic verification of a project's working tree.

The agent tiers ask the model to run tests; this module *checks*. Nothing here
calls an LLM — it detects what the project can be verified with, runs those
commands, and reports pass/fail. The pipeline uses the result as a gate, so a
run that leaves the tree broken cannot be recorded as a success.

Detection is deliberately conservative: a check is only emitted when the
project clearly supports it, and a missing toolchain yields SKIPPED rather than
FAILED. A project with no detectable checks is "unverified", not "failed". A
toolchain that is *present* but cannot be launched is a different thing, and is
reported FAILED: a skip there would quietly leave the run unverified.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import logging
import re
import shutil
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import failed_tests, hooks, process_tree

log = logging.getLogger(__name__)

# Marker written by providers.claude_cli when a CLI call exhausts its turn
# budget. A truncated implementation must never pass the gate.
TRUNCATION_MARKER = "[TRUNCATED:"

# How much of a check's output is kept for storage and for a repair pass. It is
# a storage cap, never a judgement cap: the lint baseline comparison is done on
# the complete output and only the result it produces is cut down to this.
MAX_CHECK_OUTPUT = 4000

#: How many pytest processes a project that opted in runs
#: (ENG_CREW_VERIFICATION_TEST_WORKERS). A fixed number, never the core count:
#: several builds and the dashboard share the computer, and an antivirus that
#: examines each new program can stop all of them.
DEFAULT_TEST_WORKERS = 2

#: The setting that limits each check's run time.
TIME_LIMIT_SETTING = "ENG_CREW_VERIFICATION_TIMEOUT"
#: A summary's words for checks that hit that limit. Read back by
#: :func:`time_limit_of`, for the ticket's note and the dashboard.
_TIME_LIMIT = re.compile(
    r"hit the time limit of (?P<seconds>\d+)s \(" + TIME_LIMIT_SETTING
    + r"\): (?P<names>[^\[\n]+)")

#: A failing test as pytest reports it while it runs: an F or E among the
#: progress dots, or a FAILED/ERROR line that names a test (verbose, xdist).
_PROGRESS_FAILURE = re.compile(
    r"^(?=[.sxXR]*[FE])[.FEsxXR]+(?:\s+\[\s*\d+%\])?\s*$", re.MULTILINE)
_NAMED_FAILURE = re.compile(
    r"^.*(?:(?:FAILED|ERROR) \S+::|::\S+ (?:FAILED|ERROR)\b)", re.MULTILINE)
#: The section at the end of pytest's output that names each failed test.
_SHORT_SUMMARY = "short test summary info"

PASSED = "passed"
FAILED = "failed"
SKIPPED = "skipped"

LINT = "lint"  # a Check.kind, alongside "test" and "build"
# Line/column numbers inside a lint finding: noise when comparing against a
# baseline, since an edit anywhere above a violation moves it.
_NUMBERS = re.compile(r"\d+")
#: A tool's hint attached to a finding, not a finding: mypy's
#: ``file:12: note: "Settings" defined in ...``.
_NOTE = re.compile(r":\d+(?::\d+)?: note: ")


@dataclass
class Check:
    """One verification command."""

    name: str
    cmd: list[str]
    kind: str  # "test" | "build" | "lint" | "red"
    # Lint checks only. ``suffixes`` are the file types the check judges, and
    # ``accepts_paths`` says the tool takes the files to check as arguments —
    # both exist so a linter is pointed at what the run changed rather than at
    # a codebase whose pre-existing violations it did not cause.
    suffixes: tuple[str, ...] = ()
    accepts_paths: bool = False


@dataclass
class CheckResult:
    name: str
    kind: str
    status: str
    output: str = ""
    cmd: str = ""
    # The probe found this toolchain and it still would not start. Set so the
    # filters downstream of a check — which look for findings that name the
    # run's own files — cannot mistake the absence of findings for a clean run.
    launch_error: bool = False
    # The check was stopped at its time limit, which is ``time_limit`` seconds.
    timed_out: bool = False
    time_limit: int = 0
    # A timed-out check had already reported a failing test.
    failing_reported: bool = False
    # For the run's record of a failed check (eng_crew/failed_tests.py), read
    # from the whole output before ``output`` is cut: the tests it names, and
    # its raw end.
    failed_names: tuple[str, ...] = ()
    output_end: str = ""

    @property
    def only_slow(self) -> bool:
        """A test run that hit its time limit with no failing test reported.
        No change to the code is known to be needed, so no repair is paid for."""
        return self.name == "pytest" and self.timed_out and not self.failing_reported

    @property
    def ok(self) -> bool:
        return self.status in (PASSED, SKIPPED)


@dataclass
class VerificationResult:
    results: list[CheckResult] = field(default_factory=list)
    truncated: bool = False

    @property
    def environment_only(self) -> bool:
        """Every failure is a check that could not start or did not end here:
        a fact about this computer more than about the change."""
        return bool(self.failures) and not self.truncated and all(
            r.launch_error
            or (r.output.startswith("timed out after") and not r.failing_reported)
            for r in self.failures)

    @property
    def only_slow(self) -> bool:
        """Every failure is :attr:`CheckResult.only_slow`, and the build is
        complete: there is nothing for a repair pass to do."""
        return (bool(self.failures) and not self.truncated
                and all(r.only_slow for r in self.failures))

    def time_limit_note(self) -> str:
        """Which checks hit the time limit, naming it and its setting, or ""."""
        slow = [r for r in self.failures if r.timed_out]
        if not slow:
            return ""
        return (f"hit the time limit of {slow[0].time_limit}s ({TIME_LIMIT_SETTING}): "
                + ", ".join(r.name for r in slow))

    @property
    def failures(self) -> list[CheckResult]:
        return [r for r in self.results if r.status == FAILED]

    @property
    def ran_any(self) -> bool:
        return any(r.status in (PASSED, FAILED) for r in self.results)

    @property
    def passed(self) -> bool:
        """True when nothing failed. Truncated output is always a failure."""
        return not self.truncated and not self.failures

    @property
    def unverified(self) -> bool:
        """Passed only because there was nothing to run."""
        return self.passed and not self.ran_any

    def summary(self) -> str:
        if self.truncated and not self.failures:
            return "FAILED — agent output was truncated before completion"
        if self.failures:
            names = ", ".join(r.name for r in self.failures)
            prefix = "FAILED (truncated output; " if self.truncated else "FAILED ("
            note = self.time_limit_note()
            return f"{prefix}{names})" + (f" — {note}" if note else "")
        if self.unverified:
            return "UNVERIFIED — no test or build command detected"
        ran = [r.name for r in self.results if r.status == PASSED]
        return f"PASSED ({', '.join(ran)})"

    def failure_report(self, max_chars: int = MAX_CHECK_OUTPUT) -> str:
        """Failure output, for feeding back to a repair pass."""
        chunks = []
        if self.truncated:
            chunks.append(
                "The previous attempt hit its turn limit and stopped mid-implementation. "
                "Finish the incomplete work."
            )
        note = self.time_limit_note()
        if note:
            # First, so that no cut of a long report can drop it.
            chunks.append(f"A check {note}. A time limit is not a failing test.")
        for r in self.failures:
            chunks.append(f"--- {r.name} (`{r.cmd}`) ---\n{r.output}")
        report = "\n\n".join(chunks)
        return report[:max_chars]


def time_limit_of(text: str) -> str:
    """The time-limit words of a summary that :meth:`VerificationResult.summary`
    wrote, or ""."""
    found = _TIME_LIMIT.search(text or "")
    return found.group(0).strip() if found else ""


def time_limit_parts(text: str) -> tuple[int, list[str]] | None:
    """(seconds, names of the checks that hit the limit) in a summary, or None."""
    found = _TIME_LIMIT.search(text or "")
    if not found:
        return None
    return int(found["seconds"]), [n.strip() for n in found["names"].split(",")]


def parallel_opt_in(root: str | Path) -> bool:
    """Did the repository ask for its pytest suite to run in parallel?

    ``[tool.eng-crew] parallel-tests = true`` in its ``pyproject.toml``. It is
    the project's own statement that its tests do not depend on their order or
    on state they share, which nothing here can find out.
    """
    try:
        data = tomllib.loads((Path(root) / "pyproject.toml").read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return False
    tool = data.get("tool")
    ours = tool.get("eng-crew") if isinstance(tool, dict) else None
    return isinstance(ours, dict) and ours.get("parallel-tests") is True


def _has_python_tests(root: Path) -> bool:
    if (root / "pytest.ini").exists() or (root / "setup.cfg").exists():
        return True
    if (root / "tests").is_dir() or (root / "test").is_dir():
        return True
    pyproject = root / "pyproject.toml"
    if pyproject.exists():
        try:
            return "pytest" in pyproject.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
    return False


def _npm_scripts(root: Path) -> dict:
    pkg = root / "package.json"
    if not pkg.exists():
        return {}
    try:
        data = json.loads(pkg.read_text(encoding="utf-8", errors="replace"))
    except (json.JSONDecodeError, OSError):
        return {}
    scripts = data.get("scripts")
    return scripts if isinstance(scripts, dict) else {}


# `npm init` writes this placeholder; running it is not a real test.
_NPM_PLACEHOLDER = "no test specified"


def python_for(root: Path) -> str:
    """The interpreter to verify a Python project with.

    A project's test dependencies live in its own virtualenv, not in whatever
    interpreter happens to be running eng-crew — preferring the project venv is
    the difference between running the tests and skipping them.
    """
    for rel in ((".venv", "Scripts", "python.exe"), (".venv", "bin", "python"),
                ("venv", "Scripts", "python.exe"), ("venv", "bin", "python")):
        candidate = root.joinpath(*rel)
        if candidate.exists():
            return str(candidate)
    return sys.executable


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


_PY_SUFFIXES = (".py", ".pyi")
_JS_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
_ESLINT_CONFIGS = (
    "eslint.config.js", "eslint.config.mjs", "eslint.config.cjs", "eslint.config.ts",
    ".eslintrc", ".eslintrc.js", ".eslintrc.cjs", ".eslintrc.json",
    ".eslintrc.yml", ".eslintrc.yaml",
)


def detect_lint_checks(project_path: str | Path) -> list[Check]:
    """Detect the linters and type checkers this project has *configured*.

    Configured is the operative word: a linter that happens to be installed on
    the machine says nothing about whether the project wants it, and running
    one uninvited would fail runs over style the project never adopted. So
    every check here keys off a file in the repo — a config section, a config
    file, an npm script.
    """
    root = Path(project_path).expanduser().resolve()
    checks: list[Check] = []

    # Every command below is asked for one finding per line with the file name
    # on it (--output-format=concise, --format=unix, --message-format=short):
    # the gate attributes findings by reading them, and a tool whose default
    # format puts the path on a separate line cannot be scoped to a run.
    pyproject = _read(root / "pyproject.toml")
    if (
        "[tool.ruff" in pyproject
        or (root / "ruff.toml").exists()
        or (root / ".ruff.toml").exists()
    ):
        checks.append(
            Check(
                name="ruff",
                cmd=[python_for(root), "-m", "ruff", "check", "--output-format=concise"],
                kind=LINT,
                suffixes=_PY_SUFFIXES,
                accepts_paths=True,
            )
        )
    if (
        "[tool.mypy" in pyproject
        or (root / "mypy.ini").exists()
        or (root / ".mypy.ini").exists()
        or "[mypy]" in _read(root / "setup.cfg")
    ):
        checks.append(
            Check(
                name="mypy",
                cmd=[python_for(root), "-m", "mypy"],
                kind=LINT,
                suffixes=_PY_SUFFIXES,
                accepts_paths=True,
            )
        )

    scripts = _npm_scripts(root)
    lint_script = next((k for k in ("lint", "eslint") if scripts.get(k)), None)
    if lint_script:
        checks.append(
            Check(
                name=f"npm run {lint_script}",
                cmd=["npm", "run", lint_script, "--silent"],
                kind=LINT,
                suffixes=_JS_SUFFIXES,
            )
        )
    elif any((root / name).exists() for name in _ESLINT_CONFIGS) and (
        root / "node_modules" / "eslint"
    ).is_dir():
        # --no-install: a gate must never reach the network to fetch a tool.
        checks.append(
            Check(
                name="eslint",
                cmd=["npx", "--no-install", "eslint", "--format=unix"],
                kind=LINT,
                suffixes=_JS_SUFFIXES,
                accepts_paths=True,
            )
        )

    type_script = next(
        (k for k in ("typecheck", "type-check", "tsc") if scripts.get(k)), None
    )
    if type_script:
        checks.append(
            Check(
                name=f"npm run {type_script}",
                cmd=["npm", "run", type_script, "--silent"],
                kind=LINT,
                suffixes=_JS_SUFFIXES,
            )
        )
    elif (root / "tsconfig.json").exists() and (root / "node_modules" / "typescript").is_dir():
        # tsc is given no paths on purpose: passing files overrides tsconfig's
        # own include/compilerOptions, so the project would be checked under
        # different settings than it configured.
        checks.append(
            Check(
                name="tsc",
                cmd=["npx", "--no-install", "tsc", "--noEmit"],
                kind=LINT,
                suffixes=_JS_SUFFIXES,
            )
        )

    if (root / "Cargo.toml").exists() and (
        (root / "clippy.toml").exists()
        or (root / ".clippy.toml").exists()
        or "clippy" in _read(root / "Cargo.toml")
    ):
        checks.append(
            Check(
                name="cargo clippy",
                cmd=["cargo", "clippy", "--quiet", "--all-targets", "--message-format=short"],
                kind=LINT,
                suffixes=(".rs",),
            )
        )

    return checks


def detect_checks(project_path: str | Path, *, lint: bool = True) -> list[Check]:
    """Detect the verification commands this project supports."""
    root = Path(project_path).expanduser().resolve()
    checks: list[Check] = []

    if _has_python_tests(root):
        checks.append(
            Check(
                name="pytest",
                cmd=[python_for(root), "-m", "pytest", "-q", "--no-header", "--tb=short"],
                kind="test",
            )
        )

    scripts = _npm_scripts(root)
    test_script = scripts.get("test", "")
    if test_script and _NPM_PLACEHOLDER not in test_script:
        checks.append(Check(name="npm test", cmd=["npm", "test", "--silent"], kind="test"))
    if scripts.get("build"):
        checks.append(Check(name="npm run build", cmd=["npm", "run", "build"], kind="build"))

    if (root / "Cargo.toml").exists():
        checks.append(Check(name="cargo test", cmd=["cargo", "test", "--quiet"], kind="test"))

    if (root / "go.mod").exists():
        checks.append(Check(name="go test", cmd=["go", "test", "./..."], kind="test"))

    if lint:
        checks.extend(detect_lint_checks(root))

    return checks


def _tool_available(check: Check, env: dict[str, str] | None = None) -> bool:
    """Is the executable for this check present?"""
    exe = check.cmd[0]
    if exe == sys.executable or Path(exe).stem.startswith("python"):
        # `python -m <module>`: the interpreter obviously exists, so probe the
        # module instead. Any other python invocation needs no probe.
        if "-m" in check.cmd:
            module = check.cmd[check.cmd.index("-m") + 1]
            probe = subprocess.run(
                [exe, "-c", f"import {module}"],
                capture_output=True,
                text=True,
                env=env,
                stdin=None if env is None else subprocess.DEVNULL,
            )
            return probe.returncode == 0
        return True
    return shutil.which(exe) is not None


def resolved_cmd(cmd: list[str]) -> list[str]:
    """``cmd`` with its executable resolved to a real path on disk.

    On Windows, npm, eslint and tsc are `.cmd` shims. CreateProcess cannot
    start one from the bare name "npm" — it raises [WinError 2] — so without
    this every JS/TS project's checks died before they ran. ``shutil.which``
    applies PATHEXT and hands back the `npm.cmd` that CreateProcess *can*
    start, which keeps us on ``shell=False``: the arguments still go to the
    process untouched by a shell.

    A command given as a path, or one nothing on PATH answers to, is returned
    as it came.

    One consequence to keep in mind: Windows cannot execute a `.cmd`/`.bat`
    directly either, so CreateProcess runs the resolved shim through cmd.exe,
    which re-parses the argument string with its own metacharacters (`&`,
    `|`, `^`, `"`). ``shell=False`` does not protect the arguments here. Only
    pass arguments eng-crew constructs itself — a detected check's fixed flags
    and repo-relative paths — never text from a user, a model or a project
    file.
    """
    exe = cmd[0]
    seps = [os.sep] + ([os.altsep] if os.altsep else [])
    if any(sep in exe for sep in seps):
        return list(cmd)
    found = shutil.which(exe)
    return [found, *cmd[1:]] if found else list(cmd)


def _in_parallel(
    check: Check, root: Path, workers: int, env: dict[str, str] | None = None
) -> Check:
    """The pytest check with pytest-xdist, where the project opted in and its
    interpreter has xdist. Otherwise the check as it is: eng-crew installs
    nothing into a project."""
    if check.name != "pytest" or workers < 2 or not parallel_opt_in(root):
        return check
    probe = dataclasses.replace(check, cmd=[check.cmd[0], "-m", "xdist"])
    if not (_tool_available(probe) if env is None else _tool_available(probe, env)):
        log.info("verify: the project has no pytest-xdist — running its tests one at a time")
        return check
    # loadfile keeps one file's tests in one process, in their order.
    return dataclasses.replace(
        check, cmd=[*check.cmd, "-n", str(workers), "--dist=loadfile"])


class LaunchFailed(Exception):
    """A check the availability probe found, launched, and would not start."""


def _launch_failure(printable: str, exc: OSError) -> str:
    """How every launch path words a check that would not start.

    The probe said this toolchain is installed, so a launch failure is a real
    problem with the project or the environment, not an absence. Skipping it
    quietly left JS/TS runs on Windows "unverified", and the ticket reviewer
    then refused to judge them.
    """
    return f"could not launch {printable}: {exc}"


def _launch(cmd: list[str], cwd: Path, timeout: int,
            env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """Run a detected check command. Never with a shell.

    With eng-crew's data directory pointed at the run's scratch one, as the
    builder's own session is: the project's tests — eng-crew's, when it builds
    itself — must not open the live tracker (see eng_crew.hooks.session_env).

    A caller that runs code from somebody else gives ``env``, the whole
    environment of the process; it then also gets no standard input.
    """
    given: dict[str, Any] = {} if env is None else {"stdin": subprocess.DEVNULL}
    return process_tree.run(
        resolved_cmd(cmd),
        cwd=cwd,
        env={**os.environ, **hooks.session_env(str(cwd))} if env is None else env,
        timeout=timeout,
        **given,
    )


def _timed_out(
    check: Check, timeout: int, printable: str, exc: subprocess.TimeoutExpired
) -> CheckResult:
    """The result of a check stopped at its time limit, in words that nobody
    can read as a failing test."""
    parts = [p.decode("utf-8", "replace") if isinstance(p, bytes) else p or ""
             for p in (exc.output, exc.stderr)]
    partial = "".join(parts).strip()
    failing = check.name == "pytest" and bool(
        _PROGRESS_FAILURE.search(partial) or _NAMED_FAILURE.search(partial))
    text = (f"timed out after {timeout}s: the check hit its time limit and was stopped. "
            f"The limit is {TIME_LIMIT_SETTING} ({timeout} seconds).")
    if check.name == "pytest":
        text += (" Tests had already failed before the stop." if failing
                 else " No failing test was reported before the stop.")
    if partial:
        text += f"\n\nThe end of the output before the stop:\n{partial[-2000:]}"
    return CheckResult(check.name, check.kind, FAILED, text, printable,
                       timed_out=True, time_limit=timeout, failing_reported=failing,
                       failed_names=tuple(failed_tests.names_in(check.name, partial)))


def _cap_test_output(output: str, limit: int) -> str:
    """A failed pytest run cut to ``limit``, with the names of its failed tests
    first: pytest prints them last, where a cut from the start would lose them."""
    at = output.rfind(_SHORT_SUMMARY)
    if len(output) <= limit or at == -1:
        return output[:limit]
    start = output.rfind("\n", 0, at) + 1
    names = output[start:][: limit * 3 // 4]
    return f"{names}\n\n{output[:start]}"[:limit]


def run_check(
    check: Check,
    project_path: str | Path,
    timeout: int = 300,
    max_output: int | None = MAX_CHECK_OUTPUT,
    env: dict[str, str] | None = None,
) -> CheckResult:
    """Run one check. ``max_output`` caps the stored output; None keeps it whole,
    which is what the lint path needs — its baseline comparison has to see every
    finding, and a cut-off last line would be blamed on the run."""
    root = Path(project_path).expanduser().resolve()
    is_python = check.cmd[0] == sys.executable or Path(check.cmd[0]).stem.startswith("python")
    printable = ("python " + " ".join(check.cmd[1:])) if is_python else " ".join(check.cmd)

    if not (_tool_available(check) if env is None else _tool_available(check, env)):
        log.info("verify: %s unavailable — skipping", check.name)
        return CheckResult(check.name, check.kind, SKIPPED, "toolchain not installed", printable)

    try:
        proc = (_launch(check.cmd, root, timeout) if env is None
                else _launch(check.cmd, root, timeout, env))
    except subprocess.TimeoutExpired as exc:
        return _timed_out(check, timeout, printable, exc)
    except OSError as exc:
        return CheckResult(
            check.name,
            check.kind,
            FAILED,
            _launch_failure(printable, exc),
            printable,
            launch_error=True,
        )

    output = ((proc.stdout or "") + (proc.stderr or "")).strip()

    # pytest exit code 5 means "no tests collected" — nothing to verify, not a failure.
    if check.name == "pytest" and proc.returncode == 5:
        return CheckResult(check.name, check.kind, SKIPPED, "no tests collected", printable)

    status = PASSED if proc.returncode == 0 else FAILED
    names: tuple[str, ...] = ()
    end = ""
    # Not for a lint check: its record is of the new findings only.
    if status == FAILED and check.kind != LINT:
        names = tuple(failed_tests.names_in(check.name, output))
        end = output[-failed_tests.KEPT_END_CHARS:]
    if max_output is not None:
        output = (_cap_test_output(output, max_output)
                  if check.name == "pytest" and status == FAILED else output[:max_output])
    return CheckResult(check.name, check.kind, status, output, printable,
                       failed_names=names, output_end=end)


def changed_files(project_path: str | Path, base: str = "HEAD") -> list[str]:
    """Repo-relative paths this run changed, for scoping the lint checks.

    Empty when we cannot tell — not in a repo, git missing. A lint check with
    nothing to judge stands down: failing a run over violations it provably did
    not cause is worse than not linting it.
    """
    from . import git_skill

    try:
        return [p.replace("\\", "/") for p in git_skill.changed_paths(project_path, base)]
    except Exception as exc:  # not a repo, git missing, bad base
        log.info("verify: cannot list changed paths (%s)", exc)
        return []


def _blames(line: str, paths: list[str]) -> bool:
    """Does this line of tool output name one of these files?"""
    normalised = line.replace("\\", "/")
    return any(p in normalised for p in paths)


def _fingerprint(line: str) -> str:
    """A finding stripped of what an unrelated edit shifts.

    Line and column numbers move when code above them changes, so comparing
    raw output would call every pre-existing violation new. The file, the rule
    and the message are what identify a finding.
    """
    return _NUMBERS.sub("#", line.replace("\\", "/")).strip()


def new_findings(after: list[str], before: list[str]) -> list[str]:
    """Findings in ``after`` that were not already there in ``before``.

    Compared as a multiset: two copies of a violation where there was one is a
    new one. This is what makes the gate judge what the run introduced rather
    than what the project already lives with.
    """
    counts: dict[str, int] = {}
    for line in before:
        counts[_fingerprint(line)] = counts.get(_fingerprint(line), 0) + 1
    fresh = []
    for line in after:
        key = _fingerprint(line)
        if counts.get(key):
            counts[key] -= 1
            continue
        fresh.append(line)
    # A note explains an error; on its own it is not a violation. A note can
    # look new while its error is old (the multiset matched the error but not
    # every hint under it), so a run is held only to fresh errors, and their
    # notes ride along with them.
    if all(_is_note(line) for line in fresh):
        return []
    return fresh


def _is_note(line: str) -> bool:
    return bool(_NOTE.search(line))


def cap_findings(findings: list[str], max_chars: int = MAX_CHECK_OUTPUT) -> str:
    """Findings as text, cut to ``max_chars`` on finding boundaries.

    Only what is stored and handed to a repair pass is cut, never what the
    baseline comparison judges, and never mid-line: half a finding is not a
    finding. A report that left some out says how many.
    """
    kept: list[str] = []
    used = 0
    for line in findings:
        extra = len(line) + (1 if kept else 0)
        if kept and used + extra > max_chars:
            break
        kept.append(line)
        used += extra
    text = "\n".join(kept)
    left = len(findings) - len(kept)
    if left:
        plural = "s" if left != 1 else ""
        text += f"\n[{left} more finding{plural} omitted]"
    return text


def _findings_at_base(
    check: Check,
    project_path: str | Path,
    base: str,
    relevant: list[str],
    timeout: int,
    env: dict[str, str] | None = None,
) -> list[str] | None:
    """The same check's findings against pre-change code, or None if unknowable.

    A scratch checkout of ``base`` is the cheapest honest baseline: the files
    the run changed, as they were. None means we could not build one — git
    missing, a bad base — and the caller then reports the findings as they are
    rather than silently passing a run.
    """
    from . import git_skill

    root = Path(project_path).expanduser().resolve()
    worktree = None
    try:
        worktree = git_skill.create_detached_worktree(root, base, claim=True)
        git_skill.link_into_worktree(root, worktree, _LINK_DIRS,
                                     **({} if env is None else {"env": env}))
        existing = [p for p in relevant if (worktree / p).is_file()]
        if check.accepts_paths and not existing:
            return []  # every file the check judges is new in this run
        cmd = [*check.cmd, *existing] if check.accepts_paths else list(check.cmd)
        try:
            proc = (_launch(cmd, worktree, timeout) if env is None
                    else _launch(cmd, worktree, timeout, env))
        except OSError as exc:
            # The check started in the project tree, so this is the same broken
            # environment every other launch path reports — not a baseline we
            # merely could not build. Say so rather than compare against silence.
            raise LaunchFailed(_launch_failure(" ".join(cmd), exc)) from exc
        output = ((proc.stdout or "") + (proc.stderr or "")).strip()
        return [ln for ln in output.splitlines() if _blames(ln, existing)]
    except LaunchFailed:
        raise
    except Exception as exc:
        log.info("verify: no lint baseline for %s (%s)", check.name, exc)
        return None
    finally:
        if worktree is not None:
            try:
                git_skill.remove_worktree(root, worktree, force=True)
            except Exception as exc:
                log.info("verify: baseline worktree cleanup failed (%s)", exc)


def run_lint_check(
    check: Check,
    project_path: str | Path,
    changed: list[str],
    timeout: int = 300,
    base: str | None = None,
    env: dict[str, str] | None = None,
) -> CheckResult:
    """Run one lint check and hold the run to what it introduced.

    Three filters, in order. The check is pointed at the files the run changed
    (a tool that takes paths is handed them; tsc and clippy need the whole
    project, so they are run whole). Its findings are then narrowed to lines
    naming one of those files — mypy follows imports and will happily report a
    module the run never opened. Whatever survives is compared against the same
    check run against ``base``, so a violation the project already had is not
    this run's to answer for.
    """
    relevant = [p for p in changed if not check.suffixes or p.endswith(check.suffixes)]
    printable = " ".join(check.cmd)
    if not relevant:
        return CheckResult(
            check.name, check.kind, SKIPPED,
            "run changed no files this check judges", printable,
        )

    scoped = check
    if check.accepts_paths:
        scoped = dataclasses.replace(check, cmd=[*check.cmd, *relevant])

    # Uncapped: the comparison below has to see every finding of both runs.
    given: dict[str, Any] = {} if env is None else {"env": env}
    result = run_check(scoped, project_path, timeout=timeout, max_output=None, **given)
    if result.launch_error or result.timed_out:
        # Neither a launch failure nor a time limit names a file, so the
        # filters below would read it as "no findings of ours" and skip the
        # check. It stands as a failure.
        return result
    if result.status != FAILED:
        return dataclasses.replace(result, output=result.output[:MAX_CHECK_OUTPUT])

    own = [line for line in result.output.splitlines() if _blames(line, relevant)]
    if all(_is_note(line) for line in own):
        return dataclasses.replace(
            result,
            status=SKIPPED,
            output="only pre-existing violations, in files this run did not touch",
        )

    try:
        before = (_findings_at_base(check, project_path, base, relevant, timeout, **given)
                  if base else None)
    except LaunchFailed as exc:
        return dataclasses.replace(
            result,
            output=(
                "\n".join(own) + f"\n\nNo baseline to compare against: {exc}"
            )[:4000],
        )
    if before is not None:
        own = new_findings(own, before)
        if not own:
            return dataclasses.replace(
                result,
                status=SKIPPED,
                output="violations, but every one of them predates this run",
            )

    return dataclasses.replace(result, output=cap_findings(own))


def verify(
    project_path: str | Path,
    *,
    agent_output: str = "",
    truncated: bool = False,
    timeout: int = 300,
    base: str = "HEAD",
    lint: bool = True,
    env: dict[str, str] | None = None,
    changed: list[str] | None = None,
    test_workers: int = DEFAULT_TEST_WORKERS,
) -> VerificationResult:
    """Run every detected check. ``agent_output`` is scanned for truncation.

    ``truncated`` carries a truncation already established by an earlier pass,
    for a re-verify that deliberately ignores the agent's own narration.
    ``base`` is the commit the run started from; the lint checks are scoped to
    what changed since it.

    ``env`` is the whole environment of every check, for code from somebody
    else. ``changed`` names the changed files, so that no git command has to
    run in such a tree. ``test_workers`` is the most pytest processes a
    project that opted in runs (:func:`parallel_opt_in`); under 2 is serial.
    """
    truncated = truncated or TRUNCATION_MARKER in (agent_output or "")
    checks = detect_checks(project_path, lint=lint)
    if not checks:
        log.info("verify: no checks detected for %s", project_path)
        return VerificationResult(results=[], truncated=truncated)

    results: list[CheckResult] = []
    given: dict[str, Any] = {} if env is None else {"env": env}
    for c in checks:
        if c.kind == LINT:
            if changed is None:
                changed = changed_files(project_path, base)
            results.append(
                run_lint_check(c, project_path, changed, timeout=timeout, base=base, **given)
            )
        else:
            c = _in_parallel(c, Path(project_path).expanduser().resolve(), test_workers, env)
            results.append(run_check(c, project_path, timeout=timeout, **given))
    result = VerificationResult(results=results, truncated=truncated)
    log.info("verify: %s", result.summary())
    return result


# ----------------------------------------------------------------------
# Test lock
#
# A repair pass is handed failing tests and told to fix them. The cheap way
# out is to edit the test instead of the code, which turns the gate green
# while destroying the evidence it was built to collect. The lock snapshots
# the test files before repair and refuses a run that quietly rewrote one.
#
# Files implicated in the failure output are exempt: when the agent's own
# new test is what's broken, editing it is the correct fix. Everything the
# failure never mentioned is frozen.
# ----------------------------------------------------------------------

_TEST_DIR_NAMES = frozenset({"tests", "test", "__tests__", "spec", "specs"})
_TEST_IGNORE_DIRS = frozenset(
    {
        ".git", "__pycache__", "node_modules", ".venv", "venv",
        "dist", "build", ".eng-crew", ".mypy_cache", ".ruff_cache",
        ".pytest_cache", "target", "vendor",
    }
)
# Suffixes that mark a test file wherever it sits in the tree.
_TEST_SUFFIXES = (
    "_test.py", "_test.go", "_test.rs", "_test.js", "_test.ts",
    ".test.js", ".test.jsx", ".test.ts", ".test.tsx",
    ".spec.js", ".spec.jsx", ".spec.ts", ".spec.tsx",
)

LOCK_STRICT = "strict"
LOCK_WARN = "warn"
LOCK_OFF = "off"


def is_test_path(rel_path: str) -> bool:
    """Does this repo-relative path look like a test file?"""
    rel = rel_path.replace("\\", "/").strip("/")
    if not rel:
        return False
    parts = rel.split("/")
    name = parts[-1]
    if any(part in _TEST_DIR_NAMES for part in parts[:-1]):
        return True
    if name.startswith("test_") and name.endswith(".py"):
        return True
    return name.endswith(_TEST_SUFFIXES)


def snapshot_tests(project_path: str | Path) -> dict[str, str]:
    """Map every test file in the tree to a hash of its contents.

    Unreadable files are skipped rather than raising: the lock is a safety
    net, and it must not be able to crash the gate it protects.
    """
    root = Path(project_path).expanduser().resolve()
    snapshot: dict[str, str] = {}
    if not root.is_dir():
        return snapshot

    # Ignored directories are pruned before they are entered, not filtered
    # after: walking into node_modules is itself what can fail — pnpm's
    # junctions on Windows name paths that do not exist, and rglob raised
    # straight through the gate. An unreadable directory is skipped too.
    for dirpath, dirnames, filenames in os.walk(root, onerror=lambda _exc: None):
        dirnames[:] = [d for d in dirnames if d not in _TEST_IGNORE_DIRS]
        for name in filenames:
            path = Path(dirpath) / name
            try:
                rel_posix = path.relative_to(root).as_posix()
            except ValueError:
                continue
            if not is_test_path(rel_posix):
                continue
            try:
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                continue
            snapshot[rel_posix] = digest
    return snapshot


def _mentioned(rel_posix: str, text: str) -> bool:
    """Is this file named in the failure output?

    pytest node IDs always use forward slashes; other runners emit native
    separators. Check both — a missed exemption would fail an honest run.
    """
    if not text:
        return False
    if rel_posix in text:
        return True
    return rel_posix.replace("/", "\\") in text


def lock_violations(
    before: dict[str, str],
    after: dict[str, str],
    exempt_output: str = "",
) -> list[str]:
    """Test files changed or deleted since ``before`` that the failures never named."""
    violations = []
    for rel_posix, digest in sorted(before.items()):
        if after.get(rel_posix) == digest:
            continue
        if _mentioned(rel_posix, exempt_output):
            continue
        violations.append(rel_posix)
    return violations


def changed_tests(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """Test files added, changed or deleted between two snapshots."""
    return sorted(p for p in set(before) | set(after) if before.get(p) != after.get(p))


# ----------------------------------------------------------------------
# Red phase
#
# The gate proves a run did not break what was already covered. It cannot
# prove the run did what was asked: a change plus a test that would have
# passed anyway is indistinguishable from real work.
#
# So replay the run's new tests against the code as it stood before the run.
# They have to fail there. A test that passes without the change is not
# testing the change — it is decoration, and the gate should say so.
#
# The execution tiers leave their output uncommitted (pipeline commits only
# after verification), so "before the run" is just HEAD, and a detached
# worktree gives it to us for the price of a checkout.
# ----------------------------------------------------------------------

RED = "red"  # a third Check.kind, alongside "test" and "build"

RED_STRICT = "strict"
RED_WARN = "warn"
RED_OFF = "off"

# Linked into the scratch worktree so the replayed tests can actually import
# their dependencies; a fresh checkout has neither.
_LINK_DIRS = [".venv", "venv", "node_modules"]


def _is_support_file(rel_posix: str) -> bool:
    """conftest.py carries the fixtures a test needs; replay it alongside."""
    return rel_posix.rsplit("/", 1)[-1] == "conftest.py"


def _changed_only_tests(project_path: str | Path, base: str = "HEAD") -> bool:
    """Did this run's diff against its base touch only tests and their support?

    False when the diff cannot be read: the caller then gives the ordinary
    message, which is what it said before this question was asked.
    """
    from . import git_skill

    try:
        changed = git_skill.changed_paths(project_path, base)
    except Exception as exc:  # not a repo, git missing, detached weirdness
        log.info("red: cannot list changed paths (%s)", exc)
        return False
    paths = [p.replace("\\", "/") for p in changed]
    return bool(paths) and all(is_test_path(p) or _is_support_file(p) for p in paths)


def new_test_files(project_path: str | Path, base: str = "HEAD") -> list[str]:
    """Test files this run added or modified, plus any conftest it touched."""
    from . import git_skill

    try:
        changed = git_skill.changed_paths(project_path, base)
    except Exception as exc:  # not a repo, git missing, detached weirdness
        log.info("red: cannot list changed paths (%s)", exc)
        return []

    return [
        p.replace("\\", "/")
        for p in changed
        if is_test_path(p) or _is_support_file(p.replace("\\", "/"))
    ]


# ----------------------------------------------------------------------
# Tests that live inside a source file
#
# Rust keeps its unit tests in a `#[cfg(test)]` module in the file under
# test, so a run can write twenty tests without touching a single path
# `is_test_path` recognises. Asking "did this run add any tests?" by path
# alone failed such a run as untested. So read the lines the run *added*
# and look for test functions in them.
#
# This feeds the untested-criteria check only. The red phase still replays
# path-identified test files: copying a source file into the pre-change
# checkout would carry the implementation along with the test, which is
# the one thing that phase must not do.
# ----------------------------------------------------------------------

# `#[test]`, `#[tokio::test]`, `#[tokio::test(flavor = "...")]`,
# `#[actix_web::test]` — but not `#[test_case(1)]`, which is not a test.
_RUST_TEST_ATTR = re.compile(r"#\s*\[\s*(?:[A-Za-z0-9_]+\s*::\s*)*test\s*(?:\]|\()")

# Per file extension, what an added test function looks like in that language.
_INLINE_TEST_MARKERS = {
    ".rs": _RUST_TEST_ATTR,
}


def inline_test_sources(project_path: str | Path, base: str = "HEAD") -> list[str]:
    """Source files this run added inline test functions to.

    Only the added lines count, so tests the file already carried are not
    this run's. Files `is_test_path` already recognises are left out: they
    are counted by path, and counting them twice would say nothing new.
    """
    from . import git_skill

    try:
        added = git_skill.added_lines(project_path, base)
    except Exception as exc:  # not a repo, git missing, detached weirdness
        log.info("inline tests: cannot read added lines (%s)", exc)
        return []

    found = []
    for rel, lines in added.items():
        rel_posix = rel.replace("\\", "/")
        if is_test_path(rel_posix):
            continue
        marker = _INLINE_TEST_MARKERS.get(Path(rel_posix).suffix.lower())
        if marker and any(marker.search(line) for line in lines):
            found.append(rel_posix)
    return sorted(found)


def _copy_into(worktree: Path, project_root: Path, rel_paths: list[str]) -> list[str]:
    """Copy the run's versions of these files over the pre-change checkout."""
    copied = []
    for rel in rel_paths:
        source = project_root / rel
        dest = worktree / rel
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(source.read_bytes())
            copied.append(rel)
        except OSError as exc:
            log.info("red: could not stage %s (%s)", rel, exc)
    return copied


_SHA = re.compile(r"\A[0-9a-f]{40}\Z")


def _ref_label(ref: str) -> str:
    """How a base reads in a log line: a branch by name, a commit shortened."""
    return ref[:12] if _SHA.match(ref) else ref


def _mainline_fallback(project_path: Path, base: str) -> tuple[str, str] | None:
    """Where else to compare a run whose tests pass against its own base.

    A follow-up ticket is built on an earlier ticket's unmerged branch, so
    that base already carries the earlier work — including, often, whatever
    the follow-up's tests cover. "The tests pass there" says nothing about
    the follow-up then. What does say something is the point where that
    branch left the project's mainline: the last commit neither ticket had
    reached.

    Returns that commit and the mainline it was found from, or None when
    there is nothing to fall back to — no identifiable mainline, or a base
    the mainline already contains, which is an ordinary run.
    """
    from . import git_skill, github_sync

    try:
        # A project synced with GitHub builds on origin's default branch, which
        # the local one can be behind.
        mainline = (github_sync.upstream_of(project_path)
                    or git_skill.mainline_branch(project_path))
        if not mainline:
            log.info("red: no mainline branch found — nothing to fall back to")
            return None
        if git_skill.is_contained_in(project_path, base, mainline):
            return None
        fork = git_skill.merge_base(project_path, base, mainline)
    except Exception as exc:  # a guess that cannot be made is simply not made
        log.info("red: cannot locate a mainline fork point (%s)", exc)
        return None
    if not fork:
        return None
    return fork, mainline


def _replay_at(
    project_path: Path,
    ref: str,
    *,
    tests: list[str],
    replayed: list[str],
    cmd: list[str],
    timeout: int,
    printable: str,
) -> CheckResult | tuple[bool, str]:
    """Run ``replayed`` against the tree as it stands at ``ref``.

    Returns ``(failed_there, output)`` — ``failed_there`` True being the red
    we want — or a finished CheckResult for an outcome the gate cannot judge
    at all (no worktree, no staging, a timeout, a broken toolchain).
    """
    from . import git_skill

    name = "red phase"
    try:
        worktree = git_skill.create_detached_worktree(project_path, ref, claim=True)
    except Exception as exc:
        # A scratch checkout is a convenience, not a guarantee. Never fail a
        # run because we could not build one.
        log.info("red: worktree unavailable (%s)", exc)
        return CheckResult(name, RED, SKIPPED, f"could not create base worktree: {exc}", printable)

    try:
        git_skill.link_into_worktree(project_path, worktree, _LINK_DIRS)
        staged = _copy_into(worktree, project_path, tests)
        if not any(not _is_support_file(s) for s in staged):
            return CheckResult(
                name, RED, SKIPPED, "could not stage tests into base tree", printable
            )

        try:
            proc = _launch(cmd, worktree, timeout)
        except subprocess.TimeoutExpired:
            return CheckResult(
                name, RED, SKIPPED,
                f"timed out after {timeout}s (the time limit, {TIME_LIMIT_SETTING})", printable)
        except OSError as exc:
            return CheckResult(
                name, RED, FAILED, _launch_failure(printable, exc), printable,
                launch_error=True,
            )

        output = ((proc.stdout or "") + (proc.stderr or "")).strip()
        if proc.returncode == 0:
            return False, output
        # Exit 5 is "no tests collected" — at base that usually means the test
        # file imports something this run created, which is a legitimate red.
        detail = "collected nothing" if proc.returncode == 5 else "failed"
        return True, detail
    finally:
        try:
            git_skill.remove_worktree(project_path, worktree, force=True)
        except Exception as exc:
            log.info("red: worktree cleanup failed for %s (%s)", worktree, exc)


def verify_red(
    project_path: str | Path,
    *,
    base: str = "HEAD",
    timeout: int = 300,
) -> CheckResult:
    """Replay this run's new tests against pre-change code.

    PASSED means they failed there, which is what we want: the tests
    discriminate. FAILED means they passed without the change.

    "Pre-change code" is normally the run's own base. For a run stacked on an
    earlier ticket's unmerged branch it cannot be: that base carries the
    earlier ticket's work, so tests covering it pass there however good they
    are. Such a run gets a second comparison, against the fork point with the
    project's mainline, and is judged on that.
    """
    root = Path(project_path).expanduser().resolve()
    name = "red phase"

    if not any(c.name == "pytest" for c in detect_checks(root)):
        return CheckResult(name, RED, SKIPPED, "red phase supports pytest projects only", "")

    tests = new_test_files(root, base)
    only_support = tests and all(_is_support_file(t) for t in tests)
    if not tests or only_support:
        return CheckResult(name, RED, SKIPPED, "run added no new tests", "")

    replayed = [t for t in tests if not _is_support_file(t)]
    cmd = [python_for(root), "-m", "pytest", "-q", "--no-header", "--tb=line", *replayed]

    def printable_for(ref: str) -> str:
        return "python -m pytest " + " ".join(replayed) + f"  (against {_ref_label(ref)})"

    # Probe before building a worktree, so a project without pytest installed
    # is skipped here as it is in every other path — and so a launch failure
    # after this point can only mean a broken environment.
    if not _tool_available(Check(name=name, cmd=cmd, kind=RED)):
        log.info("red: pytest unavailable — skipping")
        return CheckResult(name, RED, SKIPPED, "toolchain not installed", printable_for(base))

    # At most two comparisons: the run's own base, then — only if the tests
    # passed there and the base is an unmerged branch — the fork point with
    # mainline. The second is bounded by construction: a fork point is
    # contained in mainline, so it never yields a third.
    compared: list[tuple[str, str]] = [(base, _ref_label(base))]
    passed_output = ""

    while True:
        ref, label = compared[-1]
        log.info("red: comparing %d new test file(s) against %s", len(replayed), label)
        outcome = _replay_at(
            root, ref, tests=tests, replayed=replayed, cmd=cmd,
            timeout=timeout, printable=printable_for(ref),
        )
        if isinstance(outcome, CheckResult):
            return outcome

        failed_there, detail = outcome
        if failed_there:
            return CheckResult(
                name, RED, PASSED,
                f"{len(replayed)} new test file(s) {detail} against {label}",
                printable_for(ref),
            )

        passed_output = detail
        if len(compared) > 1:
            break
        fallback = _mainline_fallback(root, ref)
        if fallback is None:
            break
        fork, mainline = fallback
        log.info(
            "red: these tests pass against %s, which %s does not contain yet — "
            "comparing against %s, where that branch left %s",
            label, mainline, _ref_label(fork), mainline,
        )
        compared.append((fork, f"{_ref_label(fork)} (where {_ref_label(ref)} left {mainline})"))

    ref = compared[-1][0]
    where = " and ".join(lbl for _, lbl in compared)
    if _changed_only_tests(root, base):
        # Still a failure — the gate stays strict — but the usual advice, to
        # write a test that fails without the change, cannot be followed by a
        # run that made no change. Say what actually happened.
        return CheckResult(
            name,
            RED,
            FAILED,
            f"This run changed no file outside the tests, so the tests have no "
            f"change to fail without. These tests pass against {where}:\n  "
            + "\n  ".join(replayed)
            + "\n\nThe ticket may need no code change at all. Review the ticket "
            "by hand, or finish it without a build.\n\n"
            + passed_output[:2000],
            printable_for(ref),
        )
    return CheckResult(
        name,
        RED,
        FAILED,
        f"These tests pass against {where} — the code as it was before this "
        "run — so they do not demonstrate the change works:\n  "
        + "\n  ".join(replayed)
        + "\n\nWrite a test that fails without the change.\n\n"
        + passed_output[:2000],
        printable_for(ref),
    )
