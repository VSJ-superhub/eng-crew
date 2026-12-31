"""A person checks a pull request of a shared repository, then decides.

Only for a shared project whose GitHub import is on (:mod:`eng_crew.github_sync`):
its repository, its ``gh`` account and its redaction. Other projects make no
call here.

Three things happen, each asked for by a person:

  - :func:`check` combines the pull request's exact head commit with the newest
    default branch in a claimed worktree of its own, runs the verification gate
    there and has the ticket reviewer judge the diff against the linked issue's
    ``Done when`` list. The person's checkout is never moved.
  - :func:`merge` approves and merges, in plain code, and refuses when a rule
    says so. It binds the merge to the checked head commit.
  - :func:`request_changes` posts the person's reasons as a GitHub review.

No eng-crew robot and no agent session can start one (:func:`_person`).

A check runs somebody else's code on this computer. It accepts only a branch of
the same repository by an owner, member or collaborator, and its processes get
no eng-crew secret, no credential-named variable and no live data directory.
That is not full isolation: the code runs as this computer's user.
"""
from __future__ import annotations

import logging
import os
import re
import secrets
import subprocess
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import (
    console,
    git_skill,
    github_sync,
    hooks,
    lessons,
    models,
    prompts,
    pull_requests,
    review,
    shipping,
    tickets,
    tracker,
    verify,
)

log = logging.getLogger(__name__)

PASSED = "passed"
FAILED = "failed"
DID_NOT_RUN = "did_not_run"
NO_VERDICT = "none"

#: What one check may spend on the reviewer when nothing is configured.
DEFAULT_LIMIT_USD = 1.0

#: What the reviewer judges when no linked issue says when it is done.
GENERAL_CRITERIA = (
    "- The change does what its title says and has no clear mistake.\n"
    "- The change does nothing harmful and sends no data away.\n"
    "- The change does not remove or weaken a test."
)

_LEASE_PREFIX = "github.shared_review:"
_LEASE_STALE_SECONDS = 3600.0
#: GitHub lists no more commits of one pull request than this.
_COMMIT_LIMIT = 250
_GREEN = frozenset({"success", "neutral", "skipped"})

# The estimate of one review: a CLI session's own system prompt, the reply, and
# the fewest characters of diff that are worth a paid call.
_SESSION_TOKENS = 20_000
_REPLY_TOKENS = 2_000
_CHARS_PER_TOKEN = 3
_MIN_DIFF_CHARS = 1_000


class Refused(ValueError):
    """Nothing was done, and why, in words for a person."""


@dataclass
class Waiting:
    number: int
    title: str
    author: str
    url: str
    requested: bool = False
    #: Why this computer does not run it, or "".
    blocked: str = ""


@dataclass
class Report:
    """What one check saw."""
    number: int
    title: str
    author: str
    url: str
    head_sha: str
    base_sha: str
    default_branch: str
    files: list[str] = field(default_factory=list)
    added: int = 0
    removed: int = 0
    changed: str = ""
    tests: str = DID_NOT_RUN
    tests_detail: str = ""
    tests_output: str = ""
    verdict: str = NO_VERDICT
    reasons: str = ""
    judged_against: str = ""
    unseen: list[str] = field(default_factory=list)
    generated: list[str] = field(default_factory=list)
    issues: list[int] = field(default_factory=list)
    cost_usd: float = 0.0
    limit_usd: float = DEFAULT_LIMIT_USD
    #: Why this person cannot merge it, or "".
    cannot_merge: str = ""
    #: The check merged the default branch into it to keep two lessons.
    kept_lessons: bool = False


@dataclass
class Merged:
    number: int
    url: str
    sha: str
    issues_closed: list[int] = field(default_factory=list)
    issues_open: list[int] = field(default_factory=list)
    shipped: list[int] = field(default_factory=list)
    override_reason: str = ""


# ── Who may ask, and for which project ───────────────────────────────────────

def _person(actor: str, what: str) -> str:
    who = (actor or "").strip()
    if not who or who.lower() in tickets.ROBOTS:
        raise Refused(f"only a person can {what} — {actor!r} is not a person")
    if hooks.in_agent_session():
        raise Refused(f"only a person can {what} — this is an eng-crew agent session")
    return who


def _project(project_path: str) -> str:
    path = tracker.normalize_project_path(str(project_path or "").strip())
    if not path or not github_sync.enabled(path):
        raise Refused("this is only for a shared project with the GitHub import on "
                      "(`eng-crew shared <path> on`, `eng-crew github-sync <path> on`)")
    return path


