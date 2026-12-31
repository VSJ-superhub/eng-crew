"""The test check can run in parallel, and a check that hits its time limit says so.

Run 100554 failed only with "timed out after 600s" although every test passed:
the suite needs about 550 s in one process. A project can now opt in to
pytest-xdist (`[tool.eng-crew] parallel-tests = true`), and a timeout is named
as one, kills the whole process tree and costs no repair pass.

The two criteria about eng-crew's own suite — three full parallel passes in
sequence, and under 75% of the serial time — are measurements of the suite
itself and cannot be a test inside it.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from eng_crew import overview, tickets, tracker, verify
from eng_crew.agents import verifier as verifier_mod
from eng_crew.agents.verifier import VerifierAgent, repair_prompt
from eng_crew.config import Settings
from eng_crew.providers.base import LLMResult

ROOT = Path(__file__).resolve().parents[1]
OPT_IN = "[tool.pytest.ini_options]\n\n[tool.eng-crew]\nparallel-tests = true\n"
PARALLEL = ["-n", "2", "--dist=loadfile"]
SETTING = "ENG_CREW_VERIFICATION_TIMEOUT"


def project(tmp_path: Path, *, opted_in: bool = True) -> Path:
    root = tmp_path / "proj"
    (root / "tests").mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        OPT_IN if opted_in else "[tool.pytest.ini_options]\n", encoding="utf-8")
    return root


@pytest.fixture
def launches(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Every check command the gate launches; none of them really runs."""
    seen: list[list[str]] = []

    def launch(cmd: list[str], cwd: Path, timeout: int, env: Any = None) -> Any:
        seen.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "1 passed", "")

    monkeypatch.setattr(verify, "_launch", launch)
    return seen


def have_xdist(monkeypatch: pytest.MonkeyPatch, installed: bool) -> None:
    def available(check: verify.Check, env: Any = None) -> bool:
        return installed or "xdist" not in check.cmd

    monkeypatch.setattr(verify, "_tool_available", available)


def pytest_cmd(launches: list[list[str]]) -> list[str]:
    return next(c for c in launches if "pytest" in c)


# --- which projects run in parallel -------------------------------------


def test_eng_crew_opts_in_and_runs_the_same_tests_in_parallel(
    monkeypatch: pytest.MonkeyPatch, launches: list[list[str]],
) -> None:
    """Criterion 1: parallel, and nothing added that selects other tests."""
    have_xdist(monkeypatch, True)
    serial = next(c for c in verify.detect_checks(ROOT) if c.name == "pytest").cmd

    verify.verify(ROOT, lint=False)

    assert pytest_cmd(launches) == [*serial, *PARALLEL]
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dev = pyproject["project"]["optional-dependencies"]["dev"]
    assert any(d.startswith("pytest-xdist") for d in dev)


def test_the_default_is_two_workers_and_never_the_core_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launches: list[list[str]],
) -> None:
    """Criterion 4."""
    monkeypatch.delenv("ENG_CREW_VERIFICATION_TEST_WORKERS", raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 64)
    have_xdist(monkeypatch, True)

    defaults = Settings(_env_file=None)  # type: ignore[call-arg]
    assert defaults.verification_test_workers == 2
    verify.verify(project(tmp_path))
    assert pytest_cmd(launches)[-3:] == PARALLEL
    assert "auto" not in pytest_cmd(launches)


def test_a_project_that_did_not_opt_in_runs_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launches: list[list[str]],
) -> None:
    """Criterion 5: even with xdist installed and a high worker number."""
    have_xdist(monkeypatch, True)
    root = project(tmp_path, opted_in=False)

    assert verify.parallel_opt_in(root) is False
    verify.verify(root, test_workers=8)
    assert launches == [[sys.executable, "-m", "pytest", "-q", "--no-header", "--tb=short"]]


@pytest.mark.parametrize("text", [
    "not toml [", '[tool.eng-crew]\nparallel-tests = "yes"\n', "tool = 3\n",
])
def test_an_unclear_opt_in_is_no_opt_in(tmp_path: Path, text: str) -> None:
    (tmp_path / "pyproject.toml").write_text(text, encoding="utf-8")
    assert verify.parallel_opt_in(tmp_path) is False


