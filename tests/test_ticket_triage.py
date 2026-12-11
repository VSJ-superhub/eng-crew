"""The failure triage agent — the advisory read of a ticket that went wrong.

A ticket that fails tells you *that* it failed: a run status, a gate line, a
reviewer's objection, a budget stop. Working out what *kind* of failure it was
— and therefore what to do about it — was left to whoever opened the dashboard.
Triage is a cheap local model that reads the evidence already recorded and
writes one short diagnosis into the ticket's history: a category, a plain
summary, a suggested next step.

These tests pin the two properties that make it safe to wire into the
lifecycle: it is **advisory only** — it never moves a ticket, starts a run or
retries a build — and it is **best-effort** — an unreachable or incoherent
model records no diagnosis, logs why, and never touches the transition that
triggered it. And the one that makes it worth having: budget stops and merge
conflicts are recognised from the recorded events even with no model at all.
"""
from __future__ import annotations

import logging
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic_settings import SettingsConfigDict

from eng_crew import basing, budget, config, notify, resolve, review, tickets, tracker, triage
from eng_crew.agents import base as agent_base
from eng_crew.config import Settings
from eng_crew.providers.base import LLMResult

REPLY = (
    "CATEGORY: real_bug\n"
    "SUMMARY: the pagination helper divides by a page size of zero.\n"
    "NEXT STEP: fix the guard in paginate() and build the ticket again.\n"
)


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setattr(tracker, "DB_PATH", tmp_path / "triage.db")
    tracker.close_connection()
    tracker._init_db()
    notify.forget_posted()
    yield tmp_path
    triage.wait(10)
    tracker.close_connection()
    notify.forget_posted()


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Stub the one model call. Records it; the reply is settable."""
    calls: list[dict[str, Any]] = []
    box: dict[str, Any] = {"text": REPLY}

    def fake_call_llm(provider: str, model: str, prompt: str,
                      **kwargs: Any) -> LLMResult:
        calls.append({"provider": provider, "model": model, "prompt": prompt,
                      "kwargs": kwargs})
        if isinstance(box["text"], Exception):
            raise box["text"]
        return LLMResult(text=box["text"], provider=provider, model=model)

    monkeypatch.setattr(agent_base, "call_llm", fake_call_llm)
    return {"calls": calls, "box": box}


@pytest.fixture
def triage_on(monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Triage enabled in config, as a user who switched it on would have it."""
    monkeypatch.setattr(config.settings, "triage_enabled", True)
    return config.settings


# -- helpers ------------------------------------------------------------------

def make_ticket(**kw: Any) -> int:
    ticket_id = tracker.add_backlog_item(
        "Add pagination to the runs table", "the details", "/proj", "",
        project_id=7, acceptance_criteria="- 20 rows a page", **kw,
    )
    tickets.move(ticket_id, tickets.READY, "tester")
    return int(ticket_id)


def failed_run(ticket_id: int, *,
               summary: str = "[VERIFICATION FAILED] 3 tests failed",
               log_text: str = "") -> int:
    """A ticket in progress whose run is over and failed, not yet settled."""
    tickets.move(ticket_id, tickets.IN_PROGRESS, "tester", "build started")
    run_id = tracker.create_run("build it", "/proj", ticket_id=ticket_id)
    if log_text:
        path = Path(tempfile.mkdtemp()) / "run.log"
        path.write_text(log_text, encoding="utf-8")
        tracker.update_run_log_path(run_id, str(path))
    tracker.finish_run(run_id, status="failed", final_summary=summary)
    return int(run_id)


def settle_failed(ticket_id: int, run_id: int) -> None:
    """What eng_crew.run does when a run comes back failed."""
    tickets.move(ticket_id, tickets.REJECTED, "cli",
                 f"run {run_id} finished as failed")


def triage_events(ticket_id: int) -> list[dict[str, Any]]:
    triage.wait(10)  # automatic triage runs on a thread of its own
    return [e for e in tickets.events(ticket_id) if e.get("actor") == triage.ACTOR]


def status_of(ticket_id: int) -> str:
    return str((tracker.get_backlog_item(ticket_id) or {}).get("status") or "")