@contextmanager
def _reported(session_secrets: tuple[str, ...] = ()) -> Iterator[None]:
    """A ``gh`` or git failure as a refusal a person can read, with no token."""
    try:
        yield
    except (github_sync.GitHubError, git_skill.GitError, OSError) as exc:
        raise Refused(github_sync.redact(" ".join(str(exc).split()),
                                         session_secrets)[:400]) from None


@contextmanager
def _lease(path: str, number: int) -> Iterator[None]:
    """One check or merge of a pull request at a time, across processes."""
    key = f"{_LEASE_PREFIX}{tracker.project_path_key(path)}:{number}"
    token = uuid.uuid4().hex
    if not tracker.claim_app_state(key, token, stale_after=_LEASE_STALE_SECONDS):
        raise Refused(f"pull request #{number} is being checked or merged now")
    try:
        yield
    finally:
        tracker.delete_app_state(key, expected=token)


# ── Reading GitHub ───────────────────────────────────────────────────────────

def _clean(text: Any) -> str:
    """Text from somebody else, safe to print in a terminal."""
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", "",
                  str(text or "")).strip()


def _login(value: Any) -> str:
    return str((value or {}).get("login") or "")


def _same(a: str, b: str) -> bool:
    return bool(a) and a.casefold() == b.casefold()


def _pull(session: Any, number: int) -> dict[str, Any]:
    pull = dict(session.api(f"repos/{session.repo.name}/pulls/{int(number)}"))
    if pull.get("state") != "open":
        raise Refused(f"pull request #{number} is not open")
    return pull


def _head(pull: dict[str, Any]) -> str:
    sha = str((pull.get("head") or {}).get("sha") or "")
    if not re.fullmatch(r"[0-9a-f]{40,64}", sha):
        raise Refused("GitHub did not name the head commit")
    return sha


def _ineligible(session: Any, pull: dict[str, Any], default: str) -> str:
    """Why this computer does not run the pull request's code, or ""."""
    head_repo = str((((pull.get("head") or {}).get("repo")) or {}).get("full_name") or "")
    if head_repo.casefold() != session.repo.name.casefold():
        return "its branch is in a different repository (a fork)"
    if not github_sync._trusted(pull):
        return "its author is not an owner, member or collaborator of the repository"
    base = str((pull.get("base") or {}).get("ref") or "")
    if base != default:
        return f"it goes into {_clean(base) or 'no branch'}, not into {default}"
    return ""


def _newest_default(path: str) -> tuple[str, str]:
    """(name, commit) of origin's default branch, fetched now."""
    if not github_sync.fetch(path):
        raise Refused("could not fetch origin")
    ref = github_sync.default_ref(path)
    sha = git_skill.rev_parse(path, ref) if ref else None
    if not ref or not sha:
        raise Refused("origin has no default branch")
    return ref.removeprefix("origin/"), sha


# ── The list ─────────────────────────────────────────────────────────────────

def waiting(project_path: str) -> list[Waiting]:
    """The open pull requests that wait for this person's review.

    Not their own, not a draft, and not one they already approved or asked
    changes on at its present head commit.
    """
    path = _project(project_path)
    with _reported():
        session = github_sync._Session(path)
    with _reported(session.secrets):
        ref = github_sync.default_ref(path)
        default = ref.removeprefix("origin/") if ref else _newest_default(path)[0]
        found = []
        for pull in session.pages(f"repos/{session.repo.name}/pulls?state=open"):
            author = _login(pull.get("user"))
            if _same(author, session.login) or pull.get("draft"):
                continue
            number = int(pull["number"])
            head = str((pull.get("head") or {}).get("sha") or "")
            answered = any(
                _same(_login(r.get("user")), session.login) and r.get("commit_id") == head
                and r.get("state") in ("APPROVED", "CHANGES_REQUESTED")
                for r in session.pages(f"repos/{session.repo.name}/pulls/{number}/reviews"))
            if answered:
                continue
            found.append(Waiting(
                number, _clean(pull.get("title")), _clean(author),
                _clean(pull.get("html_url")),
                requested=any(_same(_login(u), session.login)
                              for u in pull.get("requested_reviewers") or []),
                blocked=_ineligible(session, pull, default),
            ))
    return sorted(found, key=lambda w: (not w.requested, w.number))


# ── The check ────────────────────────────────────────────────────────────────

