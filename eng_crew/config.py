from __future__ import annotations
import os
from pathlib import Path
from typing import Literal, Optional, Dict

from pydantic import Field, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from . import models


def _entropy_engine_available() -> bool:
    try:
        import entropy_engine  # noqa: F401
        return True
    except ImportError:
        return False


_PKG_DIR = Path(__file__).resolve().parent              # .../eng_crew
_ENG_CREW_ROOT = _PKG_DIR.parent                        # a checkout root, or site-packages


def is_source_checkout(root: Path = _ENG_CREW_ROOT) -> bool:
    """True when eng_crew is being run out of its own repository.

    Installed from PyPI, ``root`` is ``site-packages``: no place for a database
    (pip deletes it on upgrade) and a worse place for an API key. A checkout has
    the project files next to the package, and whatever ``.env`` and
    ``.eng-crew/`` the developer has already been using — those keep working
    exactly as they did.
    """
    if not (root / "eng_crew").is_dir():
        return False
    return (root / "pyproject.toml").exists() or (root / ".git").exists()


def user_dir() -> Path:
    """Where an installed eng-crew keeps its config and data: ``~/.eng-crew``."""
    override = os.environ.get("ENG_CREW_HOME")
    return Path(override).expanduser() if override else Path.home() / ".eng-crew"


def env_files(root: Path = _ENG_CREW_ROOT, cwd: Path | None = None) -> list[Path]:
    """The .env files to read, lowest precedence first.

    A checkout reads its own, and only its own — the MCP server is launched by
    an editor from whatever project is open, so resolving against the process
    cwd there silently pointed it at a stale tracking.db. An installed eng-crew
    has no "own" directory, so it reads ``~/.eng-crew/.env`` and lets a ``.env``
    in the directory you are working in override it.
    """
    if is_source_checkout(root):
        return [root / ".env"]
    return [user_dir() / ".env", (cwd or Path.cwd()) / ".env"]


def default_data_dir(root: Path = _ENG_CREW_ROOT) -> Path:
    """Where runs, logs and tracking.db live when ENG_CREW_DATA_DIR says nothing."""
    if is_source_checkout(root):
        return root / ".eng-crew"
    return user_dir()


