"""``eng-crew doctor``: a read-only check of a person's setup.

The outside world — which programs exist, what ``claude``, ``gemini`` and ``gh``
answer — is faked at the module's seams. git and the files are real, so "it
changed nothing" is checked and not assumed.
"""
from __future__ import annotations

import io
import json
import os
import re
import socket
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from eng_crew import config, doctor, skill_install, tracker
from eng_crew.cli import app as cli_app

SECRET = "sk-ant-api03-DoNotPrintThisValue0123456789"
TOKEN = "gho_DoNotPrintThisToken0123456789abcdef"
ROOT = Path(__file__).resolve().parents[1]


def _done(cmd: list[str], code: int = 0, out: str = "", err: str = "") -> Any:
    return subprocess.CompletedProcess(cmd, code, out, err)


def _git(*args: str, cwd: Path) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    assert done.returncode == 0, f"git {args}: {done.stderr}"
    return done.stdout.strip()


class World:
    """What this computer has installed and signed in."""

    def __init__(self) -> None:
        self.programs = {"claude": "/bin/claude", "claude.exe": "/bin/claude",
                         "gemini": "/bin/gemini", "gh": "/bin/gh", "git": "/bin/git"}
        self.claude_signed_in = True
        self.claude_has_auth_command = True
        self.gh_login = "ana"
        self.gh_accounts: dict[str, str] = {"ana": TOKEN}
        self.repo_status = 200
        self.can_push = True
        self.remote_ok = True
        self.packages = {"mcp"}
        self.identity = {"user.name": "Ana", "user.email": "ana@example.com"}
        self.python = (3, 12, 1)
        self.git_can_guess = False      # an identity from the system account
        self.calls: list[list[str]] = []

    def which(self, name: str) -> str | None:
        return self.programs.get(name)

    def run(self, cmd: list[str], **kwargs: Any) -> Any:
        self.calls.append(list(cmd))
        name = Path(cmd[0]).stem.lower()
        rest = cmd[1:]
        if name == "claude":
            if rest[:3] == ["auth", "status", "--help"]:
                text = ("Usage: claude auth status [options]" if self.claude_has_auth_command
                        else "Usage: claude [options] [prompt]")
                return _done(cmd, 0, text)
            assert rest == ["auth", "status"], f"a call that could cost money: {cmd}"
            body = json.dumps({"loggedIn": self.claude_signed_in,
                               "email": "ana@example.com"})
            return _done(cmd, 0 if self.claude_signed_in else 1, body)
        if name == "git":
            if "ls-remote" in rest:
                if not self.remote_ok:
                    return _done(cmd, 128, "", "fatal: Authentication failed for "
                                               f"'https://{TOKEN}@github.com/acme/widgets'")
                return _done(cmd, 0, "ref: refs/heads/main\tHEAD\nabc123\tHEAD\n")
            if rest[:1] == ["var"]:
                known = self.git_can_guess or len(self.identity) == 2
                return _done(cmd, 0 if known else 128, "A <a@b> 1 +0000" if known else "")
            if "--get" in rest:
                value = self.identity.get(rest[-1])
                return _done(cmd, 0 if value else 1, (value or "") + "\n")
            if "--version" in rest:
                return _done(cmd, 0, "git version 2.45.0\n")
            return subprocess.run(["git", *rest], capture_output=True, text=True)
        raise AssertionError(f"unexpected command: {cmd}")

    def gh(self, args: list[str], env: dict[str, str]) -> Any:
        self.calls.append(["gh", *args])
        if args[:2] == ["auth", "token"]:
            token = self.gh_accounts.get(args[args.index("--user") + 1])
            return _done(args, 0 if token else 1, token or "", "" if token else "no token")
        assert args[0] == "api" and "--method" not in args, f"gh wrote something: {args}"
        if not self.gh_login:
            return _done(args, 4, "", "To get started, run: gh auth login")
        if args[-1] == "user":
            return _done(args, 0, json.dumps({"login": self.gh_login}))
        assert args[-1] == "repos/acme/widgets"
        if self.repo_status != 200:
            return _done(args, 1, "", f"gh: Not Found (HTTP {self.repo_status})")
        return _done(args, 0, json.dumps({"default_branch": "main",
                                          "permissions": {"push": self.can_push}}))


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[World]:
    """A computer on which every check passes, until a test breaks one part."""
    fake = World()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setenv("GEMINI_CLI_HOME", str(home))
    for name in ("ENG_CREW_PROVIDER", "ENG_CREW_STACK", "ENG_CREW_DASHBOARD_PORT",
                 "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
                 "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_USE_GCA",
                 "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)

    env_file = tmp_path / "eng-crew.env"
    env_file.write_text("ENG_CREW_PROVIDER=claude_cli\n", encoding="utf-8")
    monkeypatch.setattr(config, "env_files", lambda *a, **k: [env_file])
    monkeypatch.setattr(config, "load_settings", lambda *a, **k: _settings(tmp_path))
    monkeypatch.setattr("eng_crew.cli.load_settings", lambda *a, **k: _settings(tmp_path))

    data = tmp_path / "data"
    monkeypatch.setattr(config, "DATA_DIR", data)
    monkeypatch.setattr(config, "DB_PATH", data / "tracking.db")
    monkeypatch.setattr(tracker, "DB_PATH", data / "tracking.db")

    monkeypatch.setattr(doctor, "_which", fake.which)
    monkeypatch.setattr(doctor, "_run", fake.run)
    monkeypatch.setattr(doctor, "_gh", fake.gh)
    monkeypatch.setattr(doctor, "_has_package", lambda name: name in fake.packages)
    monkeypatch.setattr(doctor, "_python_version", lambda: fake.python)
    monkeypatch.setattr(doctor, "_port_state", lambda host, port: doctor.PORT_FREE)
    skill_install.install()
    yield fake
    tracker.close_connection()


def _settings(tmp_path: Path, **kwargs: Any) -> config.Settings:
    """The .env of this computer: a Claude login and nothing that costs money."""
    values: dict[str, Any] = {
        "_env_file": None,          # this computer's .env is not part of the test
        "data_dir": str(tmp_path / "data"),
        "architect_provider": "claude_cli",
        "ticket_reviewer_provider": "claude_cli",
        "anthropic_api_key": "",
        "stack": "quality",
    }
    values.update(kwargs)
    return config.Settings(**values)


def _doctor(*args: str) -> Any:
    result = CliRunner().invoke(cli_app, ["doctor", *args], env={"COLUMNS": "400"})
    assert result.exception is None or isinstance(result.exception, SystemExit), \
        repr(result.exception)
    return result


def _line(output: str, subject: str) -> str:
    """The one line of the check about ``subject``."""
    found = [ln for ln in output.splitlines()
             if re.match(rf"(PASS|WARN|FAIL)\s+{re.escape(subject)}:", ln)]
    assert len(found) == 1, f"expected one line for {subject!r} in:\n{output}"
    return found[0]


def _snapshot(root: Path) -> dict[str, bytes | None]:
    return {p.relative_to(root).as_posix(): p.read_bytes() if p.is_file() else None
            for p in root.rglob("*")}


def _project(tmp_path: Path, name: str = "widgets", *, shared: bool = False,
             sync: bool = False, account: str = "",
             origin: str = "https://github.com/acme/widgets.git") -> Path:
    """A git checkout registered in the tracker."""
    path = tmp_path / name
    path.mkdir()
    _git("init", "--quiet", "-b", "main", cwd=path)
    _git("remote", "add", "origin", origin, cwd=path)
    (tmp_path / "data").mkdir(exist_ok=True)
    tracker._init_db()
    tracker.ensure_project(str(path))
    row = tracker.get_project_by_path(tracker.normalize_project_path(str(path)))
    assert row
    tracker.update_project(int(row["id"]), shared=int(shared), github_sync=int(sync),
                           github_account=account)
    tracker.close_connection()
    return path


# --- criterion 1: a result and a correction for each failed check -----------------


def test_a_good_setup_passes_every_check(world: World) -> None:
    result = _doctor()
    assert result.exit_code == 0, result.output
    for subject in ("Python", "git", "git identity", "Claude Code CLI", "MCP extra",
                    "data directory", "dashboard port", ".env files"):
        assert _line(result.output, subject).startswith("PASS"), result.output
    assert "FAIL" not in result.output and "WARN" not in result.output, result.output


def test_each_failed_check_shows_its_correction(world: World, tmp_path: Path,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    world.python = (3, 10, 4)
    world.identity = {}
    world.claude_signed_in = False
    world.packages = set()
    (tmp_path / "data").write_text("a file where a folder must be", encoding="utf-8")
    monkeypatch.setattr(doctor, "_port_state", lambda host, port: doctor.PORT_TAKEN)

    out = _doctor().output
    for subject, fix in (
        ("Python", "3.11"),
        ("git identity", "git config --global user.name"),
        ("Claude Code CLI", "claude auth login"),
        ("MCP extra", "pip install -e"),
        ("data directory", "ENG_CREW_DATA_DIR"),
        ("dashboard port", "ENG_CREW_DASHBOARD_PORT"),
    ):
        line = _line(out, subject)
        assert not line.startswith("PASS") and "Fix:" in line and fix in line, line


def test_a_missing_program_names_how_to_install_it(world: World) -> None:
    world.programs = {}
    out = _doctor().output
    assert "Fix:" in _line(out, "git") and "git-scm.com" in _line(out, "git")
    assert "claude.ai/install" in _line(out, "Claude Code CLI")


def test_on_windows_a_claude_that_needs_a_shell_fails(world: World,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    # eng-crew starts `claude` with no shell, so an npm `claude.cmd` does not start.
    monkeypatch.setattr(doctor, "_is_windows", lambda: True)
    world.programs["claude"] = r"C:\npm\claude.CMD"
    del world.programs["claude.exe"]
    line = _line(_doctor().output, "Claude Code CLI")
    assert line.startswith("FAIL") and "install.ps1" in line, line


def test_an_api_role_with_no_key_is_named_with_its_fix(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, architect_provider=None, ticket_reviewer_provider=None)
    monkeypatch.setattr("eng_crew.cli.load_settings", lambda *a, **k: settings)
    out = _doctor().output
    review = _line(out, "ticket review")
    assert review.startswith("WARN") and "ANTHROPIC_API_KEY" in review
    assert "ENG_CREW_TICKET_REVIEWER_PROVIDER=claude_cli" in review
    assert "ENG_CREW_ARCHITECT_PROVIDER=claude_cli" in _line(out, "planning")


def test_the_gemini_stack_checks_the_gemini_sign_in(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, stack="fast", gemini_api_key="x")
    monkeypatch.setattr("eng_crew.cli.load_settings", lambda *a, **k: settings)
    line = _line(_doctor().output, "Gemini CLI")
    assert line.startswith("FAIL") and "Fix:" in line, line

    creds = tmp_path / "home" / ".gemini" / "oauth_creds.json"
    creds.parent.mkdir()
    creds.write_text("{}", encoding="utf-8")
    assert _line(_doctor().output, "Gemini CLI").startswith("PASS")


def test_the_env_files_in_use_are_named(world: World, tmp_path: Path,
                                        monkeypatch: pytest.MonkeyPatch) -> None:
    assert str(tmp_path / "eng-crew.env") in _line(_doctor().output, ".env files")
    monkeypatch.setattr(config, "env_files", lambda *a, **k: [tmp_path / "none" / ".env"])
    line = _line(_doctor().output, ".env files")
    assert line.startswith("WARN") and ".env.example" in line, line


def test_the_dashboard_port_tells_eng_crew_from_another_program(world: World) -> None:
    class Handler(BaseHTTPRequestHandler):
        title = "eng-crew Dashboard"

        def do_GET(self) -> None:
            body = json.dumps({"info": {"title": self.title}}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.server_address[1]
        try:
            assert doctor.probe_port("127.0.0.1", port) == doctor.PORT_OURS
            Handler.title = "Somebody else"
            assert doctor.probe_port("127.0.0.1", port) == doctor.PORT_TAKEN
        finally:
            server.shutdown()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        free = sock.getsockname()[1]
    assert doctor.probe_port("127.0.0.1", free) == doctor.PORT_FREE


# --- criterion 2: changes no file, no paid call, no secret ------------------------


def test_it_changes_no_file(world: World, tmp_path: Path) -> None:
    project = _project(tmp_path, shared=True, sync=True, account="ana")
    before = _snapshot(tmp_path)
    result = _doctor(str(project))
    assert result.exit_code == 0, result.output
    assert _snapshot(tmp_path) == before


def test_it_never_opens_the_tracker_which_would_migrate_it(world: World,
                                                         tmp_path: Path) -> None:
    _project(tmp_path, shared=True, sync=True)
    script = """
import subprocess, sys
from typer.testing import CliRunner
from eng_crew import config, doctor
from eng_crew.cli import app
config.DB_PATH = __import__("pathlib").Path(sys.argv[1])
doctor._run = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "")
doctor._gh = lambda args, env: subprocess.CompletedProcess(args, 1, "", "")
doctor._port_state = lambda host, port: doctor.PORT_FREE
result = CliRunner().invoke(app, ["doctor"], env={"COLUMNS": "400"})
assert "widgets" in result.output, result.output
print("eng_crew.tracker" in sys.modules)
"""
    done = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path / "data" / "tracking.db")],
        cwd=ROOT, capture_output=True, text=True,
        env={**os.environ, "ENG_CREW_DATA_DIR": str(tmp_path / "unused")},
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "False"
    assert not (tmp_path / "unused").exists()


def test_it_creates_no_data_directory(world: World, tmp_path: Path) -> None:
    assert _doctor().exit_code == 0
    assert not (tmp_path / "data").exists()


def test_it_makes_no_paid_model_call(world: World) -> None:
    # The fake refuses every `claude` command but the sign-in status, and
    # conftest refuses a provider call.
    assert _doctor().exit_code == 0
    assert [c[1:] for c in world.calls if "claude" in c[0]] == [
        ["auth", "status", "--help"], ["auth", "status"]]


def test_an_old_claude_is_not_handed_a_command_it_would_take_as_a_prompt(
    world: World,
) -> None:
    world.claude_has_auth_command = False
    line = _line(_doctor().output, "Claude Code CLI")
    assert line.startswith("WARN") and "claude update" in line, line
    assert ["/bin/claude", "auth", "status"] not in world.calls


def test_no_secret_value_is_shown(world: World, tmp_path: Path,
                                  monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / "eng-crew.env"
    env_file.write_text(f"ANTHROPIC_API_KEY={SECRET}\n"
                        "ENG_CREW_DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/9/abcdefgh\n",
                        encoding="utf-8")
    # A key pasted into the wrong setting must not come back out.
    settings = _settings(tmp_path, anthropic_api_key=SECRET, ENG_CREW_PROVIDER=SECRET)
    monkeypatch.setattr("eng_crew.cli.load_settings", lambda *a, **k: settings)
    project = _project(tmp_path, shared=True, sync=True, account="ana",
                       origin=f"https://{TOKEN}@github.com/acme/widgets.git")
    world.remote_ok = False
    out = _doctor(str(project)).output
    assert _line(out, "default branch: widgets").startswith("FAIL")
    for secret in (SECRET, TOKEN, "webhooks/9", "ana@example.com"):
        assert secret not in out


# --- output and settings that must not stop the command ----------------------------


@pytest.mark.parametrize("command", [["doctor"], ["shared", "on"], ["github-sync", "on"]])
def test_a_path_that_a_cp1252_pipe_cannot_show_still_prints(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    project = _project(tmp_path, "\u043f\u0440\u043e\u0435\u043a\u0442-\u65e5\u672c", shared=True)
    raw = io.BytesIO()
    pipe = io.TextIOWrapper(raw, encoding="cp1252")
    monkeypatch.setattr("sys.stdout", pipe)

    cli_app([command[0], str(project), *command[1:]], standalone_mode=False)

    pipe.flush()
    assert b"??????-??" in raw.getvalue()


def _real_doctor(*args: str, **env: str) -> Any:
    """The command in a process of its own: the settings are read at import."""
    return subprocess.run([sys.executable, "-m", "eng_crew", "doctor", *args], cwd=ROOT,
                          capture_output=True, text=True, encoding="utf-8",
                          env={**os.environ, "PYTHONIOENCODING": "utf-8", **env})


def test_a_wrong_value_that_stops_the_import_gives_a_fail_line() -> None:
    done = _real_doctor(ENG_CREW_DASHBOARD_PORT=SECRET, ENG_CREW_WIP_LIMIT="many")
    assert done.returncode == 1
    lines = done.stderr.strip().splitlines()
    assert len(lines) == 2 and all(ln.startswith("FAIL  settings: ") for ln in lines), lines
    for name in ("ENG_CREW_DASHBOARD_PORT", "ENG_CREW_WIP_LIMIT"):
        assert any(f"{name} in the environment" in ln and "Fix:" in ln for ln in lines), lines
    assert SECRET not in done.stdout + done.stderr


@pytest.mark.parametrize("encoding, expected", [
    ("utf-8", "ENG_CREW_DASHBOARD_PORT in {file}: "),
    ("utf-16", "{file} is not a UTF-8 text file"),
])
def test_a_wrong_env_file_gives_a_fail_line_with_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, encoding: str, expected: str
) -> None:
    monkeypatch.delenv("ENG_CREW_DASHBOARD_PORT", raising=False)
    env_file = tmp_path / "wrong.env"
    env_file.write_text("ENG_CREW_DASHBOARD_PORT=abc\n", encoding=encoding)
    result = CliRunner().invoke(cli_app, ["doctor", "--env", str(env_file)])
    assert result.exit_code != 0
    assert isinstance(result.exception, SystemExit)
    message = str(result.exception.code)
    assert message.startswith("FAIL  settings: " + expected.format(file=env_file)), message
    assert "Fix:" in message and "abc" not in message


# --- criterion 3: a necessary item that is missing fails the command --------------


@pytest.mark.parametrize("breakage", ["python", "git", "claude", "signin", "identity"])
def test_a_missing_necessary_item_gives_a_non_zero_exit(world: World, breakage: str) -> None:
    if breakage == "python":
        world.python = (3, 10, 0)
    elif breakage == "git":
        del world.programs["git"]
    elif breakage == "claude":
        del world.programs["claude"], world.programs["claude.exe"]
    elif breakage == "signin":
        world.claude_signed_in = False
    else:
        world.identity = {}
    result = _doctor()
    assert result.exit_code == 1, result.output


def test_an_identity_that_git_can_still_work_out_only_warns(world: World) -> None:
    del world.identity["user.name"]
    world.git_can_guess = True
    result = _doctor()
    assert result.exit_code == 0, result.output
    line = _line(result.output, "git identity")
    assert line.startswith("WARN") and "git config --global user.name" in line, line


def test_a_warning_alone_does_not_fail(world: World) -> None:
    world.packages = set()
    result = _doctor()
    assert result.exit_code == 0, result.output
    assert _line(result.output, "MCP extra").startswith("WARN")


def test_a_project_folder_that_does_not_exist_fails(world: World, tmp_path: Path) -> None:
    result = _doctor(str(tmp_path / "nope"))
    assert result.exit_code == 1
    assert _line(result.output, "project: nope").startswith("FAIL")


# --- criterion 4: a synced project's sign-in and repository access ----------------


def test_a_synced_project_checks_sign_in_access_and_default_branch(
    world: World, tmp_path: Path
) -> None:
    project = _project(tmp_path, shared=True, sync=True, account="ana")
    result = _doctor(str(project))
    assert result.exit_code == 0, result.output
    for subject in ("gh sign-in: widgets", "GitHub access: widgets",
                    "default branch: widgets"):
        assert _line(result.output, subject).startswith("PASS"), result.output
    assert "acme/widgets" in _line(result.output, "GitHub access: widgets")
    assert "main" in _line(result.output, "default branch: widgets")


@pytest.mark.parametrize("breakage", ["no gh", "signed out", "no access", "no fetch"])
def test_a_broken_synced_project_fails_with_a_fix(
    world: World, tmp_path: Path, breakage: str
) -> None:
    project = _project(tmp_path, shared=True, sync=True, account="ana")
    if breakage == "no gh":
        del world.programs["gh"]
        subject = "gh sign-in: widgets"
    elif breakage == "signed out":
        world.gh_login, world.gh_accounts = "", {}
        subject = "gh sign-in: widgets"
    elif breakage == "no access":
        world.repo_status = 404
        subject = "GitHub access: widgets"
    else:
        world.remote_ok = False
        subject = "default branch: widgets"
    result = _doctor(str(project))
    assert result.exit_code == 1, result.output
    if breakage == "no fetch":
        assert any(ln.startswith("FAIL") and "Fix:" in ln
                   for ln in result.output.splitlines()), result.output
    else:
        line = _line(result.output, subject)
        assert line.startswith("FAIL") and "Fix:" in line, line


def test_a_shared_project_with_no_gh_account_warns(world: World, tmp_path: Path) -> None:
    project = _project(tmp_path, shared=True, sync=True)
    result = _doctor(str(project))
    assert result.exit_code == 0, result.output
    line = _line(result.output, "gh account: widgets")
    assert line.startswith("WARN") and "--account ana" in line, line


def test_with_no_path_it_checks_each_shared_project_and_no_private_one(
    world: World, tmp_path: Path
) -> None:
    _project(tmp_path, "widgets", shared=True, sync=True)
    _project(tmp_path, "private")
    out = _doctor().output
    assert _line(out, "gh account: widgets").startswith("WARN")
    assert ": private:" not in out


def test_a_private_project_makes_no_github_request(world: World, tmp_path: Path) -> None:
    project = _project(tmp_path, "private")
    result = _doctor(str(project))
    assert result.exit_code == 0, result.output
    assert not [c for c in world.calls if c[0] == "gh" or "ls-remote" in c]
    assert "shared" not in _line(result.output, "project: private").replace("not shared", "")


# --- criterion 8: the skills, and the command that installs them ------------------


@pytest.mark.parametrize("name", ["eng-crew-issues", "eng-crew-pull-requests"])
def test_it_shows_whether_each_skill_is_installed_and_current(
    world: World, tmp_path: Path, name: str
) -> None:
    assert _line(_doctor().output, f"skill {name}").startswith("PASS")
    installed = tmp_path / "home" / ".claude" / "skills" / name / "SKILL.md"

    installed.unlink()
    line = _line(_doctor().output, f"skill {name}")
    assert line.startswith("WARN") and "not installed" in line
    assert "eng-crew install-skills" in line
    assert not installed.exists(), "doctor installed the skill"

    skill_install.install()
    installed.write_text(installed.read_text(encoding="utf-8") + "\nMine.\n",
                         encoding="utf-8")
    line = _line(_doctor().output, f"skill {name}")
    assert line.startswith("WARN") and "changed" in line


def test_a_skill_an_older_eng_crew_installed_shows_as_out_of_date(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source" / "a-skill"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text("one", encoding="utf-8")
    monkeypatch.setattr(skill_install, "SOURCE_DIR", source.parent)
    skill_install.install()
    (source / "SKILL.md").write_text("two", encoding="utf-8")
    line = _line(_doctor().output, "skill a-skill")
    assert line.startswith("WARN") and "out of date" in line
    assert "eng-crew install-skills" in line


# --- criteria 5, 6 and 7: the README ----------------------------------------------


def _readme() -> str:
    return (ROOT / "README.md").read_text(encoding="utf-8")


def _commands() -> list[str]:
    """Every line of every shell block in the README."""
    blocks = re.findall(r"^[ \t]*```(?:bash|sh|powershell)\n(.*?)^[ \t]*```", _readme(),
                        re.DOTALL | re.MULTILINE)
    return [ln.strip() for block in blocks for ln in block.splitlines() if ln.strip()]


def _section(title: str) -> str:
    """One README section, its subsections included."""
    start = re.search(rf"^(#+) {re.escape(title)}\n", _readme(), re.MULTILINE)
    assert start, f"no README section {title!r}"
    rest = _readme()[start.end():]
    # A line of a code block can start with "#", so the next heading is looked
    # for only outside the blocks.
    fenced = False
    lines = []
    for line in rest.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced and re.match(rf"#{{1,{len(start.group(1))}}} ", line):
            break
        lines.append(line)
    return "\n".join(lines)


def test_the_readme_install_steps_work_from_a_new_clone() -> None:
    commands = "\n".join(_commands())
    for broken in ("pip install eng-crew", "pip install 'eng-crew", "docker compose",
                   "cargo install yourmemory", "yourmemory setup claude",
                   "eng-crew run --project"):
        assert broken not in commands, broken
    for extra in (ROOT / "Dockerfile", ROOT / "docker-compose.yml"):
        assert not extra.exists()
    assert "\n## Docker" not in _readme()

    quickstart = _section("Quickstart") + _readme().split("## Quickstart", 1)[1]
    order = ["git clone https://github.com/VSJ-superhub/eng-crew", "cd eng-crew",
             "python -m venv .venv", 'pip install -e ".[mcp]"', ".env.example",
             "eng-crew doctor", "claude mcp add", "eng-crew install-skills"]
    places = [quickstart.find(step) for step in order]
    assert -1 not in places, dict(zip(order, places))
    assert places == sorted(places), dict(zip(order, places))
    assert "-m eng_crew.mcp_server" in quickstart
    assert "install.ps1" in quickstart and "install.sh" in quickstart


def test_each_eng_crew_command_in_the_readme_takes_what_it_is_given() -> None:
    runner = CliRunner()
    for command in _commands():
        match = re.match(r"eng-crew\s+([a-z][a-z-]*)", command)
        if match:
            result = runner.invoke(cli_app, [match.group(1), "--help"])
            assert result.exit_code == 0, command
    runs = [c for c in _commands() if c.startswith("eng-crew run")]
    assert runs
    for command in runs:        # `run TASK PROJECT`; there is no `--project`
        assert re.match(r'eng-crew run( --[a-z-]+)* "[^"]+" \S+', command), command


def test_the_readme_explains_how_a_group_shares_one_project() -> None:
    text = _section("Set up one shared project for a group")
    for step in ("git clone", "eng-crew shared", "eng-crew github-sync", "--account",
                 "eng-crew doctor", "eng-crew install-skills", "claude mcp add",
                 "CLAUDE.md", "gh auth login"):
        assert step in text, step


def test_the_readme_gives_yourmemory_steps_and_the_warning() -> None:
    text = _section("yourmemory — persistent memory across sessions")
    for part in ("optional", "personal", "Rust", "rustup.rs",
                 "git clone https://github.com/VSJ-superhub/rusty-mempalace",
                 "cargo install --locked --path cli", "claude mcp add",
                 "yourmemory-mcp"):
        assert part in text, part
    warning = text[text.index("Warning"):]
    assert "do not share a memory database" in warning.lower()
    assert "every project" in warning and "CLAUDE.md" in warning