_SENSITIVE_NAME = re.compile(
    r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|WEBHOOK|CREDENTIAL|PRIVATE|DSN|COOKIE|SIGNATURE"
    r"|AUTH|ASKPASS|CONNECTION_?STRING|_(?:PAT|PWD|PASS)$", re.IGNORECASE)
_URL_PASSWORD = re.compile(r"://[^/\s:@]*:[^/\s@]+@")


def check_environment(project_path: str, worktree: str | Path) -> dict[str, str]:
    """The whole environment of the processes that run a pull request's code.

    This process's environment without eng-crew's settings and secrets, without
    every variable that names or holds a credential, and with a scratch data
    directory.
    """
    in_project = {name for file in console._ENV_FILE_NAMES
                  for name in console._env_names(Path(project_path) / file)}
    env = {}
    for name, value in console.session_env(allowed=set()).items():
        key = name.upper()
        if key.startswith("ENG_CREW_") or _SENSITIVE_NAME.search(name):
            continue
        if key in in_project and not console._essential(key):
            continue
        if _URL_PASSWORD.search(value) or github_sync._SECRET.search(value):
            continue
        env[name] = value
    scratch = hooks.session_env(str(worktree))
    env.update(scratch)
    env.update({
        "GH_CONFIG_DIR": str(Path(scratch[hooks.DATA_DIR_VAR]) / "gh"),
        "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never", "CI": "1",
    })
    return env


def _combine(worktree: Path, head_sha: str) -> bool:
    """Merge the head into the worktree, with no commit and no hook."""
    done = subprocess.run(
        ["git", "-c", f"core.hooksPath={worktree / '.no-hooks'}",
         "-c", "user.name=eng-crew", "-c", "user.email=eng-crew@localhost",
         "merge", "--no-ff", "--no-commit", head_sha],
        cwd=worktree, stdin=subprocess.DEVNULL, capture_output=True,
        encoding="utf-8", errors="replace",
        env={**os.environ, "GIT_LFS_SKIP_SMUDGE": "1"},
    )
    return done.returncode == 0


def _keep_lessons(session: Any, path: str, pull: dict[str, Any], base_sha: str,
                  head_sha: str) -> str:
    """The head to check. An eng-crew pull request whose only conflict is two
    lessons first gets the default branch merged into it (eng_crew.lessons)."""
    branch = str((pull.get("head") or {}).get("ref") or "")
    if not branch.startswith(pull_requests.REMOTE_PREFIX):
        return head_sha
    tip = lessons.mergeable(path, head_sha, base_sha)
    if tip != head_sha:
        try:
            pull_requests._push(path, session, tip, branch)
        except pull_requests.Refused as exc:
            log.warning("could not keep both lessons of %s: %s", branch, exc)
            return head_sha
    return tip


def _run_gate(path: str, number: int, default: str, base_sha: str, head_sha: str,
              files: list[str], settings: Any) -> tuple[str, str, str]:
    """(status, one line, failure output) of the checks on the combined code."""
    root = git_skill.repo_root(path)
    worktree = git_skill.create_detached_worktree(root, base_sha, name=f"pr-{number}",
                                                  claim=True)
    try:
        if not _combine(worktree, head_sha):
            return DID_NOT_RUN, f"the pull request conflicts with {default}", ""
        env = check_environment(path, worktree)
        git_skill.link_into_worktree(root, worktree, verify._LINK_DIRS, env=env)
        result = verify.verify(
            worktree, base=base_sha, env=env,
            changed=[f for f in files if (worktree / f).is_file()],
            lint=bool(getattr(settings, "verification_lint", True)),
            timeout=int(getattr(settings, "verification_timeout", 300)),
            test_workers=int(getattr(settings, "verification_test_workers",
                                     verify.DEFAULT_TEST_WORKERS)),
        )
    finally:
        try:
            git_skill.remove_worktree(root, worktree, force=True)
        except Exception as exc:
            log.warning("could not remove the check worktree %s: %s", worktree, exc)
    ran = ", ".join(r.name for r in result.results if r.status == verify.PASSED)
    if result.failures:
        names = ", ".join(r.name for r in result.failures)
        output = console.redact(result.failure_report(), console.secret_values(path))
        note = result.time_limit_note()
        return FAILED, f"{names} — {note}" if note else names, _clean(output)
    if not any(r.kind == "test" and r.status == verify.PASSED for r in result.results):
        return DID_NOT_RUN, "no test ran — eng-crew found no test that it can run", ""
    return PASSED, ran, ""