#: The key each API provider needs. A CLI session or a local model needs none.
API_KEY_VARS = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="ENG_CREW_",
        env_file=[str(p) for p in env_files()],
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # --- Stack selection ---
    stack: str = "quality"

    # --- Global Defaults (used if agent-specific ones are missing) ---
    provider: Optional[str] = Field(default=None, alias="ENG_CREW_PROVIDER")
    default_provider: str = "anthropic"
    default_model: str = models.SONNET

    # --- API keys ---
    anthropic_api_key: str = Field(default="", alias="ANTHROPIC_API_KEY")
    openrouter_api_key: str = Field(default="", alias="OPENROUTER_API_KEY")
    gemini_api_key: str = Field(default="", alias="GEMINI_API_KEY")
    deepseek_api_key: str = Field(default="", alias="DEEPSEEK_API_KEY")

    # --- Orchestrator ---
    orchestrator_provider: Optional[str] = None
    orchestrator_model: Optional[str] = None

    # --- Architect ---
    architect_provider: Optional[str] = None
    architect_model: Optional[str] = None

    # --- Coder ---
    coder_provider: Optional[str] = None
    coder_model: Optional[str] = None

    # --- Reviewer ---
    reviewer_provider: Optional[str] = None
    reviewer_model: Optional[str] = None

    # --- Ticket reviewer ---
    # The independent review of a landed run against its ticket's acceptance
    # criteria (eng_crew/review.py): one cheap call, and never a CLI provider —
    # a reviewer that can edit the code it is judging is not a reviewer.
    ticket_reviewer_provider: Optional[str] = None
    ticket_reviewer_model: Optional[str] = None
    ticket_review_enabled: bool = True
    # How much of a run's diff the reviewer is shown before it is truncated. An
    # approval that did not see every changed file keeps the ticket in review.
    ticket_review_max_diff_chars: int = 120000

    # --- Failure triage (on by default) ---
    # When a ticket's run fails, its review asks for changes or cannot run, its
    # budget stops it, or a build is refused for a prerequisite conflict, a
    # cheap local model reads the evidence already recorded and writes one
    # advisory diagnosis into the ticket's history (eng_crew/triage.py): a
    # failure category, a plain summary, a suggested next step. It never moves,
    # retries or rebuilds anything, and a model that cannot be reached records
    # nothing. ENG_CREW_TRIAGE_ENABLED=false turns it off: then nothing is
    # called and nothing is recorded. `eng-crew triage <id>` works either way —
    # that is a person asking. Defaults to Ollama, so triage costs nothing and
    # works offline; unlike other roles it does not inherit the active stack's
    # model.
    triage_enabled: bool = True
    triage_provider: str | None = "ollama"
    triage_model: str | None = "llama3.2"
    # How much of a run's log the model is shown, counted from the end.
    triage_max_log_chars: int = 8000
    # How long the one call may take. A transition waits on it, so it is bounded.
    triage_timeout_seconds: float = 60.0

    # --- Executor ---
    executor_provider: Optional[str] = None
    executor_model: Optional[str] = None

    # --- Simple Executor (short-circuit path for simple tasks) ---
    simple_executor_provider: Optional[str] = None
    simple_executor_model: Optional[str] = None

    # --- Single Agent (middle tier for medium tasks: one capable call) ---
    single_agent_provider: Optional[str] = None
    single_agent_model: Optional[str] = None

    # --- Worktree isolation ---
    # Each run gets its own git worktree and branch, so it never stashes the
    # developer's changes or moves the branch they are working on.
    worktree_isolation: bool = True
    worktree_dir: str = ""                       # default: sibling of the repo
    worktree_link_dirs: str = ".venv,venv,node_modules"
    # Old worktrees are pruned at the start of a run. Only ones that are clean
    # and fully merged are ever removed — an uncommitted worktree is a run's
    # output, so it is kept until you deal with it.
    # A paused run holds its thread and worktree, so it is abandoned after
    # this long rather than waiting forever. 0 disables the limit.
    pause_timeout_seconds: float = 3600.0
    pause_poll_seconds: float = 1.0

    # Commit whatever a run produced, in the worktree, after verification.
    # Without this the single-agent tier's output is only uncommitted changes.
    commit_run_output: bool = True
    worktree_auto_prune: bool = True
    worktree_keep_last: int = 5
    worktree_retention_days: float = 7.0
    # The dashboard removes spent build worktrees once in this many hours, across
    # all registered projects (eng_crew/worktree_cleanup.py). 0 is off.
    worktree_cleanup_interval_hours: float = 24.0
    # Also sweep clean, merged worktrees whenever a run finishes, whatever their
    # age. Off: the daily job does this work.
    worktree_prune_on_finish: bool = False

    # --- Builder turn budget ---
    # How many agent turns the single-agent builder gets before it is cut off.
    # Hitting the cap truncates the work mid-change and hands it to a repair
    # pass. Test-first work spends turns writing and running failing tests before
    # any implementation starts, so it gets more room.
    builder_max_turns: int = 60
    builder_test_first_max_turns: int = 100

    # --- MCP servers given to agents ---
    # Every agent CLI call runs with an explicit MCP configuration and ignores
    # the user's global and project servers, so an agent reaches only what is
    # named here: inline JSON ({"mcpServers": {...}}) or a path to such a file.
    # Empty by default, and eng-crew's own server is always excluded — a run may
    # not dispatch, plan or build other eng-crew work (eng_crew/mcp_policy.py).
    agent_mcp_servers: str = ""

    # --- Console (off by default) ---
    # A live Claude Code session driven from the dashboard's Console page
    # (eng_crew/console.py). It asks in the chat before every tool its
    # permission rules do not allow; an unanswered request is denied after the
    # timeout. Each session may spend up to the cap (0 = no cap); a session at
    # it starts no new turn.
    console_enabled: bool = False
    console_permission_timeout_seconds: float = 300.0
    console_session_cap_usd: float = 5.0
    console_model: str = models.SONNET
    console_effort: str = models.DEFAULT_EFFORT
    console_max_turns: int = 50
    # Variables a Console session may see although they are credential-named or
    # defined in eng-crew's .env. Comma-separated; empty by default.
    console_env_allowlist: str = ""
    # Give the Console — and only the Console — eng-crew's own MCP server, so
    # the chat can file and build tickets and manage services. Every call that
    # starts, stops or spends asks each time; builds stay ordinary tickets.
    console_eng_crew_mcp: bool = False

    # --- Verification gate ---
    # Runs the project's own tests/build after the agent tiers and decides the
    # run's final status. Disable only for a project with no runnable checks.
    verification_enabled: bool = True
    verification_max_fix_attempts: int = 1
    verification_timeout: int = 300
    # How many pytest processes the gate runs for a project that opted in to
    # parallel tests (eng_crew.verify.parallel_opt_in); 0 or 1 is one at a time.
    # A fixed number on purpose: see eng_crew.verify.DEFAULT_TEST_WORKERS.
    verification_test_workers: int = Field(default=2, ge=0)
    # Repair passes may not quietly rewrite a test to make the gate go green.
    # Test files named in the failure output stay editable — fixing a broken
    # new test is legitimate. "strict" fails the run, "warn" only reports it.
    verification_test_lock: str = "strict"  # strict | warn | off
    # Replay the run's new tests against pre-change code; they must fail there,
    # or they do not demonstrate the change works. Strict by default: the
    # builder is told to work test-first when a task carries acceptance
    # criteria, so "the new tests failed before the change" is a promise the
    # gate should hold it to, not a note in the log. A run that adds no tests
    # skips this rather than failing it. "warn" only reports, "off" disables.
    verification_red_phase: str = "strict"  # strict | warn | off
    # Run the linters and type checkers the project has configured (ruff, mypy,
    # eslint, tsc, clippy) alongside its tests, scoped to the files the run
    # changed. A project with none configured is unaffected either way.
    verification_lint: bool = True

    # --- Calibration ---
    # The golden set: shipped tickets that calibration rebuilds with a chosen
    # model and effort (eng_crew/calibrate.py), each named by its ticket id and
    # the commit its build started from. Inline ("100857@0c3561a,100865@0c3561a")
    # or a path to a YAML/JSON file holding a list of {ticket_id, base_commit}.
    # Empty: the set shipped with eng-crew (eng_crew/golden_tickets.yaml), which
    # names eng-crew's own tickets — point this at your own for your projects.
    calibration_golden_set: str = ""
    # How many repair passes a replay may take when its gate fails, each on the
    # replay's own model and effort. Unset: the same bound a real build gets
    # (verification_max_fix_attempts). 0: one shot, no repair pass.
    calibration_max_repair_passes: int | None = None
    # `eng-crew calibrate run` stops before the next replay that would take its
    # spend past this (overridable with --cap). It must be positive: a
    # calibration with no cap is not offered.
    calibration_spend_cap_usd: float = 25.0
    # What one replay is estimated to cost on Sonnet at medium effort — build
    # and review together. The estimate shown before approval scales this by
    # each candidate model's price and effort.
    calibration_replay_estimate_usd: float = 2.0

    # --- Ticket queue ---
    # There are no sprints: tickets form one continuous queue, and this is the
    # only thing bounding how much work is in flight at once. A ticket cannot
    # enter in_progress while this many are already in_progress/in_review/in_qa
    # for the project.
    wip_limit: int = 3
    # How often the periodic check imports assigned GitHub issues for the
    # projects that switched the import on (eng_crew/github_sync.py).
    github_sync_interval_seconds: float = 300.0
    # A ticket whose work somebody merged into the project's main branch is
    # shipped by eng-crew itself, so it stops holding a WIP slot for ever. The
    # check runs from the ticket listings, so it is held to one git check per
    # project per this many seconds: a dashboard poll must not run git.
    shipped_check_interval_seconds: float = 60.0

    # --- Autopilot (per project, off by default) ---
    # Whether a project's queue pulls its own next ready ticket is stored per
    # project (projects.autopilot_enabled) and set from the CLI or Discord;
    # these two bound it. The cap is what autopilot's own builds may cost one
    # project in a day — at it, autopilot switches that project off and posts
    # why. The poll interval is the periodic check that catches a lost signal.
    # Overridable per project (projects.autopilot_daily_cap_usd).
    autopilot_daily_cap_usd: float = 45.0
    autopilot_poll_seconds: float = 300.0
    # The user's IANA time zone (e.g. "America/Chicago"), for showing when a
    # Claude usage limit resets. Empty: the zone the limit message names,
    # else this machine's own.
    timezone: str = ""

    # --- Ticket spend authority ---
    # What a ticket is authorised to spend across all of its runs — builds,
    # repair passes, and reviews together. Work proceeds within it; reaching it
    # stops the next paid step and escalates to a person, rather than carrying
    # on spending. Overridable per ticket (backlog_items.budget_usd).
    ticket_budget_usd: float = 20.0

    # What one check of a shared pull request may spend on its reviewer call
    # (eng_crew/shared_review.py).
    pr_check_budget_usd: float = 1.0

    # --- General ---
    budget_usd: float = 5.0
    max_tokens: int = 8192
    data_dir: Path = Field(default_factory=default_data_dir)

    # --- Rust entropy engine (auto-on when entropy_engine is installed) ---
    entropy_engine_enabled: bool = Field(default_factory=lambda: _entropy_engine_available())

    # --- RAG (LSH file search per subtask) ---
    rag_enabled: bool = True
    rag_top_k: int = 6          # max extra files surfaced per subtask

    # --- Context token budget for entropy_select ---
    token_budget: int = 3000    # tokens; BPE-accurate when entropy_engine installed

    # --- Dashboard ---
    dashboard_port: int = 9000
    dashboard_host: str = "127.0.0.1"
    # Where the dashboard is reachable from outside this machine, for the links
    # in notifications. Left empty it is worked out from the host and port.
    dashboard_url: str = ""

    # --- Discord notifications (optional) ---
    # A channel webhook URL eng-crew posts to when a ticket needs a person: it
    # is done, the reviewer asked for changes or could not be reached, its run
    # failed, it was rejected, or its budget stopped it. Independent of the
    # Discord bot — the bot does not need to be running. Empty: nothing is
    # posted. The URL is a bearer credential and is never logged or stored
    # (eng_crew/notify.py).
    discord_webhook_url: str = ""
    # Your Discord user id. Set it and the notification @mentions you, so the
    # push reaches your phone; it is the only mention the message allows.
    discord_notify_user_id: str = ""

    # --- Pipeline ---
    branch_prefix: str = "ai-team"
    require_approval: bool = True

    # Full multi-agent decomposition (architect -> critic -> HITL -> specialist
    # coders -> reviewer -> executor) is an explicit opt-in escape hatch. By
    # default every task runs on the single-agent tier: one capable agentic CLI
    # call that plans, codes, and tests in a single context. Multi-agent
    # orchestration adds token cost, latency, and lossy handoffs between agents;
    # it rarely beats a single strong agent on real coding tasks. Set this to
    # true (ENG_CREW_ENABLE_MULTI_AGENT=true) only when you specifically want the
    # decomposition graph for large, parallelizable work.
    enable_multi_agent: bool = False

    @field_validator("data_dir", mode="before")
    @classmethod
    def resolve_data_dir(cls, v: object) -> Path:
        p = Path(str(v)).expanduser()
        if not p.is_absolute():
            # A checkout anchors a relative data_dir to the repo root, as it
            # always has. An installed package must not: that would put the
            # database inside site-packages.
            base = _ENG_CREW_ROOT if is_source_checkout() else Path.cwd()
            p = base / p
        return p.resolve()

    _CLI_ONLY_ROLES: frozenset = frozenset({"executor", "simple_executor", "single_agent"})
    _CLI_PROVIDERS: frozenset = frozenset({"claude_cli", "gemini_cli"})
    _CLI_FALLBACK_PROVIDER: str = "claude_cli"
    _CLI_FALLBACK_MODEL: str = models.SONNET

    def get_agent_config(self, role: str) -> Dict[str, str]:
        """Return {provider, model} for a given agent role."""
        # 1. Check agent-specific settings in env/config
        p = getattr(self, f"{role}_provider", None)
        m = getattr(self, f"{role}_model", None)

        if p and m:
            cfg = {"provider": p, "model": m}
        else:
            # 2. Check active stack
            from .stacks import get_stack_config
            stack_cfg = get_stack_config(self.stack)
            if role in stack_cfg:
                cfg = {
                    "provider": p or stack_cfg[role]["provider"],
                    "model":    m or stack_cfg[role]["model"],
                }
            else:
                # 3. Use global provider override (ENG_CREW_PROVIDER) if set, else default_provider
                effective_provider = self.provider or self.default_provider
                cfg = {
                    "provider": p or effective_provider,
                    "model":    m or self.default_model,
                }

        # Executor roles must use a CLI provider — they drive agentic file edits.
        if role in self._CLI_ONLY_ROLES and cfg["provider"] not in self._CLI_PROVIDERS:
            import logging
            logging.getLogger(__name__).warning(
                "Role %r configured with non-CLI provider %r — overriding to %r/%r",
                role, cfg["provider"], self._CLI_FALLBACK_PROVIDER, self._CLI_FALLBACK_MODEL,
            )
            cfg = {"provider": self._CLI_FALLBACK_PROVIDER, "model": self._CLI_FALLBACK_MODEL}

        return cfg

    def ensure_data_dir(self) -> Path:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        return self.data_dir


