"""`eng-crew calibrate models` — what the provider offers against the active stack.

Each test answers one acceptance criterion of "Calibrate 1/4: detect models
newer than the active stack":

1. ``test_lists_provider_models_and_marks_the_ones_the_stack_uses``
2. ``test_reports_every_newer_model`` / ``test_says_when_no_model_is_newer``
3. ``test_stack_models_come_from_the_model_source``
4. ``test_provider_error_is_a_clear_message_and_nonzero_exit``
5. ``test_never_changes_the_stack_or_env``
6. The three cases the criterion names are the newer / no-newer / error tests.

No test reaches the network: the Anthropic client is replaced by a fake.
"""
from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from eng_crew import models, stacks

#: The quality stack routes to exactly these, per eng_crew/stacks.py.
QUALITY = {models.OPUS, models.SONNET, models.HAIKU}

NEWER_OPUS = "claude-opus-6"
NEWER_HAIKU = "claude-haiku-6-1-20270101"
OLDER = models.SONNET_4_6


def _model(model_id: str, year: int = 2026) -> SimpleNamespace:
    return SimpleNamespace(
        id=model_id, display_name=model_id,
        created_at=datetime(year, 1, 1, tzinfo=UTC),
    )


class _FakeClient:
    def __init__(self, ids: list[str] | None = None, error: Exception | None = None):
        self._ids = ids or []
        self._error = error
        self.models = self

    def list(self, **kwargs: Any) -> list[SimpleNamespace]:
        if self._error is not None:
            raise self._error
        return [_model(i) for i in self._ids]


@pytest.fixture
def env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A .env selecting the quality stack, with no per-role model overrides."""
    for key in list(os.environ):
        if key.startswith("ENG_CREW_") and key.endswith(("_MODEL", "_PROVIDER")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("ENG_CREW_STACK", raising=False)
    path = tmp_path / ".env"
    path.write_text("ENG_CREW_STACK=quality\nANTHROPIC_API_KEY=sk-test\n",
                    encoding="utf-8")
    return path


def _offer(monkeypatch: pytest.MonkeyPatch, client: _FakeClient) -> None:
    from eng_crew import calibrate

    monkeypatch.setattr(calibrate, "_anthropic_client", lambda api_key: client)


def _invoke(env_file: Path) -> Any:
    from eng_crew.cli import app

    return CliRunner().invoke(app, ["calibrate", "models", "--env", str(env_file)])


def _line_for(output: str, model_id: str) -> str:
    lines = [ln for ln in output.splitlines() if model_id in ln.split()]
    assert lines, f"{model_id} is not listed:\n{output}"
    return lines[0]


# --- 1. Lists the provider's models, marks the stack's ----------------------

def test_lists_provider_models_and_marks_the_ones_the_stack_uses(
    env_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _offer(monkeypatch, _FakeClient(sorted(QUALITY) + [OLDER, NEWER_OPUS]))

    result = _invoke(env_file)

    assert result.exit_code == 0, result.output
    for model_id in QUALITY:
        assert "in use" in _line_for(result.output, model_id)
    assert "in use" not in _line_for(result.output, OLDER)
    assert "in use" not in _line_for(result.output, NEWER_OPUS)


# --- 2. Reports newer models, or that none is newer --------------------------

def test_reports_every_newer_model(
    env_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from eng_crew import calibrate

    offered = sorted(QUALITY) + [OLDER, NEWER_OPUS, NEWER_HAIKU]
    _offer(monkeypatch, _FakeClient(offered))

    result = _invoke(env_file)

    assert result.exit_code == 0, result.output
    assert "newer" in _line_for(result.output, NEWER_OPUS).lower()
    assert "newer" in _line_for(result.output, NEWER_HAIKU).lower()
    assert "newer" not in _line_for(result.output, OLDER).lower()
    assert "no model is newer" not in result.output.lower()

    report = calibrate.calibrate_models(calibrate.load_settings(env_file))
    assert sorted(m.id for m in report.newer) == sorted([NEWER_OPUS, NEWER_HAIKU])


def test_says_when_no_model_is_newer(
    env_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from eng_crew import calibrate

    # A dated snapshot of a stack model is the same model, not a newer one.
    _offer(monkeypatch, _FakeClient(sorted(QUALITY) + [OLDER, models.HAIKU + "-20261001"]))

    result = _invoke(env_file)

    assert result.exit_code == 0, result.output
    assert "no model is newer" in result.output.lower()
    assert calibrate.calibrate_models(calibrate.load_settings(env_file)).newer == []


# --- 3. Model ids come from the one model source ----------------------------

def test_stack_models_come_from_the_model_source(env_file: Path) -> None:
    from eng_crew import calibrate

    settings = calibrate.load_settings(env_file)
    in_use = calibrate.stack_models(settings)

    assert set(in_use) == QUALITY
    assert in_use[models.OPUS] == ["single_agent"]
    # Versions are read by the model module, not by a second parser or list.
    assert vars(calibrate)["models"] is models
    assert models.version_of(models.OPUS) == ("opus", (5, 5))
    assert models.version_of(models.HAIKU_4_5_DATED) == ("haiku", (4, 5))
    assert models.version_of("gemini-2.0-flash") is None


# --- 4. A provider error is a message and an exit code ----------------------

def test_provider_error_is_a_clear_message_and_nonzero_exit(
    env_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _offer(monkeypatch, _FakeClient(error=RuntimeError("401 invalid x-api-key")))

    result = _invoke(env_file)

    assert result.exit_code != 0
    assert isinstance(result.exception, SystemExit)
    assert "Traceback" not in result.output
    assert "could not list" in result.output.lower()
    assert "401 invalid x-api-key" in result.output


def test_missing_api_key_is_a_clear_message(
    tmp_path: Path, env_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    env_file.write_text("ENG_CREW_STACK=quality\n", encoding="utf-8")
    _offer(monkeypatch, _FakeClient(sorted(QUALITY)))

    result = _invoke(env_file)

    assert result.exit_code != 0
    assert isinstance(result.exception, SystemExit)
    assert "ANTHROPIC_API_KEY" in result.output


# --- 5. Read-only -----------------------------------------------------------

def test_never_changes_the_stack_or_env(
    env_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _offer(monkeypatch, _FakeClient(sorted(QUALITY) + [NEWER_OPUS]))
    before_env = env_file.read_bytes()
    before_stack = stacks.get_active_stack()
    before_quality = {role: dict(cfg) for role, cfg in stacks.STACKS["quality"].items()
                      if isinstance(cfg, dict)}
    before_overrides = stacks.get_custom_overrides()
    before_environ = os.environ.get("ENG_CREW_STACK")

    result = _invoke(env_file)

    assert result.exit_code == 0, result.output
    assert env_file.read_bytes() == before_env
    assert stacks.get_active_stack() == before_stack
    assert {role: dict(cfg) for role, cfg in stacks.STACKS["quality"].items()
            if isinstance(cfg, dict)} == before_quality
    assert stacks.get_custom_overrides() == before_overrides
    assert os.environ.get("ENG_CREW_STACK") == before_environ