# Closing keywords as GitHub reads them.
_CLOSES = re.compile(
    r"\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\b\s*:?\s+"
    r"(?:(?P<repo>[\w.-]+/[\w.-]+)?#|https://[^/\s]+/(?P<url_repo>[\w.-]+/[\w.-]+)/issues/)"
    r"(?P<number>\d+)", re.IGNORECASE)


def closing_issues(body: Any, repo: str) -> list[int]:
    """The issues of ``repo`` that a pull request with this text closes."""
    lines = github_sync._outside_code(github_sync._clean_body(body))
    text = re.sub(r"`[^`\n]*`", "", "\n".join(lines))
    found: list[int] = []
    for match in _CLOSES.finditer(text):
        named = match.group("repo") or match.group("url_repo") or repo
        if named.casefold() == repo.casefold() and int(match.group("number")) not in found:
            found.append(int(match.group("number")))
    return found


def _linked(session: Any, pull: dict[str, Any]) -> tuple[list[int], str, str]:
    """(issues, criteria, what the reviewer judges against)."""
    issues, listed, criteria = [], [], []
    for number in closing_issues(pull.get("body"), session.repo.name):
        issue = session.issue(number)
        if not issue or "pull_request" in issue:
            continue
        issues.append(number)
        # Issue text steers the reviewer only from somebody who may write it.
        found = github_sync.criteria_from(issue.get("body")) if github_sync._trusted(issue) else ""
        if found:
            listed.append(number)
            criteria.append(f"Issue #{number}:\n{found}")
    if criteria:
        which = ", ".join(f"#{n}" for n in listed)
        return issues, "\n\n".join(criteria), f'the "Done when" list of issue {which}'
    return issues, GENERAL_CRITERIA, 'general checks only: no linked issue has a "Done when" list'


def _estimate(chars: int, price: dict[str, float], sandboxed: bool) -> float:
    """What one review of a prompt of ``chars`` characters costs, at most about."""
    rate = max(price["input"], price.get("cache_write", 0.0))
    tokens = chars / _CHARS_PER_TOKEN + (_SESSION_TOKENS if sandboxed else 0)
    return (tokens * rate + _REPLY_TOKENS * price["output"]) / 1_000_000


def _review(report: Report, pull: dict[str, Any], criteria: str, diff: str,
            settings: Any) -> None:
    """Ask the reviewer once, inside the cost limit. Fills the report."""
    from .agents.base import BaseAgent

    diff, removed = review.strip_generated(diff)
    report.generated = sorted({*removed, *(f for f in report.files if review.is_generated(f))})
    real = [f for f in report.files if not review.is_generated(f)]
    if not diff.strip():
        report.reasons = "there is no change that the reviewer can read"
        return
    try:
        reviewer = review.reviewer_config(settings)
    except review.ReviewUnavailable as exc:
        report.reasons = f"the review did not run: {exc}"
        return

    nonce = secrets.token_hex(8)

    def prompt(shown: str) -> str:
        return prompts.render(
            "review-pull-request", nonce=nonce, criteria=criteria,
            judged=report.judged_against,
            title=str(pull.get("title") or ""), body=str(pull.get("body") or "")[:8000],
            verification=_tests_line(report), diff=shown,
            file_context=review._file_context(shown, real, report.generated),
        )

    price = models.price_for(reviewer["model"])
    most = review.max_diff_chars(settings)
    if _estimate(len(prompt("")) + len(diff), price, reviewer["sandbox"]) > report.limit_usd:
        spare = report.limit_usd - _estimate(len(prompt("")), price, reviewer["sandbox"])
        rate = max(price["input"], price.get("cache_write", 0.0))
        fits = int(spare * 1_000_000 / rate * _CHARS_PER_TOKEN) if rate and spare > 0 else 0
        if fits < _MIN_DIFF_CHARS:
            report.reasons = (f"the review did not run: it costs more than the "
                              f"${report.limit_usd:.2f} limit of a check "
                              f"(ENG_CREW_PR_CHECK_BUDGET_USD)")
            return
        most = min(most, fits)
    if len(diff) > most:
        diff = diff[:most] + git_skill.TRUNCATION_NOTE
    report.unseen = review.files_not_shown(diff, real)

    extra: dict[str, Any] = {}
    if reviewer["sandbox"]:
        extra = {**review.SANDBOX_KWARGS, "max_budget_usd": report.limit_usd}
    try:
        result = BaseAgent(settings).call(
            prompt(diff), role=review.REVIEWER_ROLE, extra=extra,
            override={"provider": reviewer["provider"], "model": reviewer["model"]},
        )
    except Exception as exc:
        report.reasons = github_sync.redact(f"the reviewer could not be reached: {exc}")[:400]
        return
    report.cost_usd = float(result.cost_usd or 0.0)

    lines = (result.text or "").strip().splitlines()
    told = [line for line in lines if re.match(r"[\s*_>-]*CHANGED\s*:", line, re.IGNORECASE)]
    report.changed = _clean(" ".join(
        line.split(":", 1)[1].strip(" *_") for line in told))[:400]
    rest = "\n".join(line for line in lines if line not in told).strip()
    if not rest:
        report.reasons = "the reviewer returned nothing"
        return
    verdict, reasons = review.parse_verdict(rest)
    report.verdict = NO_VERDICT if verdict == review.UNAVAILABLE else verdict
    report.reasons = _clean(reasons)[:2000]