def test_without_xdist_the_check_runs_serially_and_does_not_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launches: list[list[str]],
) -> None:
    """Criterion 6."""
    have_xdist(monkeypatch, False)

    result = verify.verify(project(tmp_path), test_workers=2)

    assert result.passed and result.ran_any
    assert "-n" not in pytest_cmd(launches)


@pytest.mark.parametrize(("value", "expected"), [
    ("3", ["-n", "3", "--dist=loadfile"]), ("1", []), ("0", []),
])
def test_a_person_sets_the_number_of_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launches: list[list[str]],
    value: str, expected: list[str],
) -> None:
    """Criterion 7: the setting reaches the gate the build runs."""
    monkeypatch.setenv("ENG_CREW_VERIFICATION_TEST_WORKERS", value)
    have_xdist(monkeypatch, True)
    root = project(tmp_path)

    settings = Settings()
    state: Any = {"raw_task": "do it", "project_path": str(root), "run_id": 0}

    VerifierAgent(settings).run(state)

    assert settings.verification_test_workers == int(value)
    assert pytest_cmd(launches)[6:] == expected


def test_the_red_phase_stays_serial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = project(tmp_path)
    seen: list[list[str]] = []
    monkeypatch.setattr(verify, "new_test_files", lambda *a, **k: ["tests/test_a.py"])

    def replay(*args: Any, cmd: list[str], **kwargs: Any) -> tuple[bool, str]:
        seen.append(cmd)
        return True, "failed"

    monkeypatch.setattr(verify, "_replay_at", replay)

    verify.verify_red(root)

    assert verify.parallel_opt_in(root), "serial although the project opted in"
    assert seen and "-n" not in seen[0]


# --- failures from a parallel run ---------------------------------------


def parallel_failure_output() -> str:
    """What ``pytest -q -n 2`` prints for a large suite with one failure at the end."""
    progress = "\n".join("." * 72 + f" [{n:3d}%]" for n in range(1, 101))
    return (
        f"bringing up nodes...\n\n{progress}\n"
        "================================== FAILURES ===================================\n"
        "[gw1] win32 -- Python 3.11.9\n" + "E   assert 1 == 2\n" * 300
        + "=========================== short test summary info ===========================\n"
        "FAILED tests/test_zulu.py::test_the_last_one - assert 1 == 2\n"
        "1 failed, 7199 passed in 200.00s\n"
    )


