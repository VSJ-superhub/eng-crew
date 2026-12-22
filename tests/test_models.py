"""The one model source: ids, prices, and the effort a Claude session runs at.

Each test below answers one acceptance criterion of "Upgrade Claude models to
5.5, one model source, correct prices, effort per tier":

1. ``test_claude_model_ids_live_only_in_the_model_module`` — one place.
2. ``test_stacks_use_the_current_claude_models`` /
   ``test_older_claude_ids_stay_selectable`` — the stacks moved.
3. ``test_price_tables_cover_every_claude_model_in_the_stacks`` /
   ``test_sonnet_5_price_is_corrected`` — correct prices.
4. ``test_unknown_model_is_charged_at_the_highest_known_price`` and the two
   tests after it — a call eng-crew cannot price is never free.
5. ``test_effort_by_tier`` and the three tests after it — effort per tier.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

import pytest

from eng_crew import models, stacks, usage
from eng_crew.providers import base as providers_base

ENG_CREW = Path(__file__).resolve().parents[1] / "eng_crew"

#: The literal shapes a Claude model id can take. A grep of eng_crew/ for these
#: must find only the module that defines them.
_MODEL_ID = re.compile(r"claude-(?:opus|sonnet|haiku)-\d")

#: Files whose text is scanned. Everything eng-crew ships that a human edits.
_TEXT_SUFFIXES = {".py", ".md", ".html", ".j2", ".css", ".js", ".yaml", ".yml",
                  ".json", ".toml", ".txt", ".env", ".example"}


def _text_files() -> list[Path]:
    return [
        p for p in ENG_CREW.rglob("*")
        if p.is_file()
        and p.suffix.lower() in _TEXT_SUFFIXES
        and "__pycache__" not in p.parts
    ]


# --- 1. One place -----------------------------------------------------------

def test_claude_model_ids_live_only_in_the_model_module() -> None:
    """Every Claude model id is written once, in eng_crew/models.py."""
    offenders: dict[str, list[str]] = {}
    for path in _text_files():
        if path.resolve() == (ENG_CREW / "models.py").resolve():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        hits = sorted({m.group(0) for m in _MODEL_ID.finditer(text)})
        if hits:
            offenders[str(path.relative_to(ENG_CREW))] = hits
    assert offenders == {}, (
        "Claude model ids must be defined only in eng_crew/models.py; found "
        f"literals in: {offenders}"
    )


def test_the_model_module_names_every_claude_model_eng_crew_uses() -> None:
    """The module is the source, not a shortcut — it holds the real ids."""
    assert models.OPUS == "claude-opus-5-6"
    assert models.SONNET == "claude-sonnet-5-6"
    assert models.HAIKU == "claude-haiku-5-5"
    assert set(models.CLAUDE_MODELS) >= {models.OPUS, models.SONNET, models.HAIKU}


# --- 2. The stacks moved to the current models ------------------------------

def _claude_models_in_stacks() -> set[str]:
    found: set[str] = set()
    for stack in stacks.STACKS.values():
        for role, cfg in stack.items():
            if isinstance(cfg, dict) and str(cfg.get("model", "")).startswith("claude-"):
                found.add(cfg["model"])
    return found


#: The current generation, written out rather than read from the module under
#: test — otherwise the assertion holds however stale the module's ids are.
CURRENT = {"claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5"}


def test_stacks_use_the_current_claude_models() -> None:
    """No stack still pins a superseded Claude generation."""
    used = _claude_models_in_stacks()
    assert used, "the stacks should still use Claude somewhere"
    assert used <= CURRENT, (
        f"stacks still pin superseded Claude ids: {sorted(used - CURRENT)}"
    )
    # The agentic builder is the strongest model in the family.
    assert stacks.STACKS["quality"]["single_agent"]["model"] == "claude-opus-5-6"


def test_older_claude_ids_stay_selectable() -> None:
    """Moving the defaults must not take the old models away."""
    for provider in ("anthropic", "claude_cli"):
        available = stacks.AVAILABLE_MODELS[provider]
        assert "claude-sonnet-5-6" in available, f"{provider} has no current Sonnet"
        assert "claude-opus-5-5" in available, f"{provider} lost claude-opus-5-5"
        assert "claude-sonnet-5-5" in available, f"{provider} lost claude-sonnet-5-5"
        assert "claude-sonnet-5" in available, f"{provider} lost claude-sonnet-5"
    anthropic_models = stacks.AVAILABLE_MODELS["anthropic"]
    assert "claude-opus-5-6" in anthropic_models
    assert "claude-opus-5" in anthropic_models
    assert "claude-haiku-5-5" in anthropic_models
    assert "claude-haiku-4-5-20251001" in anthropic_models


# --- 3. Correct prices ------------------------------------------------------

def test_price_tables_cover_every_claude_model_in_the_stacks() -> None:
    """Both tables price every model a stack can route to."""
    for model in _claude_models_in_stacks():
        assert models.price_of(model) is not None, f"{model} has no known price"
        assert model in usage._PRICING, f"{model} missing from usage._PRICING"
        assert model in providers_base.COST_RATES, f"{model} missing from COST_RATES"


@pytest.mark.parametrize(
    "model, want_input, want_output, want_cache_read",
    [
        ("claude-opus-5-6", 4.00, 20.00, 0.20),
        ("claude-sonnet-5-6", 2.00, 10.00, 0.10),
        ("claude-opus-5-5", 4.00, 20.00, 0.20),
        ("claude-sonnet-5-5", 2.00, 10.00, 0.10),
        ("claude-haiku-5-5", 0.10, 0.50, 0.01),
        ("claude-opus-5", 5.00, 25.00, 0.50),
        ("claude-sonnet-4-6", 3.00, 15.00, 0.30),
        ("claude-haiku-4-5", 1.00, 5.00, 0.10),
    ],
)
def test_published_claude_prices(
    model: str, want_input: float, want_output: float, want_cache_read: float,
) -> None:
    price = models.price_of(model)
    assert price is not None, f"{model} is not priced"
    assert price["input"] == want_input
    assert price["output"] == want_output
    assert price["cache_read"] == want_cache_read
    # The other table must agree about input and output.
    assert providers_base.COST_RATES[model] == (want_input, want_output)


def test_a_dated_snapshot_is_priced_as_its_own_generation() -> None:
    """A snapshot id must not pick up its predecessor's prices by prefix."""
    assert (models.price_of("claude-sonnet-5-5-20260401")
            == models.price_of("claude-sonnet-5-5"))
    assert (models.price_of("claude-haiku-4-5-20251001")
            == models.price_of("claude-haiku-4-5"))
    # The predecessor's $3/$15 must not leak in by prefix.
    snapshot = models.price_of("claude-sonnet-5-5-20260401")
    assert snapshot is not None
    assert snapshot["input"] == 2.00