def _own_reason(session: Any, path: str, pull: dict[str, Any], base_sha: str) -> str:
    """Why this pull request is the signed-in person's own work, or ""."""
    if _same(_login(pull.get("user")), session.login):
        return f"you opened it ({session.login})"
    number, head = int(pull["number"]), _head(pull)
    rows = session.pages(f"repos/{session.repo.name}/pulls/{number}/commits")
    if len(rows) >= _COMMIT_LIMIT:
        return "it has too many commits to see whether you wrote one"
    if any(_same(_login(row.get(part)), session.login)
           for row in rows for part in ("author", "committer")):
        return f"you wrote some of its commits ({session.login})"
    # GitHub names no login for an address it does not know.
    try:
        email = git_skill._git(["config", "user.email"], cwd=Path(path))
    except git_skill.GitError:
        email = ""
    written = git_skill._git(["log", "--format=%ae%n%ce", f"{base_sha}..{head}"],
                             cwd=Path(path)).splitlines()
    if email and any(_same(line.strip(), email) for line in written):
        return f"you wrote some of its commits ({email})"
    return ""


def check(project_path: str, number: int, actor: str, *, settings: Any = None) -> Report:
    """Test and review one pull request, for a person. Raises :class:`Refused`."""
    who = _person(actor, "check a pull request")
    path = _project(project_path)
    cfg = review._settings(settings)
    with _lease(path, number):
        with _reported():
            session = github_sync._Session(path)
        with _reported(session.secrets):
            pull = _pull(session, number)
            default, base_sha = _newest_default(path)
            reason = _ineligible(session, pull, default)
            if reason:
                raise Refused(f"eng-crew does not run pull request #{number} on this "
                              f"computer: {reason}")
            head_sha = _head(pull)
            root = git_skill.repo_root(path)
            if not git_skill.rev_parse(root, head_sha):
                raise Refused("could not fetch the head commit — check it again")
            listed, head_sha = head_sha, _keep_lessons(session, path, pull, base_sha, head_sha)
            span = f"{base_sha}...{head_sha}"
            files, added, removed = [], 0, 0
            for line in git_skill._git(
                    ["-c", "core.quotepath=false", "diff", "--numstat", "--no-renames", span],
                    cwd=root).splitlines():
                plus, minus, name = line.split("\t", 2)
                files.append(name)
                added += int(plus) if plus.isdigit() else 0
                removed += int(minus) if minus.isdigit() else 0
            diff = git_skill._git(["-c", "core.quotepath=false", "diff", "--no-ext-diff",
                                   "--no-textconv", span], cwd=root)
            issues, criteria, judged = _linked(session, pull)
            report = Report(
                number=int(number), title=_clean(pull.get("title")),
                author=_clean(_login(pull.get("user"))), url=_clean(pull.get("html_url")),
                head_sha=head_sha, base_sha=base_sha, default_branch=default,
                files=files, added=added, removed=removed, issues=issues,
                judged_against=judged,
                limit_usd=float(getattr(cfg, "pr_check_budget_usd", DEFAULT_LIMIT_USD)),
                cannot_merge=_own_reason(session, path,
                                         {**pull, "head": {**pull["head"], "sha": head_sha}},
                                         base_sha),
                kept_lessons=head_sha != listed,
            )
            report.tests, report.tests_detail, report.tests_output = _run_gate(
                path, int(number), default, base_sha, head_sha, files, cfg)
            # Code that cannot be merged is not worth a paid call.
            if "conflicts with" in report.tests_detail:
                report.reasons = "the review did not run because of the conflict"
            else:
                _review(report, pull, criteria, diff, cfg)
        tracker.add_pr_check(
            project_key=tracker.project_path_key(path), host=session.repo.host,
            repo=session.repo.name, number=int(number), checked_by=who,
            report=asdict(report), cost_usd=report.cost_usd,
        )
    return report