def test_a_failed_test_in_a_parallel_run_is_named_in_the_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Criterion 8: the name survives the cut the report makes."""
    have_xdist(monkeypatch, True)
    monkeypatch.setattr(verify, "_launch", lambda cmd, *a, **k: subprocess.CompletedProcess(
        cmd, 1, parallel_failure_output(), ""))

    result = verify.verify(project(tmp_path))

    assert "tests/test_zulu.py::test_the_last_one" in result.failure_report()
    assert len(result.results[0].output) <= verify.MAX_CHECK_OUTPUT


def test_real_workers_run_the_same_tests_and_name_the_failure(tmp_path: Path) -> None:
    """Criteria 1 and 8 with pytest-xdist itself."""
    pytest.importorskip("xdist")
    root = project(tmp_path)
    (root / "tests" / "test_a.py").write_text(
        "def test_ok():\n    pass\n\ndef test_also_ok():\n    pass\n", encoding="utf-8")
    (root / "tests" / "test_b.py").write_text(
        "def test_broken():\n    assert 1 == 2\n", encoding="utf-8")

    result = verify.verify(root, test_workers=2)

    assert "-n 2" in result.results[0].cmd
    assert "tests/test_b.py::test_broken" in result.failure_report()
    assert "1 failed, 2 passed" in result.results[0].output


def test_real_workers_with_no_tests_are_a_skip(tmp_path: Path) -> None:
    pytest.importorskip("xdist")
    result = verify.verify(project(tmp_path), test_workers=2)
    assert result.results[0].status == verify.SKIPPED
    assert result.results[0].output == "no tests collected"


# --- eng-crew's own suite under workers ---------------------------------


@pytest.mark.parametrize("scratch", [True, False])
def test_each_worker_has_its_own_data_directory(tmp_path: Path, scratch: bool) -> None:
    """Criterion 2: two workers must not share one tracker database."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("ENG_CREW_DATA_DIR", "ENG_CREW_HOME", "PYTEST_XDIST_WORKER")}
    base = tmp_path / "eng-crew-scratch" / "run-abc"
    if scratch:
        env["ENG_CREW_DATA_DIR"] = str(base)
    seen = []
    for worker in ("gw0", "gw1"):
        done = subprocess.run(
            [sys.executable, "-c",
             "import sys, os; sys.path.insert(0, 'tests'); import conftest; "
             "from eng_crew import config, hooks; "
             "print(config.DATA_DIR); print(hooks.in_agent_session())"],
            cwd=ROOT, env={**env, "PYTEST_XDIST_WORKER": worker},
            capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        data_dir, in_session = done.stdout.strip().splitlines()
        seen.append(Path(data_dir))
        assert in_session == str(scratch), "a worker must look like the serial run"

    assert seen[0] != seen[1]
    assert base.resolve() not in seen


# --- the time limit -----------------------------------------------------


HEARTBEAT = (
    "import pathlib, sys, time\n"
    "path = pathlib.Path(sys.argv[1])\n"
    "for _ in range(400):\n"
    "    path.open('a').write('.')\n"
    "    time.sleep(0.1)\n"
)


@pytest.mark.parametrize("parent_waits", [True, False], ids=["parent-runs", "parent-gone"])
def test_no_process_continues_after_the_time_limit(tmp_path: Path, parent_waits: bool) -> None:
    """Criterion 9: also a grandchild, as an xdist worker is, and an orphan."""
    beat = tmp_path / "beat"
    script = tmp_path / "parent.py"
    script.write_text(
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {HEARTBEAT!r}, sys.argv[1]])\n"
        + ("time.sleep(40)\n" if parent_waits else ""),
        encoding="utf-8")
    check = verify.Check("pytest-like", [sys.executable, str(script), str(beat)], "test")

    started = time.monotonic()
    result = verify.run_check(check, tmp_path, timeout=8)
    elapsed = time.monotonic() - started

    assert result.status == verify.FAILED and result.timed_out
    assert elapsed < 30, "the gate waited for a process it should have stopped"
    assert beat.exists(), "the grandchild never started"
    time.sleep(0.5)
    size = beat.stat().st_size
    time.sleep(1.0)
    assert beat.stat().st_size == size, "a test process is still running"


def time_out(monkeypatch: pytest.MonkeyPatch, output: str = "") -> None:
    def launch(cmd: list[str], cwd: Path, timeout: int, env: Any = None) -> Any:
        raise subprocess.TimeoutExpired(cmd, timeout, output=output, stderr="")

    monkeypatch.setattr(verify, "_launch", launch)


def timed_out_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output: str = "......... [ 40%]\n",
) -> verify.VerificationResult:
    time_out(monkeypatch, output)
    return verify.verify(project(tmp_path, opted_in=False), timeout=600)