def test_sonnet_5_price_is_corrected() -> None:
    """claude-sonnet-5 is $2/$10, not the $3/$15 it was recorded at."""
    price = models.price_of(models.SONNET_5)
    assert price is not None
    assert (price["input"], price["output"]) == (2.00, 10.00)
    assert providers_base.COST_RATES[models.SONNET_5] == (2.00, 10.00)
    assert usage._PRICING[models.SONNET_5]["input"] == 2.00
    assert usage._PRICING[models.SONNET_5]["output"] == 10.00


# --- 4. An unpriced model is never free -------------------------------------

def test_unknown_model_is_charged_at_the_highest_known_price(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A model with no price is priced at the dearest known one, loudly."""
    # The warning fires once per model per process; clear it so this test does
    # not depend on being the first to ask about this name.
    models._warned_unpriced.discard("some-model-nobody-priced")
    with caplog.at_level(logging.WARNING, logger="eng_crew.models"):
        price = models.price_for("some-model-nobody-priced")
    assert price == models.HIGHEST_PRICE
    assert price["input"] > 0 and price["output"] > 0
    assert any("some-model-nobody-priced" in r.getMessage()
               for r in caplog.records), "no warning named the unpriced model"


def test_unknown_model_cost_is_not_zero_in_either_table() -> None:
    """Both spend paths charge an unpriced call, so a budget still stops it."""
    cost = providers_base.calculate_cost("some-model-nobody-priced", 1_000_000, 1_000_000)
    assert cost == pytest.approx(
        models.HIGHEST_PRICE["input"] + models.HIGHEST_PRICE["output"]
    )
    record = usage.AgentUsage(
        agent="coder", model="some-model-nobody-priced",
        input_tokens=1_000_000, output_tokens=1_000_000,
    )
    assert record.cost_usd == pytest.approx(cost)


def test_a_ticket_budget_still_stops_an_unpriced_model() -> None:
    tracker = usage.UsageTracker()
    tracker.record("coder", "some-model-nobody-priced",
                   input_tokens=5_000_000, output_tokens=5_000_000)
    expected = 5 * (models.HIGHEST_PRICE["input"] + models.HIGHEST_PRICE["output"])
    assert tracker.total_cost_usd() == pytest.approx(expected)
    assert tracker.total_cost_usd() > 0
    assert tracker.is_over_budget(1.00)


# --- 5. Effort per ticket tier ---------------------------------------------

def test_effort_by_tier() -> None:
    assert models.effort_for("simple") == "low"
    assert models.effort_for("medium") == "medium"
    assert models.effort_for("complex") == "high"
    # No tier known yet: the middle, never nothing.
    assert models.effort_for(None) == models.DEFAULT_EFFORT
    assert models.DEFAULT_EFFORT in models.EFFORTS


def test_test_first_criteria_raise_effort_to_at_least_high() -> None:
    assert models.effort_for("simple", test_first=True) == "high"
    assert models.effort_for("medium", test_first=True) == "high"
    assert models.effort_for("complex", test_first=True) == "high"


def test_a_security_area_raises_effort_to_at_least_high() -> None:
    assert models.effort_for("simple", area="Security") == "high"
    assert models.effort_for("medium", area="auth") == "high"
    assert models.effort_for("medium", area="Website") == "medium"
    assert models.effort_for("simple", area="Website") == "low"


def test_raising_effort_never_lowers_it() -> None:
    """"At least high" must not pull a higher level down."""
    assert models.effort_for("complex", test_first=True, area="Security") == "high"
    assert models.at_least("xhigh", "high") == "xhigh"
    assert models.at_least("low", "high") == "high"


def test_the_cli_sends_an_effort_level_on_every_session() -> None:
    from eng_crew.providers.claude_cli import ClaudeCLIProvider

    provider = ClaudeCLIProvider()
    cmd = provider._build_cmd(models.SONNET, "hi", {"effort": "high"})
    assert "--effort" in cmd
    assert cmd[cmd.index("--effort") + 1] == "high"

    # A caller that names no effort still gets one — explicitly.
    default = provider._build_cmd(models.SONNET, "hi", {})
    assert "--effort" in default
    assert default[default.index("--effort") + 1] == models.DEFAULT_EFFORT

    # A level the CLI does not accept is not passed through.
    with pytest.raises(ValueError):
        provider._build_cmd(models.SONNET, "hi", {"effort": "turbo"})


def test_the_builder_sets_effort_from_the_tier_and_the_ticket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The single-agent tier is where a ticket's tier, criteria and area meet."""
    from eng_crew.agents import single_agent as sa

    seen: dict[str, Any] = {}

    def fake_call_llm(provider: str, model: str, prompt: str, **kwargs: Any) -> Any:
        seen.update(kwargs)
        return type("R", (), {"text": "done", "session_id": "", "cost_usd": 0.0})()

    monkeypatch.setattr(sa, "call_llm", fake_call_llm)
    monkeypatch.setattr(sa, "has_web_frontend", lambda _p: False)

    class _Settings:
        def get_agent_config(self, role: str) -> dict[str, str]:
            return {"provider": "claude_cli", "model": models.OPUS}

    # A partial state is enough here; the builder reads only these keys.
    agent: Any = sa.SingleAgentEngineer(_Settings())

    agent.run({"raw_task": "tidy a label", "project_path": ".", "run_id": 0,
               "complexity_tier": "simple"})
    assert seen["effort"] == "low"

    agent.run({"raw_task": "rebuild the queue", "project_path": ".", "run_id": 0,
               "complexity_tier": "complex"})
    assert seen["effort"] == "high"

    # Acceptance criteria mean test-first, which is at least high.
    agent.run({"raw_task": "tidy a label\n\nAcceptance criteria:\n- it is tidy",
               "project_path": ".", "run_id": 0, "complexity_tier": "simple"})
    assert seen["effort"] == "high"

    # So does a security area, with no criteria at all.
    agent.run({"raw_task": "tidy a label", "project_path": ".", "run_id": 0,
               "complexity_tier": "simple", "ticket_area": "Security"})
    assert seen["effort"] == "high"


# --- The API provider: effort, and a cost that is actually recorded ---------

class _Block:
    def __init__(self, type_: str, text: str = "") -> None:
        self.type = type_
        self.text = text


class _Usage:
    def __init__(self, input_tokens: int, output_tokens: int) -> None:
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens


class _Response:
    def __init__(self, content: list[_Block], usage: _Usage) -> None:
        self.content = content
        self.usage = usage


class _FakeAnthropic:
    """Records the request and answers with a thinking block before the text."""

    def __init__(self, response: _Response) -> None:
        self._response = response
        self.seen: dict[str, Any] = {}
        self.messages = self

    def create(self, **kwargs: Any) -> _Response:
        self.seen.update(kwargs)
        return self._response


def _provider(
    monkeypatch: pytest.MonkeyPatch, response: _Response,
) -> tuple[Any, _FakeAnthropic]:
    from eng_crew.providers import anthropic_api

    client = _FakeAnthropic(response)
    provider = anthropic_api.AnthropicProvider()
    monkeypatch.setattr(provider, "get_client", lambda: client)
    return provider, client


def test_the_api_provider_sends_an_effort_level(monkeypatch: pytest.MonkeyPatch) -> None:
    response = _Response([_Block("text", "hi")], _Usage(10, 5))
    provider, client = _provider(monkeypatch, response)

    provider.call(models.SONNET, "a prompt", effort="high")
    assert client.seen["output_config"] == {"effort": "high"}

    provider.call(models.SONNET, "a prompt")
    assert client.seen["output_config"] == {"effort": models.DEFAULT_EFFORT}

    with pytest.raises(ValueError):
        provider.call(models.SONNET, "a prompt", effort="turbo")


def test_the_api_provider_reads_text_past_a_thinking_block(monkeypatch: pytest.MonkeyPatch) -> None:
    """These models think by default, so content[0] is often not the answer."""
    response = _Response(
        [_Block("thinking"), _Block("text", "the answer"), _Block("text", " part two")],
        _Usage(10, 5),
    )
    provider, _ = _provider(monkeypatch, response)
    assert provider.call(models.SONNET, "a prompt").text == "the answer part two"


def test_the_api_providers_cost_is_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    """An API call used to report $0, so its spend never reached a budget."""
    response = _Response([_Block("text", "hi")], _Usage(1_000_000, 1_000_000))
    provider, _ = _provider(monkeypatch, response)

    result = provider.call(models.SONNET, "a prompt")
    price = models.price_of(models.SONNET)
    assert price is not None
    assert result.cost_usd == pytest.approx(price["input"] + price["output"])
    assert result.cost_usd > 0
