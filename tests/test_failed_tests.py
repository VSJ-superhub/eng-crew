"""A failed build says which tests failed.

The gate had the check's output and kept only "FAILED (pytest)", so neither a
person nor the failure triage could tell a real bug from an intermittent test.
These tests run the real gate over a small project and read what it records.
"""
from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient

from eng_crew import notify, tickets, tracker, triage, verify
from eng_crew.agents.verifier import VerifierAgent
from eng_crew.config import Settings
from eng_crew.providers.base import LLMResult
from eng_crew.state import TeamState


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "failed.db")
    tracker.close_connection()
    tracker._init_db()
    notify.forget_posted()
    yield tmp_path
    tracker.close_connection()
    notify.forget_posted()


# -- helpers ------------------------------------------------------------------

def _project(root: Path, test_source: str, **files: str) -> Path:
    project = root / "proj"
    (project / "tests").mkdir(parents=True)
    (project / "tests" / "test_app.py").write_text(test_source, encoding="utf-8")
    (project / "pytest.ini").write_text("[pytest]\npythonpath = .\n", encoding="utf-8")
    for name, source in files.items():
        (project / f"{name}.py").write_text(source, encoding="utf-8")
    return project


def _ticket(project: Path) -> int:
    ticket_id = tracker.add_backlog_item(
        "Add pagination", "the details", str(project), "",
        acceptance_criteria="- 20 rows a page")
    tickets.move(ticket_id, tickets.READY, "tester")
    tickets.move(ticket_id, tickets.IN_PROGRESS, "tester", "build started")
    return int(ticket_id)


def _gate(project: Path, run_id: int, *, fixes: int = 0,
          repair: Any = None) -> dict[str, Any]:
    agent = VerifierAgent(Settings(
        verification_max_fix_attempts=fixes, verification_red_phase="off",
        verification_lint=False))
    if repair:
        agent._repair = repair  # type: ignore[method-assign]
    state = cast(TeamState, {"raw_task": "do it", "project_path": str(project),
                             "run_id": run_id, "final_summary": "built it"})
    return dict(agent.run(state))


def _built(root: Path, test_source: str,
           **files: str) -> tuple[Path, int, int, dict[str, Any]]:
    project = _project(root, test_source, **files)
    ticket_id = _ticket(project)
    run_id = tracker.create_run("do it", str(project), ticket_id=ticket_id)
    out = _gate(project, run_id)
    tracker.finish_run(run_id, status="failed", final_summary=out["final_summary"])
    return project, ticket_id, run_id, out


def _row(ticket_id: int) -> dict[str, Any]:
    row = tracker.get_backlog_item(ticket_id)
    assert row is not None
    return row


def _record(run_id: int) -> str:
    """The run record, as stored."""
    run = tracker.get_run_detail(run_id) or {}
    return f"{run.get('final_summary')}\n{run.get('failed_tests')}"


TWO_FAIL = (
    "def test_alpha_breaks():\n    assert 1 == 2\n\n"
    "def test_beta_breaks():\n    assert 'a - b' == 'c'\n\n"
    "def test_gamma_holds():\n    assert True\n"
)

MANY_FAIL = (
    "import pytest\n\n"
    "@pytest.mark.parametrize('n', range(27))\n"
    "def test_many(n):\n    assert n < 0\n"
)


# -- criterion 1: the run record and the run log name each failed test --------