def test_a_timeout_names_the_limit_and_the_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Criterion 10: the summary, the report and the repair prompt."""
    result = timed_out_result(tmp_path, monkeypatch)

    for text in (result.summary(), result.failure_report(),
                 repair_prompt("do it", result), repair_prompt("do it", result, resumed=True)):
        assert SETTING in text and "600" in text and "time limit" in text
    assert "not a failing test" in result.failure_report()
    assert result.environment_only


def test_the_dashboard_says_the_tests_hit_the_time_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = timed_out_result(tmp_path, monkeypatch)
    words = overview.plain_failure(f"[VERIFICATION FAILED] {result.summary()}")

    assert words == ("The tests did not finish within the 600-second time limit "
                     f"({SETTING}).")
    mixed = verify.VerificationResult(results=[
        verify.CheckResult("ruff", "lint", verify.FAILED, "x.py:1: F401"), *result.results])
    both = overview.plain_failure(f"[VERIFICATION FAILED] {mixed.summary()}")
    assert both == f"The lint check failed. {words}"
    assert len(both) <= 160, "the card cuts a longer line"


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "parallel.db")
    tracker.close_connection()
    tracker._init_db()
    yield tmp_path
    tracker.close_connection()


def test_the_tickets_failure_note_names_the_limit_and_the_setting(
    db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Criterion 10: the note in the ticket's history."""
    from eng_crew import run as run_mod

    root = tmp_path / "ticketed"
    root.mkdir()
    ticket_id = tracker.add_backlog_item(
        "Add a thing", "d", str(root), "", acceptance_criteria="- it works")
    tickets.move(ticket_id, tickets.READY, "user")
    line = f"[VERIFICATION FAILED] {timed_out_result(tmp_path, monkeypatch).summary()}"

    def fake_pipeline(*, run_id: int, **_: Any) -> dict[str, Any]:
        tracker.finish_run(run_id, status="failed", final_summary=f"Did it.\n\n{line}")
        return {}

    monkeypatch.setattr(run_mod, "run_pipeline", fake_pipeline)
    run_mod.run_ticket(ticket_id, actor="queue", settings=Settings())

    notes = "\n".join(str(e["note"]) for e in tickets.events(ticket_id))
    assert "finished as failed" in notes
    assert "600" in notes and SETTING in notes and "time limit" in notes


# --- no repair for a run that was only slow ------------------------------


def gate_with(monkeypatch: pytest.MonkeyPatch, first: verify.VerificationResult) -> list[str]:
    """Run the gate on ``first`` then green; return the repair prompts it paid for."""
    results = [first, verify.VerificationResult(
        results=[verify.CheckResult("pytest", "test", verify.PASSED)])]
    monkeypatch.setattr(verify, "verify", lambda *a, **k: results.pop(0))
    monkeypatch.setattr(verify, "snapshot_tests", lambda *a, **k: {})
    monkeypatch.setattr(verify, "verify_red", lambda *a, **k: None)
    prompts_sent: list[str] = []

    def call_llm(provider: str, model: str, prompt: str, **kwargs: Any) -> LLMResult:
        prompts_sent.append(prompt)
        return LLMResult(text="ok")

    monkeypatch.setattr(verifier_mod, "call_llm", call_llm)
    state: Any = {"raw_task": "do it", "project_path": ".", "run_id": 0}
    VerifierAgent(Settings()).run(state)
    return prompts_sent


def test_a_run_that_only_hit_the_time_limit_gets_no_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Criterion 11."""
    result = timed_out_result(tmp_path, monkeypatch)
    assert not result.passed
    assert gate_with(monkeypatch, result) == []


@pytest.mark.parametrize("output", [
    "....F.... [ 40%]\n",
    "...\n..E",
    "tests/test_a.py::test_x FAILED [ 40%]\n",
    "[gw0] [ 40%] FAILED tests/test_a.py::test_x\n",
])
def test_a_timeout_after_a_reported_failure_still_gets_a_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output: str,
) -> None:
    sent = gate_with(monkeypatch, timed_out_result(tmp_path, monkeypatch, output))
    assert len(sent) == 1 and SETTING in sent[0]


def test_a_timeout_beside_another_failure_still_gets_a_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = timed_out_result(tmp_path, monkeypatch)
    result.results.append(verify.CheckResult("npm run build", "build", verify.FAILED, "boom"))
    assert result.results[0].timed_out and not result.only_slow
    assert len(gate_with(monkeypatch, result)) == 1


def test_a_lint_check_that_hits_the_time_limit_is_not_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    time_out(monkeypatch)
    check = verify.Check("lint", [sys.executable, "-c", "pass"], verify.LINT,
                         suffixes=(".py",), accepts_paths=True)

    result = verify.run_lint_check(check, tmp_path, ["a.py"], timeout=5)

    assert result.status == verify.FAILED and result.timed_out