def diagnosed(ticket_id: int, **kw: Any) -> dict[str, str]:
    """Triage the ticket and insist it reached a diagnosis."""
    diagnosis = triage.diagnose(ticket_id, **kw)
    assert diagnosis is not None, "expected a diagnosis"
    return diagnosis


# -- criterion 1: the CLI prints exactly one category --------------------------

def test_the_cli_prints_a_diagnosis_with_exactly_one_category(
        db: Path, model: dict[str, Any]) -> None:
    from typer.testing import CliRunner

    from eng_crew.cli import app

    ticket_id = make_ticket()
    settle_failed(ticket_id, failed_run(ticket_id))

    out = CliRunner().invoke(app, ["triage", str(ticket_id)]).output
    found = [c for c in triage.CATEGORIES if c in out]
    assert found == ["real_bug"], out


def test_every_category_the_agent_may_use_is_one_of_the_seven() -> None:
    assert triage.CATEGORIES == (
        "real_bug", "flaky_test", "environment", "unclear_criteria",
        "budget_exhausted", "merge_conflict", "unknown",
    )


def test_a_category_the_model_invents_becomes_unknown(
        db: Path, model: dict[str, Any]) -> None:
    model["box"]["text"] = "CATEGORY: cosmic_rays\nSUMMARY: who knows\nNEXT STEP: look"
    ticket_id = make_ticket()
    settle_failed(ticket_id, failed_run(ticket_id))

    assert diagnosed(ticket_id, settings=Settings())["category"] == "unknown"


# -- criterion 2: a plain summary and one suggested next step ------------------

def test_the_diagnosis_carries_a_plain_summary_and_one_next_step(
        db: Path, model: dict[str, Any]) -> None:
    ticket_id = make_ticket()
    settle_failed(ticket_id, failed_run(ticket_id))

    diagnosis = diagnosed(ticket_id, settings=Settings())
    assert diagnosis["summary"] == (
        "the pagination helper divides by a page size of zero."
    )
    assert diagnosis["next_step"] == (
        "fix the guard in paginate() and build the ticket again."
    )
    note = str(triage_events(ticket_id)[-1]["note"])
    assert diagnosis["summary"] in note
    assert diagnosis["next_step"] in note
    assert triage.NEXT_STEP_PREFIX in note


# -- criterion 3: recorded as `triage`, and it moves nothing -------------------

def test_the_diagnosis_is_recorded_as_triage_without_changing_the_status(
        db: Path, model: dict[str, Any]) -> None:
    ticket_id = make_ticket()
    settle_failed(ticket_id, failed_run(ticket_id))
    before = status_of(ticket_id)

    diagnosed(ticket_id, settings=Settings())

    events = triage_events(ticket_id)
    assert len(events) == 1
    assert str(events[0]["note"]).startswith(triage.NOTE_PREFIX)
    assert events[0]["from_status"] == events[0]["to_status"] == before
    assert status_of(ticket_id) == before


def test_triage_is_eng_crew_itself_and_so_may_never_ship_a_ticket() -> None:
    assert triage.ACTOR in tickets.ROBOTS


# -- criterion 4: enabled, each trigger triages automatically ------------------

def trigger_run_failed(ticket_id: int) -> None:
    settle_failed(ticket_id, failed_run(ticket_id))


def trigger_changes_requested(ticket_id: int) -> None:
    tickets.note(
        ticket_id, review.REVIEWER_ACTOR,
        f"{review.NOTE_PREFIX} {review.CHANGES_REQUESTED} — criterion 2 is a stub",
    )


def trigger_review_unavailable(ticket_id: int) -> None:
    tickets.note(ticket_id, review.REVIEWER_ACTOR,
                 f"{review.UNAVAILABLE_PREFIX} the reviewer could not be reached")


def trigger_budget_stop(ticket_id: int) -> None:
    tracker.update_backlog_item(ticket_id, budget_usd=0.0)
    assert not budget.allows(ticket_id, "a build")


def trigger_conflict(ticket_id: int) -> None:
    tickets.note(
        ticket_id, "basing",
        f"{basing.CONFLICT_NOTE_PREFIX} #3 and #4 conflict — the build was refused",
    )