class InvalidSettings(ValueError):
    """A setting that cannot be used. The message names it and the correction,
    and never holds its value, which can be a secret in the wrong place."""


def _setting_source(name: str, files: list[Path]) -> str:
    """Where the value of ``name`` comes from: the environment wins over a file."""
    if any(key.upper() == name for key in os.environ):
        return "the environment"
    for path in reversed(files):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        keys = (ln.partition("=")[0].strip().removeprefix("export ").strip() for ln in lines)
        if any(key.upper() == name for key in keys):
            return str(path)
    return "your settings"


def _invalid_settings(exc: ValidationError, files: list[Path]) -> InvalidSettings:
    problems = []
    for error in exc.errors(include_url=False, include_input=False):
        field = str(error["loc"][0]) if error["loc"] else ""
        name = (f"ENG_CREW_{field}" if field in Settings.model_fields else field).upper()
        # A validator of our own can quote the value; pydantic's messages do not.
        reason = ("the value is not valid" if error["type"] in ("value_error", "assertion_error")
                  else error["msg"])
        problems.append(f"{name} in {_setting_source(name, files)}: {reason}. "
                        "Fix: correct the value or remove the setting")
    return InvalidSettings("\n".join(problems))


def load_settings(env_file: str | Path | None = None) -> Settings:
    files = [Path(env_file)] if env_file is not None else env_files()
    try:
        return Settings(_env_file=[str(p) for p in files])
    except ValidationError as exc:
        raise _invalid_settings(exc, files) from None
    except UnicodeDecodeError:
        # PowerShell's `>` writes UTF-16.
        names = " or ".join(str(p) for p in files if p.is_file())
        raise InvalidSettings(f"{names} is not a UTF-8 text file. "
                              "Fix: save it again with the encoding UTF-8") from None


def load_env_into_environ(env_file: str | Path | None = None) -> None:
    """Put the configured .env files into os.environ without overriding it.

    Surfaces that read ``os.environ`` directly — the providers, the dashboard's
    intake chat, every subprocess a run spawns — need the keys from .env there,
    and they must find them wherever this install keeps its .env.
    """
    paths = [Path(env_file)] if env_file is not None else env_files()
    # env_files() is lowest precedence first; setdefault means first-wins.
    for path in reversed(paths):
        if not path.exists():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip())


settings: Settings = load_settings()

# Module-level constants the tracker and dashboard routers import directly.
DATA_DIR = settings.data_dir
DB_PATH = settings.data_dir / "tracking.db"
CLAUDE_WEEKLY_BUDGET: float = float(os.environ.get("ENG_CREW_WEEKLY_BUDGET", 0.0))
