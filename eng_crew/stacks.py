"""Named LLM stack presets for the eng-crew pipeline."""
from __future__ import annotations

import os
from typing import Any

from . import models

_CLI_PROVIDERS = frozenset({"claude_cli", "gemini_cli"})

STACKS: dict[str, dict[str, Any]] = {
    "quality": {
        "description": "Max quality - Claude 5.5 family (Opus on the agentic path)",
        "orchestrator":    {"provider": "anthropic",  "model": models.SONNET},
        "architect":       {"provider": "anthropic",  "model": models.SONNET},
        "coder":           {"provider": "anthropic",  "model": models.SONNET},
        "reviewer":        {"provider": "anthropic",  "model": models.SONNET},
        "ticket_reviewer":  {"provider": "anthropic",  "model": models.SONNET},
        "executor":        {"provider": "claude_cli", "model": models.SONNET},
        "simple_executor": {"provider": "claude_cli", "model": models.HAIKU},
        "single_agent":    {"provider": "claude_cli", "model": models.OPUS},
    },
    "fast": {
        "description": "Speed-optimised - Gemini Flash everywhere",
        "orchestrator":    {"provider": "gemini",     "model": "gemini-2.0-flash"},
        "architect":       {"provider": "gemini",     "model": "gemini-2.0-flash"},
        "coder":           {"provider": "gemini",     "model": "gemini-2.0-flash"},
        "reviewer":        {"provider": "gemini",     "model": "gemini-2.0-flash"},
        "ticket_reviewer":  {"provider": "gemini",     "model": "gemini-2.0-flash"},
        "executor":        {"provider": "gemini_cli", "model": "gemini-2.0-flash"},
        "simple_executor": {"provider": "gemini_cli", "model": "gemini-2.0-flash"},
        "single_agent":    {"provider": "gemini_cli", "model": "gemini-2.0-flash"},
    },
    "local": {
        "description": "Local-first - Ollama coders, Gemini for planning",
        "orchestrator":    {"provider": "gemini",     "model": "gemini-2.0-flash"},
        "architect":       {"provider": "gemini",     "model": "gemini-2.0-flash"},
        "coder":           {"provider": "ollama",     "model": "qwen2.5-coder:32b"},
        "reviewer":        {"provider": "gemini",     "model": "gemini-2.0-flash"},
        "ticket_reviewer":  {"provider": "gemini",     "model": "gemini-2.0-flash"},
        "executor":        {"provider": "claude_cli", "model": models.HAIKU},
        "simple_executor": {"provider": "claude_cli", "model": models.HAIKU},
        "single_agent":    {"provider": "claude_cli", "model": models.SONNET},
    },
    "deepseek": {
        "description": "DeepSeek R1 reasoning for all tasks",
        "orchestrator":    {"provider": "deepseek",   "model": "deepseek-chat"},
        "architect":       {"provider": "deepseek",   "model": "deepseek-chat"},
        "coder":           {"provider": "deepseek",   "model": "deepseek-reasoner"},
        "reviewer":        {"provider": "deepseek",   "model": "deepseek-chat"},
        "ticket_reviewer":  {"provider": "deepseek",   "model": "deepseek-chat"},
        "executor":        {"provider": "claude_cli", "model": models.HAIKU},
        "simple_executor": {"provider": "claude_cli", "model": models.HAIKU},
        "single_agent":    {"provider": "claude_cli", "model": models.SONNET},
    },
    "free": {
        "description": "Zero API cost - OpenRouter free-tier models",
        "orchestrator":    {"provider": "openrouter", "model": "google/gemma-2-9b-it:free"},
        "architect":       {"provider": "openrouter", "model": "google/gemma-2-9b-it:free"},
        "coder":           {"provider": "openrouter", "model": "qwen/qwen3-coder:free"},
        "reviewer":        {"provider": "openrouter", "model": "google/gemma-2-9b-it:free"},
        "ticket_reviewer":  {"provider": "openrouter", "model": "google/gemma-2-9b-it:free"},
        "executor":        {"provider": "claude_cli", "model": models.HAIKU},
        "simple_executor": {"provider": "claude_cli", "model": models.HAIKU},
        "single_agent":    {"provider": "claude_cli", "model": models.SONNET},
    },
}


# Downgrade map: (provider, model) -> cheaper model for medium-complexity subtasks.
# Stack-agnostic — applies whenever a resolved (provider, model) pair appears.
#
# NOTE (tier routing, updated): with the single-agent middle tier, "medium" tasks
# now short-circuit to `single_execute` (one capable CLI call) and no longer run
# the specialist coder — only "complex" tasks take the full pipeline that reaches
# the coder. This downgrade therefore no longer fires on the coder path in normal
# routing; it is retained as a defensive no-op for any caller that still passes a
# "medium" tier to a coder-model pair. The single-agent tier is the cheaper win.
_MEDIUM_DOWNGRADE: dict[tuple[str, str], str] = {
    ("deepseek",   "deepseek-reasoner"):   "deepseek-chat",
    ("gemini",     "gemini-2.5-pro"):      "gemini-2.0-flash",
    ("anthropic",  models.SONNET):         models.HAIKU,
    ("anthropic",  models.SONNET_5_5):     models.HAIKU,
    ("anthropic",  models.SONNET_4_6):     models.HAIKU_4_5_DATED,
    ("anthropic",  models.SONNET_5):       models.HAIKU_4_5_DATED,
}


def downgrade_for_tier(provider: str, model: str, tier: str) -> str:
    """Return a cheaper model for medium-complexity subtasks, unchanged otherwise."""
    if tier != "medium":
        return model
    return _MEDIUM_DOWNGRADE.get((provider, model), model)


AVAILABLE_MODELS: dict[str, list[str]] = {
    "anthropic":   [models.OPUS, models.SONNET, models.HAIKU,
                    models.OPUS_5_5, models.OPUS_5, models.OPUS_4_7,
                    models.SONNET_5_5, models.SONNET_5, models.SONNET_4_6,
                    models.HAIKU_4_5_DATED],
    "gemini":      ["gemini-2.5-flash", "gemini-2.0-flash", "gemini-1.5-pro"],
    "openrouter":  ["openai/gpt-4o", "anthropic/claude-3.5-sonnet", "qwen/qwen3-coder:free"],
    "deepseek":    ["deepseek-chat", "deepseek-reasoner"],
    "ollama":      ["qwen2.5-coder:32b", "qwen2.5-coder:7b", "llama3.2"],
    "claude_cli":  [models.OPUS, models.SONNET, models.HAIKU,
                    models.OPUS_5_5, models.OPUS_5, models.SONNET_5_5,
                    models.SONNET_5, models.SONNET_4_6, models.HAIKU_4_5_DATED],
    "gemini_cli":  ["gemini-2.5-flash", "gemini-2.0-flash"],
}

_active_stack: str = os.environ.get("ENG_CREW_STACK", "quality")
_custom_overrides: dict[str, Any] = {}


def get_active_stack_name() -> str:
    return _active_stack


def get_active_stack() -> str:
    return _active_stack


def get_stack_config(name: str | None = None) -> dict[str, Any]:
    key = name or _active_stack
    return STACKS.get(key, STACKS["quality"])


def get_custom_overrides() -> dict[str, Any]:
    return dict(_custom_overrides)


def set_custom_overrides(overrides: dict[str, Any]) -> None:
    global _custom_overrides
    _custom_overrides = dict(overrides)


def set_active_stack(name: str) -> None:
    global _active_stack
    if name in STACKS:
        _active_stack = name
        os.environ["ENG_CREW_STACK"] = name


def apply_stack(name: str) -> None:
    set_active_stack(name)