TRIGGERS: dict[str, Callable[[int], None]] = {
    "run_failed": trigger_run_failed,
    "changes_requested": trigger_changes_requested,
    "review_unavailable": trigger_review_unavailable,
    "budget_stopped": trigger_budget_stop,
    "conflict": trigger_conflict,
}


@pytest.mark.parametrize("name", sorted(TRIGGERS))
def test_each_trigger_triages_automatically_when_enabled(
        db: Path, model: dict[str, Any], triage_on: Settings, name: str) -> None:
    ticket_id = make_ticket()
    TRIGGERS[name](ticket_id)

    assert len(triage_events(ticket_id)) == 1, name
    assert len(model["calls"]) == 1, name


def test_the_triggers_are_the_notifiable_facts_about_a_failing_ticket() -> None:
    assert triage.TRIGGERS == frozenset({
        notify.RUN_FAILED, notify.CHANGES_REQUESTED, notify.REVIEW_UNAVAILABLE,
        notify.BUDGET_STOPPED, notify.CONFLICT,
    })
    assert set(TRIGGERS) == set(triage.TRIGGERS)


def test_a_transition_worth_no_triage_is_not_triaged(
        db: Path, model: dict[str, Any], triage_on: Settings) -> None:
    ticket_id = make_ticket()
    tickets.move(ticket_id, tickets.IN_PROGRESS, "tester")
    tickets.move(ticket_id, tickets.IN_REVIEW, "cli", "run 1 finished as completed")

    assert triage_events(ticket_id) == []
    assert model["calls"] == []