def test_the_run_record_and_log_name_each_failed_test(
    db: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _, _, run_id, out = _built(db, TWO_FAIL)
    log = capsys.readouterr().err
    for name in ("tests/test_app.py::test_alpha_breaks",
                 "tests/test_app.py::test_beta_breaks"):
        assert name in out["final_summary"]
        assert name in (tracker.get_run_detail(run_id) or {})["failed_tests"]
        assert name in log
    assert "test_gamma_holds" not in _record(run_id)
    # The message after the name is not part of the name.
    assert "test_beta_breaks - " not in out["final_summary"]


# -- criterion 2: over the limit, the text says how many it does not show -----

def test_over_the_limit_the_text_gives_the_number_left_out(
    db: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    from eng_crew import failed_tests

    _, _, run_id, out = _built(db, MANY_FAIL)
    shown = out["final_summary"].count("tests/test_app.py::test_many[")
    assert shown == failed_tests.MAX_NAMES < 27
    said = f"{27 - shown} more failed tests not shown"
    assert said in out["final_summary"]
    assert said in capsys.readouterr().err


def test_the_text_length_is_bounded_and_counts_what_it_cut(db: Path) -> None:
    from eng_crew import failed_tests

    result = verify.CheckResult(
        "pytest", "test", verify.FAILED,
        failed_names=tuple(f"tests/test_x.py::test_{i}_" + "x" * 500 for i in range(40)))
    entries = failed_tests.record([result], str(db))
    text = failed_tests.as_text(entries)
    assert len(text) <= failed_tests.MAX_TEXT_CHARS
    shown = text.count("tests/test_x.py::")
    assert 0 < shown < 40
    assert f"{40 - shown} more failed tests not shown" in text


# -- criterion 3: after a repair, the names are of that repair ----------------

def test_the_names_after_a_repair_are_the_tests_that_still_fail(
    db: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    source = (
        "import app\n\n"
        "def test_first():\n    assert app.FIRST\n\n"
        "def test_second():\n    assert app.SECOND\n"
    )
    project = _project(db, source, app="FIRST = False\nSECOND = False\n")
    run_id = tracker.create_run("do it", str(project), ticket_id=_ticket(project))

    def repair(*args: Any, **kwargs: Any) -> str:
        (project / "app.py").write_text("FIRST = True\nSECOND = False\n",
                                        encoding="utf-8")
        return "fixed one"

    out = _gate(project, run_id, fixes=1, repair=repair)
    stored = (tracker.get_run_detail(run_id) or {})["failed_tests"]
    for text in (stored, out["final_summary"]):
        assert "test_second" in text
        assert "test_first" not in text

    log = capsys.readouterr().err
    before, after = log.split("after repair 1:", 1)
    assert "test_first" in before and "test_second" in before
    assert "test_second" in after and "test_first" not in after
    # Each gate run stays on the run's timeline.
    events = [e["result_text"] for e in tracker.get_run_events(run_id)
              if e["agent_name"] == "verify_failed_tests"]
    assert len(events) == 2
    assert "test_first" in events[0] and "test_first" not in events[1]


def test_a_repair_that_passes_leaves_no_failed_names(db: Path) -> None:
    project = _project(db, "import app\n\ndef test_first():\n    assert app.FIRST\n",
                       app="FIRST = False\n")
    run_id = tracker.create_run("do it", str(project), ticket_id=_ticket(project))

    def repair(*args: Any, **kwargs: Any) -> str:
        (project / "app.py").write_text("FIRST = True  # fixed\n", encoding="utf-8")
        return "fixed"

    out = _gate(project, run_id, fixes=1, repair=repair)
    assert out["verification_passed"] is True
    assert not (tracker.get_run_detail(run_id) or {})["failed_tests"]
    assert "test_first" not in out["final_summary"]


# -- criterion 4: the diagnosis gets the names and the repair's last note -----

def test_triage_gets_the_failed_names_and_the_last_repair_note(db: Path) -> None:
    _, ticket_id, run_id, _ = _built(db, TWO_FAIL)
    for attempt, note in ((1, "first note, superseded"),
                          (2, "test_alpha_breaks is intermittent")):
        tracker.log_event(run_id, -1, f"verify_repair_{attempt}", LLMResult(text=note))
    # A summary that no longer holds the names: the record has to supply them.
    tracker.finish_run(run_id, status="failed",
                       final_summary="[VERIFICATION FAILED] FAILED (pytest)")

    text = triage.evidence(_row(ticket_id), [],
                           settings=Settings())
    assert "tests/test_app.py::test_alpha_breaks" in text
    assert "tests/test_app.py::test_beta_breaks" in text
    assert "test_alpha_breaks is intermittent" in text
    assert "first note, superseded" not in text


def test_triage_keeps_the_names_and_note_within_its_log_limit(db: Path) -> None:
    _, ticket_id, run_id, _ = _built(db, MANY_FAIL)
    tracker.log_event(run_id, -1, "verify_repair_1",
                      LLMResult(text="Q" * 5000 + " END OF NOTE"))
    tracker.finish_run(run_id, status="failed", final_summary="")
    ticket = _row(ticket_id)
    settings = Settings(triage_max_log_chars=600)

    text = triage.evidence(ticket, [], settings=settings)
    added = triage.failure_data(tracker.get_run_detail(run_id), 600)
    assert sum(len(body) for _, body in added) <= 600
    assert len(added) == 2
    assert "more failed tests not shown" in text
    assert "END OF NOTE" in text


# -- criterion 5: Technical details and the Discord message show the names ----

def test_technical_details_give_the_failed_names(db: Path) -> None:
    from eng_crew.dashboard.app import app

    _, ticket_id, _, _ = _built(db, TWO_FAIL)
    with TestClient(app) as client:
        [run] = client.get(f"/api/tickets/{ticket_id}/technical").json()["runs"]
    [check] = run["failed_checks"]
    assert check["check"] == "pytest"
    assert "tests/test_app.py::test_alpha_breaks" in check["names"]
    assert check["left_out"] == 0

    card = (Path(__file__).resolve().parents[1] /
            "eng_crew/dashboard/frontend/src/components/TechnicalDetails.tsx")
    assert "failed_checks" in card.read_text(encoding="utf-8")


def test_the_discord_failure_message_names_the_tests_within_the_limit(db: Path) -> None:
    _, ticket_id, run_id, _ = _built(db, TWO_FAIL)
    ticket = _row(ticket_id)
    content = notify.compose(ticket, notify.RUN_FAILED, "[VERIFICATION FAILED]",
                             Settings(), run_id=run_id)["content"]
    assert "tests/test_app.py::test_alpha_breaks" in content
    assert "tests/test_app.py::test_beta_breaks" in content
    assert content.rstrip().endswith(">")  # the link is still last


def test_a_long_list_of_names_fits_one_discord_message(db: Path) -> None:
    from eng_crew import failed_tests

    _, ticket_id, run_id, _ = _built(db, TWO_FAIL)
    result = verify.CheckResult(
        "pytest", "test", verify.FAILED,
        failed_names=tuple(f"t/test_x.py::test_{i}_@everyone_``` " + "x" * 90
                           for i in range(20)))
    tracker.update_run_failed_tests(
        run_id, failed_tests.dumps(failed_tests.record([result], str(db))))
    ticket = _row(ticket_id)
    content = notify.compose(ticket, notify.RUN_FAILED, "r " * 300, Settings(),
                             run_id=run_id,
                             diagnosis={"category": "real_bug", "next_step": "n " * 300},
                             )["content"]
    assert len(content) <= 2000
    assert "more failed tests not shown" in content
    assert "@everyone" not in content
    assert content.count("```") == 2


# -- criterion 6: no readable name, so the end of the output ------------------

def test_without_a_readable_name_the_record_shows_the_end_of_the_output(
    db: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    project = _project(db, "def test_a():\n    pass\n")
    (project / "tests" / "conftest.py").write_text(
        "raise RuntimeError('conftest went boom')\n", encoding="utf-8")
    run_id = tracker.create_run("do it", str(project), ticket_id=_ticket(project))
    out = _gate(project, run_id)

    assert "conftest went boom" in out["final_summary"]
    assert "conftest went boom" in (tracker.get_run_detail(run_id) or {})["failed_tests"]
    assert "no failed test name could be read" in capsys.readouterr().err


def test_the_end_of_the_output_is_short_and_redacted(
    db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from eng_crew import failed_tests

    monkeypatch.setenv("MY_API_KEY", "sk-very-secret-value-123456")
    code = ("import sys\n"
            "print('START OF OUTPUT')\n"
            "print('x' * 9000)\n"
            "print('key sk-very-secret-value-123456 ghp_abcdefghij1234567890')\n"
            "print('THE LAST LINE')\n"
            "sys.exit(1)\n")
    result = verify.run_check(
        verify.Check("npm run build", [sys.executable, "-c", code], "build"), db)
    text = failed_tests.as_text(failed_tests.record([result], str(db)))
    assert "THE LAST LINE" in text
    assert "START OF OUTPUT" not in text
    assert len(text) <= failed_tests.MAX_END_CHARS + 200
    assert "sk-very-secret-value-123456" not in text
    assert "ghp_abcdefghij1234567890" not in text


# -- criterion 7: the gate passes and fails as before -------------------------

def test_the_verdict_and_gate_line_do_not_change(db: Path) -> None:
    _, _, run_id, out = _built(db, TWO_FAIL)
    assert out["verification_passed"] is False
    assert out["verification_summary"] == "FAILED (pytest)"
    assert "[VERIFICATION FAILED] FAILED (pytest)" in out["final_summary"].splitlines()
    assert notify._gate_reason(run_id) == "[VERIFICATION FAILED] FAILED (pytest)"
    assert (tracker.get_run_detail(run_id) or {})["failed_tests"]


def test_a_passing_gate_records_no_failed_tests(db: Path) -> None:
    project = _project(db, "def test_ok():\n    pass\n")
    run_id = tracker.create_run("do it", str(project), ticket_id=_ticket(project))
    out = _gate(project, run_id)
    assert out["verification_passed"] is True
    assert out["final_summary"] == "built it"
    assert not (tracker.get_run_detail(run_id) or {})["failed_tests"]


# -- the other runners' reports -----------------------------------------------

@pytest.mark.parametrize(("check", "output", "names"), [
    ("cargo test",
     "test math::adds ... FAILED\n\nfailures:\n\n---- math::adds stdout ----\nboom\n\n"
     "failures:\n    math::adds\n    math::subs\n\ntest result: FAILED.",
     ["math::adds", "math::subs"]),
    ("go test",
     "--- FAIL: TestAdd (0.00s)\n    --- FAIL: TestAdd/zero (0.00s)\nFAIL\texample.com/x",
     ["TestAdd", "TestAdd/zero"]),
    ("npm test",
     "  \u25cf Console\n\n  \u25cf sums \u203a adds two\n\n"
     " FAIL  src/a.test.ts > sums > subtracts\n"
     "not ok 3 - divides\n",
     ["sums \u203a adds two", "src/a.test.ts > sums > subtracts", "divides"]),
    ("pytest",
     "ERROR    root:x.py:1 a log line\n"
     "=========== short test summary info ===========\n"
     "FAILED tests/test_a.py::test_p[a - b] - AssertionError: x\n"
     "ERROR tests/test_b.py - ImportError: no\n"
     "2 failed in 0.1s",
     ["tests/test_a.py::test_p[a - b]", "tests/test_b.py"]),
])
def test_names_are_read_from_each_runner(check: str, output: str,
                                         names: list[str]) -> None:
    from eng_crew import failed_tests

    assert failed_tests.names_in(check, output) == names