# ── The merge ────────────────────────────────────────────────────────────────

def _optional(session: Any, path: str) -> Any:
    """A branch rule that this repository's plan may not have."""
    try:
        return session.api(path)
    except github_sync.GitHubError as exc:
        if exc.status == 404 or (exc.status == 403 and "upgrade to" in str(exc).lower()):
            return None
        raise Refused(f"could not read which GitHub checks are required: {exc}") from None


def _required_checks(session: Any, default: str) -> list[str]:
    names: set[str] = set()
    repo = session.repo.name
    branch = _optional(session, f"repos/{repo}/branches/{default}") or {}
    classic = (branch.get("protection") or {}).get("required_status_checks") or {}
    if classic.get("enforcement_level") != "off":
        names.update(classic.get("contexts") or [])
        names.update(c.get("context") for c in classic.get("checks") or [])
    for rule in _optional(session, f"repos/{repo}/rules/branches/{default}") or []:
        if rule.get("type") == "required_status_checks":
            names.update(c.get("context") for c in
                         (rule.get("parameters") or {}).get("required_status_checks") or [])
    return sorted(str(n) for n in names if n)


def _check_runs(session: Any, sha: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for page in range(1, 11):
        data = session.api(f"repos/{session.repo.name}/commits/{sha}/check-runs"
                           f"?per_page=100&page={page}")
        rows = data.get("check_runs") or []
        found += rows
        if len(rows) < 100:
            break
    return found


def _refuse_red_checks(session: Any, default: str, sha: str) -> None:
    required = _required_checks(session, default)
    if not required:
        return
    runs = _check_runs(session, sha)
    combined = session.api(f"repos/{session.repo.name}/commits/{sha}/status?per_page=100")
    statuses = combined.get("statuses") or []
    for name in required:
        states = []
        for run in runs:
            if run.get("name") == name:
                done = run.get("status") == "completed"
                states.append(("passed" if run.get("conclusion") in _GREEN else "failed")
                              if done else "is pending")
        states += [{"success": "passed", "pending": "is pending"}.get(s.get("state"), "failed")
                   for s in statuses if s.get("context") == name]
        if not states:
            raise Refused(f"the required GitHub check {name} did not report yet")
        wrong = next((s for s in states if s != "passed"), "")
        if wrong:
            raise Refused(f"the required GitHub check {name} {wrong}")


def _merge_method(session: Any) -> str:
    repo = session.api(f"repos/{session.repo.name}") or {}
    if repo.get("allow_merge_commit", True):
        return "merge"
    return "squash" if repo.get("allow_squash_merge", True) else "rebase"


def _run_lines(path: str, pull: dict[str, Any], base_sha: str, head_sha: str) -> list[str]:
    """The run lines a squash merge has to keep for the merged-work check."""
    text = git_skill._git(["log", "--format=%B", f"{base_sha}..{head_sha}"], cwd=Path(path))
    text += "\n" + str(pull.get("body") or "").replace("\r\n", "\n")
    return list(dict.fromkeys(
        line for line in pull_requests._RUN_LINE.findall(text) if "[eng-crew:" in line))


def _close_issues(session: Any, numbers: list[int], result: Merged) -> None:
    for number in numbers:
        try:
            issue = session.issue(number)
            if issue and issue.get("state") != "closed":
                session.send("PATCH", f"repos/{session.repo.name}/issues/{int(number)}",
                             {"state": "closed", "state_reason": "completed"})
            result.issues_closed.append(number)
        except github_sync.GitHubError as exc:
            log.warning("could not close issue #%s: %s", number, exc)
            result.issues_open.append(number)


def _after_failed_merge(session: Any, number: int, approval: Any,
                        exc: github_sync.GitHubError) -> dict[str, Any]:
    """The merge if GitHub made it although the call failed (a lost reply).

    Otherwise takes the approval back, so that the pull request waits for the
    person again, and raises :class:`Refused`.
    """
    why = ("the pull request changed after the check — check it again"
           if exc.status == 409 else f"GitHub did not merge it: {exc}")
    route = f"repos/{session.repo.name}/pulls/{number}"
    try:
        pull = session.api(route) or {}
    except github_sync.GitHubError:
        raise Refused(f"{why}. Look at the pull request on GitHub: eng-crew could not "
                      f"read whether it was merged, and your approval stays") from None
    if pull.get("merged"):
        return {"sha": pull.get("merge_commit_sha")}
    try:
        session.send("PUT", f"{route}/reviews/{int((approval or {})['id'])}/dismissals",
                     {"event": "DISMISS", "message": "eng-crew could not merge it."})
    except (github_sync.GitHubError, KeyError, TypeError, ValueError) as error:
        log.warning("could not take back the approval of #%s: %s", number, error)
        raise Refused(f"{why}. Your approval stays on GitHub: dismiss it there") from None
    raise Refused(f"{why}. eng-crew took your approval back")


def merge(project_path: str, number: int, actor: str, *, override: str = "") -> Merged:
    """Approve a checked pull request and merge it. Raises :class:`Refused`.

    ``override`` is the person's reason to merge although the reviewer asked
    for changes or gave no verdict; no other refusal can be overridden.
    """
    who = _person(actor, "merge a pull request")
    path = _project(project_path)
    reason = github_sync.redact((override or "").strip())
    with _lease(path, number):
        with _reported():
            session = github_sync._Session(path)
        with _reported(session.secrets):
            last = tracker.latest_pr_check(tracker.project_path_key(path), session.repo.host,
                                           session.repo.name, int(number))
            if not last:
                raise Refused(f"check it first: `eng-crew pr-check <path> {number}`")
            report = Report(**last["report"])
            pull = _pull(session, number)
            default, base_sha = _newest_default(path)
            if pull.get("draft"):
                raise Refused("it is a draft")
            ineligible = _ineligible(session, pull, default)
            if ineligible:
                raise Refused(f"eng-crew does not merge it: {ineligible}")
            if _head(pull) != report.head_sha:
                raise Refused("the pull request changed after the check — check it again")
            own = _own_reason(session, path, pull, base_sha)
            if own:
                raise Refused(f"a different person must merge it: {own}")
            if base_sha != report.base_sha:
                raise Refused(f"{default} changed after the check — check it again")
            if report.tests != PASSED:
                state = "failed" if report.tests == FAILED else "did not run"
                raise Refused(f"the tests {state}: {report.tests_detail}")
            approved = report.verdict == review.APPROVE
            if not approved and not reason:
                said = ("the reviewer asked for changes"
                        if report.verdict == review.CHANGES_REQUESTED
                        else "the reviewer gave no verdict")
                raise Refused(f"{said} — to merge anyway, give your reason "
                              f"(`--override \"reason\"`)")
            _refuse_red_checks(session, default, report.head_sha)
            method = _merge_method(session)
            payload = {"sha": report.head_sha, "merge_method": method}
            if method == "squash":
                payload["commit_message"] = "\n\n".join(
                    _run_lines(path, pull, base_sha, report.head_sha))

            # The last look at the default branch, right before the merge.
            tip = session.api(f"repos/{session.repo.name}/git/ref/heads/{default}")
            if ((tip or {}).get("object") or {}).get("sha") != report.base_sha:
                raise Refused(f"{default} changed after the check — check it again")

            body = f"Approved through eng-crew after a check of {report.head_sha[:12]}."
            if not approved:
                body += f"\n\nMerged although the review did not approve it: {reason}"
            approval = session.send(
                "POST", f"repos/{session.repo.name}/pulls/{int(number)}/reviews",
                {"event": "APPROVE", "commit_id": report.head_sha, "body": body})
            try:
                done = session.send(
                    "PUT", f"repos/{session.repo.name}/pulls/{int(number)}/merge", payload)
            except github_sync.GitHubError as exc:
                done = _after_failed_merge(session, int(number), approval, exc)
            result = Merged(int(number), report.url, str((done or {}).get("sha") or ""),
                            override_reason="" if approved else reason)
            tracker.set_pr_check_action(last["id"], "merged", who, result.override_reason)
            _close_issues(session, report.issues, result)
        # The merged-work check reads origin; the person's branches stay.
        github_sync.fetch(path)
        result.shipped = [s["ticket_id"] for s in shipping.sweep(path, force=True)]
    return result


def request_changes(project_path: str, number: int, reasons: str, actor: str) -> str:
    """Post the person's reasons as a review that asks for changes.

    Returns the review's address."""
    who = _person(actor, "ask for changes")
    path = _project(project_path)
    text = github_sync.redact((reasons or "").strip())
    if not text:
        raise Refused("give a reason: say what has to change")
    with _lease(path, number):
        with _reported():
            session = github_sync._Session(path)
        with _reported(session.secrets):
            pull = _pull(session, number)
            if _same(_login(pull.get("user")), session.login):
                raise Refused("GitHub does not let you ask for changes on your own "
                              "pull request")
            posted = session.send(
                "POST", f"repos/{session.repo.name}/pulls/{int(number)}/reviews",
                {"event": "REQUEST_CHANGES", "commit_id": _head(pull), "body": text})
        last = tracker.latest_pr_check(tracker.project_path_key(path), session.repo.host,
                                       session.repo.name, int(number))
        if last and last["action"] != "merged":
            tracker.set_pr_check_action(last["id"], "changes_requested", who)
    return _clean((posted or {}).get("html_url") or pull.get("html_url"))


# ── Plain words ──────────────────────────────────────────────────────────────

_VERDICT_WORDS = {review.APPROVE: "approved",
                  review.CHANGES_REQUESTED: "asked for changes",
                  NO_VERDICT: "no verdict"}
_TEST_WORDS = {PASSED: "passed", FAILED: "failed", DID_NOT_RUN: "did not run"}
_SHOWN_FILES = 20


def _tests_line(report: Report) -> str:
    words = _TEST_WORDS[report.tests]
    return f"{words} — {report.tests_detail}" if report.tests_detail else words


def _listed(names: list[str]) -> str:
    shown = ", ".join(_clean(n) for n in names[:_SHOWN_FILES])
    more = len(names) - _SHOWN_FILES
    return f"{shown} and {more} more" if more > 0 else shown


def waiting_text(rows: list[Waiting]) -> str:
    if not rows:
        return "No open pull request waits for your review."
    lines = [f"{len(rows)} pull request(s) wait for your review:"]
    for row in rows:
        lines.append(f"  #{row.number}  {row.title} — by {row.author}"
                     + (" (your review is requested)" if row.requested else ""))
        lines.append(f"       {row.url}")
        if row.blocked:
            lines.append(f"       Not checked on this computer: {row.blocked}.")
    return "\n".join(lines)


def report_text(report: Report) -> str:
    count = len(report.files)
    lines = [
        f"Pull request #{report.number}: {report.title}",
        f"By {report.author} — {report.url}",
        "",
        f"What changed: {report.changed or report.title}",
        f"  {count} file{'' if count == 1 else 's'}, +{report.added} -{report.removed}: "
        f"{_listed(report.files)}",
        "",
        f"Tests (the pull request combined with {report.default_branch} at "
        f"{report.base_sha[:8]}): {_tests_line(report)}",
    ]
    if report.tests_output:
        lines += [f"  | {line}" for line in report.tests_output.splitlines()[-30:]]
    lines += ["", f"Review: {_VERDICT_WORDS[report.verdict]}"]
    lines += [f"  {line}" for line in report.reasons.splitlines() if line.strip()]
    lines.append(f"  Judged against: {report.judged_against}.")
    lines += ["", "Files the reviewer did not see: "
              + (_listed(report.unseen) if report.unseen else "none")]
    if report.kept_lessons:
        lines.append(f"eng-crew merged {report.default_branch} into the branch and pushed "
                     f"it, to keep the lessons of both.")
    if report.generated:
        lines.append(f"Generated files left out of the review: {_listed(report.generated)}")
    lines.append(f"Cost of this check: ${report.cost_usd:.2f} "
                 f"(limit ${report.limit_usd:.2f})")
    if report.issues:
        lines.append("A merge closes: " + ", ".join(f"#{n}" for n in report.issues))
    lines.append("")
    if report.cannot_merge:
        lines.append(f"You cannot merge this pull request: {report.cannot_merge}.")
    else:
        lines.append("Next: approve and merge it (pr-merge), or ask for changes "
                     "with your reasons (pr-changes).")
    return "\n".join(lines)


def merged_text(result: Merged) -> str:
    lines = [f"Merged pull request #{result.number} — {result.url}"]
    if result.override_reason:
        lines.append(f"Recorded override reason: {result.override_reason}")
    if result.issues_closed:
        lines.append("Closed issue " + ", ".join(f"#{n}" for n in result.issues_closed))
    if result.issues_open:
        lines.append("Close these issues on GitHub, eng-crew could not: "
                     + ", ".join(f"#{n}" for n in result.issues_open))
    if result.shipped:
        lines.append("Shipped ticket " + ", ".join(f"#{n}" for n in result.shipped))
    lines.append("Your local branches did not change.")
    return "\n".join(lines)