def test_a_triage_that_blows_up_never_fails_the_transition(
        db: Path, triage_on: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(*a: Any, **kw: Any) -> None:
        raise RuntimeError("triage is broken")

    monkeypatch.setattr(triage, "on_ticket_event", explode)
    ticket_id = make_ticket()
    settle_failed(ticket_id, failed_run(ticket_id))

    assert status_of(ticket_id) == tickets.REJECTED
    assert triage_events(ticket_id) == []


# -- criterion 5: on by default, and ENG_CREW_TRIAGE_ENABLED=false turns it off -

class EnvOnlySettings(Settings):
    """Settings that read the environment and no `.env` file.

    A developer's own `.env` must not decide what the default is.
    """
    model_config = SettingsConfigDict(**{**Settings.model_config, "env_file": None})


def default_settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Settings as a fresh install has them: no ENG_CREW_TRIAGE_ENABLED anywhere."""
    monkeypatch.delenv("ENG_CREW_TRIAGE_ENABLED", raising=False)
    return EnvOnlySettings()


@pytest.fixture
def triage_default(monkeypatch: pytest.MonkeyPatch) -> Settings:
    """The live settings with triage at its default, undoing the suite's pin."""
    default = default_settings(monkeypatch)
    monkeypatch.setattr(config.settings, "triage_enabled", default.triage_enabled)
    return config.settings


def test_triage_is_on_by_default_and_the_env_still_turns_it_off(
        monkeypatch: pytest.MonkeyPatch) -> None:
    default = default_settings(monkeypatch)
    assert default.triage_enabled is True
    assert triage.enabled(default) is True

    monkeypatch.setenv("ENG_CREW_TRIAGE_ENABLED", "false")
    off = EnvOnlySettings()
    assert off.triage_enabled is False
    assert triage.enabled(off) is False


@pytest.mark.parametrize("name", ["run_failed", "changes_requested"])
def test_with_no_configuration_a_failure_is_triaged_automatically(
        db: Path, model: dict[str, Any], triage_default: Settings,
        name: str) -> None:
    ticket_id = make_ticket()
    TRIGGERS[name](ticket_id)

    assert len(triage_events(ticket_id)) == 1, name
    assert len(model["calls"]) == 1, name


def test_with_triage_turned_off_no_model_is_called_and_nothing_recorded(
        db: Path, model: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENG_CREW_TRIAGE_ENABLED", "false")
    off = EnvOnlySettings()
    assert off.triage_enabled is False
    monkeypatch.setattr(config.settings, "triage_enabled", off.triage_enabled)

    for name in sorted(TRIGGERS):
        other = make_ticket()
        TRIGGERS[name](other)
        assert triage_events(other) == [], name
    assert model["calls"] == []


def test_default_triage_with_an_unreachable_model_stays_advisory_and_harmless(
        db: Path, model: dict[str, Any], triage_default: Settings,
        caplog: pytest.LogCaptureFixture) -> None:
    model["box"]["text"] = RuntimeError("connection refused: localhost:11434")
    ticket_id = make_ticket()
    budget_before = (tracker.get_backlog_item(ticket_id) or {}).get("budget_usd")

    with caplog.at_level(logging.WARNING):
        run_id = failed_run(ticket_id)
        runs_before = len(tracker.get_ticket_runs(ticket_id))
        settle_failed(ticket_id, run_id)          # must not raise
        triage.wait(10)

    assert len(model["calls"]) == 1               # the default hook did try
    assert triage_events(ticket_id) == []          # and recorded no guess
    assert status_of(ticket_id) == tickets.REJECTED
    assert len(tracker.get_ticket_runs(ticket_id)) == runs_before
    assert (tracker.get_backlog_item(ticket_id) or {}).get("budget_usd") == budget_before
    assert "connection refused" in caplog.text


def test_the_docs_say_triage_is_on_by_default_and_how_to_turn_it_off() -> None:
    root = Path(__file__).resolve().parents[1]
    for doc in (".env.example", "README.md", "CLAUDE.md"):
        text = (root / doc).read_text(encoding="utf-8")
        assert "ENG_CREW_TRIAGE_ENABLED=false" in text, doc
        lowered = " ".join(text.lower().split())
        assert "on by default" in lowered, doc
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert "| `ENG_CREW_TRIAGE_ENABLED` | `true` |" in readme
    assert "ENG_CREW_TRIAGE_ENABLED=true" not in readme

    # No text about triage still calls it off by default. A block is a
    # paragraph, a list item or a table row, so autopilot's and Entroly's own
    # "off by default" (both still true) are not read as triage's.
    import re

    for path in (root / ".env.example", root / "README.md", root / "CLAUDE.md",
                 root / "eng_crew" / "config.py", root / "eng_crew" / "triage.py",
                 root / "eng_crew" / "notify.py"):
        text = path.read_text(encoding="utf-8")
        for block in re.split(r"\n\s*\n|\n(?=\s*- )|\n(?=\|)", text):
            if "triage" in block.lower():
                assert "off by default" not in " ".join(block.lower().split()), (
                    f"{path.name}: {block[:200]}")


def test_the_config_comments_match_the_new_default() -> None:
    source = (Path(__file__).resolve().parents[1] / "eng_crew" / "config.py"
              ).read_text(encoding="utf-8")
    start = source.index("# --- Failure triage")
    block = source[start:source.index("triage_timeout_seconds", start)]
    assert "on by default" in block.lower()
    assert "off by default" not in block.lower()
    assert "ENG_CREW_TRIAGE_ENABLED=false" in block


def test_the_suite_pins_triage_off_so_no_test_reaches_a_real_model() -> None:
    import os

    assert os.environ.get("ENG_CREW_TRIAGE_ENABLED") == "false"
    assert config.settings.triage_enabled is False
    assert Settings().triage_enabled is False


# -- criterion 6: the model is configurable, and defaults to Ollama ------------

def test_the_triage_model_defaults_to_the_ollama_provider(
        db: Path, model: dict[str, Any]) -> None:
    cfg = Settings(triage_provider=None, triage_model=None)
    assert triage.triage_config(cfg)["provider"] == "ollama"
    assert triage.triage_config(cfg)["model"]

    ticket_id = make_ticket()
    settle_failed(ticket_id, failed_run(ticket_id))
    diagnosed(ticket_id, settings=cfg)
    assert model["calls"][0]["provider"] == "ollama"


def test_the_triage_provider_and_model_come_from_the_env(
        db: Path, model: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENG_CREW_TRIAGE_PROVIDER", "openrouter")
    monkeypatch.setenv("ENG_CREW_TRIAGE_MODEL", "some/cheap-model")
    cfg = Settings()

    ticket_id = make_ticket()
    settle_failed(ticket_id, failed_run(ticket_id))
    diagnosed(ticket_id, settings=cfg)

    assert model["calls"][0]["provider"] == "openrouter"
    assert model["calls"][0]["model"] == "some/cheap-model"


@pytest.mark.parametrize("doc", [".env.example", "CLAUDE.md", "README.md"])
def test_the_settings_are_documented(doc: str) -> None:
    text = (Path(__file__).resolve().parents[1] / doc).read_text(encoding="utf-8")
    assert "ENG_CREW_TRIAGE_ENABLED" in text
    assert "ENG_CREW_TRIAGE_PROVIDER" in text
    assert "ENG_CREW_TRIAGE_MODEL" in text


# -- criterion 7: an unreachable or incoherent model is not a verdict ----------

@pytest.mark.parametrize("reply", [
    RuntimeError("connection refused: localhost:11434"),
    "",
    "   ",
    "I'm sorry, I can't help with that.",
])
def test_a_model_that_cannot_answer_records_no_diagnosis(
        db: Path, model: dict[str, Any], caplog: pytest.LogCaptureFixture,
        reply: object) -> None:
    model["box"]["text"] = reply
    ticket_id = make_ticket()
    settle_failed(ticket_id, failed_run(ticket_id))

    with caplog.at_level(logging.WARNING, logger="eng_crew.triage"):
        assert triage.diagnose(ticket_id, settings=Settings()) is None

    assert triage_events(ticket_id) == []
    assert caplog.text.strip(), "the reason was not logged"
    assert status_of(ticket_id) == tickets.REJECTED


def test_a_budget_stop_is_recognised_with_no_model_at_all(
        db: Path, model: dict[str, Any]) -> None:
    model["box"]["text"] = RuntimeError("connection refused")
    ticket_id = make_ticket()
    trigger_budget_stop(ticket_id)

    diagnosis = diagnosed(ticket_id, kind=notify.BUDGET_STOPPED,
                          settings=Settings())
    assert diagnosis["category"] == "budget_exhausted"
    assert diagnosis["summary"] and diagnosis["next_step"]
    assert "budget" in diagnosis["next_step"]
    assert str(triage_events(ticket_id)[-1]["note"]).startswith(
        f"{triage.NOTE_PREFIX} budget_exhausted"
    )


def test_a_merge_conflict_is_recognised_with_no_model_at_all(
        db: Path, model: dict[str, Any]) -> None:
    model["box"]["text"] = RuntimeError("connection refused")
    ticket_id = make_ticket()
    trigger_conflict(ticket_id)

    diagnosis = diagnosed(ticket_id, kind=notify.CONFLICT, settings=Settings())
    assert diagnosis["category"] == "merge_conflict"
    assert "resolve" in diagnosis["next_step"]


def test_a_recorded_fact_beats_the_models_guess(
        db: Path, model: dict[str, Any]) -> None:
    ticket_id = make_ticket()
    trigger_budget_stop(ticket_id)

    diagnosis = diagnosed(ticket_id, kind=notify.BUDGET_STOPPED,
                          settings=Settings())
    assert diagnosis["category"] == "budget_exhausted"


# -- criterion 8: triage is advisory only -------------------------------------

def test_triage_never_moves_a_ticket_starts_a_run_or_retries_a_build(
        db: Path, model: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from eng_crew import dispatch
    from eng_crew import run as run_mod

    ticket_id = make_ticket()
    settle_failed(ticket_id, failed_run(ticket_id))
    before = status_of(ticket_id)
    runs_before = len(tracker.get_ticket_runs(ticket_id))

    def forbidden(name: str) -> Callable[..., Any]:
        def refuse(*a: Any, **kw: Any) -> Any:
            raise AssertionError(f"triage called {name}")
        return refuse

    monkeypatch.setattr(tickets, "move", forbidden("tickets.move"))
    monkeypatch.setattr(run_mod, "run_ticket", forbidden("run.run_ticket"))
    monkeypatch.setattr(run_mod, "run_pipeline", forbidden("run.run_pipeline"))
    monkeypatch.setattr(dispatch, "dispatch_task", forbidden("dispatch.dispatch_task"))
    monkeypatch.setattr(dispatch, "build_ticket", forbidden("dispatch.build_ticket"))
    monkeypatch.setattr(tracker, "create_run", forbidden("tracker.create_run"))

    diagnosis = diagnosed(ticket_id, settings=Settings())

    assert diagnosis["category"] == "real_bug"
    assert status_of(ticket_id) == before
    assert len(tracker.get_ticket_runs(ticket_id)) == runs_before


# -- criterion 9: long logs are truncated before the model sees them ----------

def test_long_logs_are_truncated_to_the_configured_limit(
        db: Path, model: dict[str, Any]) -> None:
    log_text = "the start of the log\n" + ("noise\n" * 20000) + "the end of the log\n"
    ticket_id = make_ticket()
    settle_failed(ticket_id, failed_run(ticket_id, log_text=log_text))

    diagnosed(ticket_id, settings=Settings(triage_max_log_chars=500))

    prompt = str(model["calls"][0]["prompt"])
    assert len(prompt) < len(log_text)
    assert "the end of the log" in prompt
    assert "the start of the log" not in prompt
    assert triage.TRUNCATION_NOTE in prompt


def test_a_short_log_is_sent_whole_with_no_truncation_note(
        db: Path, model: dict[str, Any]) -> None:
    ticket_id = make_ticket()
    settle_failed(ticket_id, failed_run(ticket_id, log_text="all of it\n"))

    diagnosed(ticket_id, settings=Settings(triage_max_log_chars=500))
    prompt = str(model["calls"][0]["prompt"])
    assert "all of it" in prompt
    assert triage.TRUNCATION_NOTE not in prompt


def test_the_evidence_carries_what_was_recorded_about_the_failure(
        db: Path, model: dict[str, Any]) -> None:
    ticket_id = make_ticket()
    settle_failed(ticket_id, failed_run(ticket_id, log_text="ZeroDivisionError\n"))

    diagnosed(ticket_id, settings=Settings())
    prompt = str(model["calls"][0]["prompt"])
    assert "[VERIFICATION FAILED] 3 tests failed" in prompt     # the gate's line
    assert "ZeroDivisionError" in prompt                        # the run's log
    assert "20 rows a page" in prompt                           # the criteria
    assert "finished as failed" in prompt                       # the ticket events


# -- criterion 10: the push carries the category and the next step ------------

@pytest.fixture
def webhook(monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setattr(config.settings, "discord_webhook_url",
                        "https://discord.com/api/webhooks/1/tok")
    monkeypatch.setattr(config.settings, "discord_notify_user_id", "")
    return config.settings


@pytest.fixture
def posts(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []

    def fake_post(url: str, *, json: Any = None, timeout: Any = None,
                  **kw: Any) -> Any:
        sent.append({"url": url, "payload": json})

        class Reply:
            status_code = 204
            text = ""
        return Reply()

    monkeypatch.setattr("eng_crew.notify.httpx.post", fake_post)
    return sent


def test_the_push_for_a_triaged_ticket_names_the_category_and_next_step(
        db: Path, model: dict[str, Any], triage_on: Settings, webhook: Settings,
        posts: list[dict[str, Any]]) -> None:
    ticket_id = make_ticket()
    settle_failed(ticket_id, failed_run(ticket_id))
    triage.wait(10)

    content = str(posts[-1]["payload"]["content"])
    assert "real_bug" in content
    assert "fix the guard in paginate()" in content


def test_with_triage_off_the_push_is_exactly_what_it_was(
        db: Path, model: dict[str, Any], webhook: Settings,
        posts: list[dict[str, Any]]) -> None:
    ticket_id = make_ticket()
    settle_failed(ticket_id, failed_run(ticket_id))
    triage.wait(10)

    content = str(posts[-1]["payload"]["content"])
    assert triage.PUSH_PREFIX not in content
    assert not any(c in content for c in triage.CATEGORIES)


def test_a_triage_with_no_diagnosis_leaves_the_push_alone(
        db: Path, model: dict[str, Any], triage_on: Settings, webhook: Settings,
        posts: list[dict[str, Any]]) -> None:
    model["box"]["text"] = RuntimeError("connection refused")
    ticket_id = make_ticket()
    settle_failed(ticket_id, failed_run(ticket_id))
    triage.wait(10)

    assert len(posts) == 1
    assert triage.PUSH_PREFIX not in str(posts[-1]["payload"]["content"])


# -- a slow local model never holds up the transition --------------------------

def test_a_slow_triage_model_does_not_hold_up_the_transition(
        db: Path, triage_on: Settings, webhook: Settings,
        posts: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    release = threading.Event()

    def slow_call_llm(provider: str, model: str, prompt: str,
                      **kwargs: Any) -> LLMResult:
        release.wait(10)
        return LLMResult(text=REPLY, provider=provider, model=model)

    monkeypatch.setattr(agent_base, "call_llm", slow_call_llm)
    ticket_id = make_ticket()
    settle_failed(ticket_id, failed_run(ticket_id))

    # The status change landed while the model is still thinking, and the
    # push waits for the diagnosis rather than going out without it.
    assert status_of(ticket_id) == tickets.REJECTED
    assert posts == []

    release.set()
    assert triage.wait(10)
    assert len(triage_events(ticket_id)) == 1
    assert len(posts) == 1
    assert "real_bug" in str(posts[-1]["payload"]["content"])


def test_an_ollama_triage_turns_thinking_off_and_holds_the_reply_to_a_schema(
        db: Path, model: dict[str, Any]) -> None:
    ticket_id = make_ticket()
    triage.diagnose(ticket_id, kind="run_failed", settings=Settings())

    kwargs = model["calls"][-1]["kwargs"]
    assert model["calls"][-1]["provider"] == "ollama"
    assert kwargs["think"] is False
    assert kwargs["format"] == triage.OLLAMA_SCHEMA
    assert kwargs["format"]["properties"]["category"]["enum"] == list(triage.CATEGORIES)


def test_a_json_reply_is_read_as_a_diagnosis() -> None:
    reply = ('{"category": "flaky_test", "summary": "a race  in the suite",'
             ' "next_step": "retry the build"}')
    assert triage.parse(reply) == {
        "category": "flaky_test", "summary": "a race in the suite",
        "next_step": "retry the build",
    }
    assert triage.parse('{"category": "invented", "summary": "s", "next_step": "n"}'
                        )["category"] == "unknown"
    assert triage.parse('{"category": "real_bug", "summary": ""}') is None


def test_the_ollama_provider_sends_think_and_format_only_when_asked(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from eng_crew.providers import ollama

    sent: list[dict[str, Any]] = []

    class Reply:
        def raise_for_status(self) -> None: ...
        def json(self) -> dict[str, Any]:
            return {"message": {"content": "ok"}}

    def fake_post(url: str, json: Any = None, timeout: Any = None) -> Reply:
        sent.append(json)
        return Reply()

    monkeypatch.setattr(ollama.requests, "post", fake_post)
    ollama.OllamaProvider().call("m", "p")
    ollama.OllamaProvider().call("m", "p", think=False, format={"type": "object"})

    assert "think" not in sent[0] and "format" not in sent[0]
    assert sent[1]["think"] is False and sent[1]["format"] == {"type": "object"}


# -- asking for a diagnosis: the Diagnose button and /triage ------------------

def test_what_counts_as_a_failure_worth_diagnosing(db: Path) -> None:
    fresh = make_ticket()
    assert triage.failure_kind(fresh) == ""

    building = make_ticket()
    tickets.move(building, tickets.IN_PROGRESS, "tester")
    assert triage.failure_kind(building) == ""

    rejected = make_ticket()
    settle_failed(rejected, failed_run(rejected))
    assert triage.failure_kind(rejected) == "run_failed"

    asked = make_ticket()
    trigger_changes_requested(asked)
    tickets.move(asked, tickets.IN_PROGRESS, "tester")
    tickets.move(asked, tickets.IN_REVIEW, "cli")
    trigger_changes_requested(asked)
    assert triage.failure_kind(asked) == "changes_requested"

    broke = make_ticket()
    trigger_budget_stop(broke)
    assert triage.failure_kind(broke) == "budget_stopped"

    conflicted = make_ticket()
    trigger_conflict(conflicted)
    assert triage.failure_kind(conflicted) == "conflict"
    tickets.note(conflicted, "resolver",
                 f"{resolve.NOTE_PREFIX} resolved the conflicts on a branch")
    assert triage.failure_kind(conflicted) == ""

    assert triage.failure_kind(999_999) == ""


def test_a_ticket_with_nothing_failed_is_refused_with_the_reason(db: Path) -> None:
    ticket_id = make_ticket()
    assert "nothing to diagnose" in (triage.refusal(ticket_id) or "")
    assert "no ticket" in (triage.refusal(999_999) or "")
    with pytest.raises(triage.TriageRefused):
        triage.request(ticket_id)


def test_asking_works_with_automatic_triage_off_and_records_one_diagnosis(
        db: Path, model: dict[str, Any]) -> None:
    ticket_id = make_ticket()
    settle_failed(ticket_id, failed_run(ticket_id))
    assert triage_events(ticket_id) == []          # automatic triage is off

    diagnosis = triage.request(ticket_id)

    assert diagnosis and diagnosis["category"] == "real_bug"
    assert len(triage_events(ticket_id)) == 1
    assert status_of(ticket_id) == tickets.REJECTED
    assert not triage.diagnosing(ticket_id)
    assert triage.latest_diagnosis(ticket_id)["next_step"].startswith("fix the guard")


def test_a_second_ask_while_one_runs_is_refused(
        db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    release = threading.Event()

    def slow_call_llm(provider: str, model: str, prompt: str,
                      **kwargs: Any) -> LLMResult:
        release.wait(10)
        return LLMResult(text=REPLY, provider=provider, model=model)

    monkeypatch.setattr(agent_base, "call_llm", slow_call_llm)
    ticket_id = make_ticket()
    settle_failed(ticket_id, failed_run(ticket_id))

    assert triage.start(ticket_id) is None
    assert triage.diagnosing(ticket_id)
    assert "already being diagnosed" in (triage.start(ticket_id) or "")

    release.set()
    assert triage.wait(10)
    assert not triage.diagnosing(ticket_id)
    assert len(triage_events(ticket_id)) == 1


@pytest.fixture
def client(db: Path) -> Iterator[Any]:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from eng_crew.dashboard.app import app

    with TestClient(app) as c:
        yield c


def test_the_dashboard_diagnose_button_starts_a_diagnosis_and_shows_it(
        client: Any, model: dict[str, Any], tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    project = client.post("/api/projects", json={
        "name": "proj", "project_path": str(root)}).json()
    project_id = (project.get("project") or project).get("id")
    ticket_id = tracker.add_backlog_item(
        "Add pagination", "d", str(root), "", project_id=project_id,
        acceptance_criteria="- 20 rows a page")
    tickets.move(ticket_id, tickets.READY, "tester")
    settle_failed(ticket_id, failed_run(ticket_id))

    def card() -> dict[str, Any]:
        queue = client.get(f"/api/projects/{project_id}/queue").json()
        return next(t for t in queue["tickets"] if t["id"] == ticket_id)

    assert card()["triageable"] is True and card()["diagnosis"] is None

    assert client.post(f"/api/tickets/{ticket_id}/triage").json()["started"]
    triage.wait(10)

    shown = card()
    assert shown["diagnosing"] is False
    assert shown["diagnosis"]["category"] == "real_bug"
    assert "fix the guard" in shown["diagnosis"]["next_step"]

    fresh = tracker.add_backlog_item("Nothing wrong", "d", str(root), "",
                                     project_id=project_id)
    refused = client.post(f"/api/tickets/{fresh}/triage")
    assert refused.status_code == 409
    assert "nothing to diagnose" in refused.json()["error"]
    assert client.post("/api/tickets/999999/triage").status_code == 404


def test_discord_triage_answers_at_once_then_reports_the_diagnosis(
        db: Path, model: dict[str, Any]) -> None:
    bot = pytest.importorskip("eng_crew.discord_bot")
    ticket_id = make_ticket()
    settle_failed(ticket_id, failed_run(ticket_id))
    model["box"]["text"] = (
        "CATEGORY: real_bug\nSUMMARY: @everyone the guard divides by zero.\n"
        "NEXT STEP: fix paginate().\n")

    started, message = bot.triage_start(ticket_id)
    assert started and f"#{ticket_id}" in message

    outcome = bot.triage_outcome(ticket_id)
    assert "Real bug" in outcome and "fix paginate()" in outcome
    assert "@everyone" not in outcome              # model text pings nobody

    started, message = bot.triage_start(make_ticket())
    assert not started and "nothing to diagnose" in message
