"""The one place a model id, its price, and a session's effort level are written.

Three things used to be spread across the codebase, and each one went stale on
its own schedule:

* **Model ids.** `stacks.py` pinned them, and so did `manager.py`, `discuss.py`,
  the review sandbox, the dashboard intake and `vision.py`. An upgrade touched
  six files and missed two. Now every module reads the constants below, so a
  grep of `eng_crew/` for a Claude id finds only this file.
* **Prices.** Two tables (`providers/base.py`, `usage.py`) disagreed, and a
  model neither of them knew was recorded as costing **$0** — which let a
  ticket spend past its budget without the budget ever noticing. Both tables
  are built from :data:`PRICES` here, and an unpriced call is charged at the
  dearest rate eng-crew knows (:func:`price_for`) rather than at nothing.
* **Effort.** Every Claude session now says how hard to think
  (:func:`effort_for`), chosen from the ticket's tier instead of left to the
  model's own default.

Prices are US dollars per million tokens, from Anthropic's published rates.
A previous generation stays priced and stays selectable: somebody pinned it on
purpose, and a run of it must still be charged correctly.
"""
from __future__ import annotations

import logging
import re

log = logging.getLogger(__name__)

# --- Model ids --------------------------------------------------------------
#: The current generation. These are what the stacks route to.
OPUS = "claude-opus-5-6"
SONNET = "claude-sonnet-5-6"
HAIKU = "claude-haiku-5-5"

#: Previous generations. Not defaults any more, but still selectable and still
#: priced — a pinned model must not be silently repriced or quietly dropped.
OPUS_5_5 = "claude-opus-5-5"
OPUS_5 = "claude-opus-5"
OPUS_4_7 = "claude-opus-4-7"
SONNET_5_5 = "claude-sonnet-5-5"
SONNET_5 = "claude-sonnet-5"
SONNET_4_6 = "claude-sonnet-4-6"
HAIKU_4_5 = "claude-haiku-4-5"
#: Some setups pin the dated Haiku 4.5 snapshot; it prices like the alias.
HAIKU_4_5_DATED = "claude-haiku-4-5-20251001"

#: Every Claude model eng-crew can route to, newest tier first.
CLAUDE_MODELS: tuple[str, ...] = (
    OPUS, SONNET, HAIKU,
    OPUS_5_5, OPUS_5, OPUS_4_7, SONNET_5_5, SONNET_5, SONNET_4_6,
    HAIKU_4_5, HAIKU_4_5_DATED,
)

#: The shape of a current Claude model id: ``claude-<family>-<major>[-<minor>]``
#: with an optional dated snapshot suffix. Old ids that put the version before
#: the family (``claude-3-7-sonnet-…``) do not match and have no version here.
_CLAUDE_ID = re.compile(
    r"^claude-(?P<family>[a-z]+)-(?P<major>\d+)"
    r"(?:-(?P<minor>\d{1,2}))?(?:-(?P<date>\d{8}))?$"
)


def version_of(model: str) -> tuple[str, tuple[int, int]] | None:
    """A Claude model's family and ``(major, minor)`` version, or ``None``.

    ``claude-opus-5-5`` is ``("opus", (5, 5))``, ``claude-opus-5`` is
    ``("opus", (5, 0))`` and a dated snapshot has the version of its alias.
    An id that is not a Claude id of this shape has no version.
    """
    match = _CLAUDE_ID.match(str(model or "").strip())
    if not match:
        return None
    return (
        match.group("family"),
        (int(match.group("major")), int(match.group("minor") or 0)),
    )


# --- Prices -----------------------------------------------------------------
#: USD per million tokens. ``cache_read`` and ``cache_write`` are the published
#: rates where Anthropic gives one, and otherwise the standard 0.1x / 1.25x of
#: input. A model that belongs to a stack belongs in here: see
#: :func:`price_for` for what happens to one that does not.
PRICES: dict[str, dict[str, float]] = {
    # Claude — Anthropic's published first-party API rates.
    OPUS:            {"input": 4.00,  "output": 20.00, "cache_read": 0.20,  "cache_write": 5.00},
    SONNET:          {"input": 2.00,  "output": 10.00, "cache_read": 0.10,  "cache_write": 2.50},
    HAIKU:           {"input": 0.10,  "output": 0.50,  "cache_read": 0.01,  "cache_write": 0.125},
    OPUS_5_5:        {"input": 4.00,  "output": 20.00, "cache_read": 0.20,  "cache_write": 5.00},
    OPUS_5:          {"input": 5.00,  "output": 25.00, "cache_read": 0.50,  "cache_write": 6.25},
    OPUS_4_7:        {"input": 5.00,  "output": 25.00, "cache_read": 0.50,  "cache_write": 6.25},
    SONNET_5_5:      {"input": 2.00,  "output": 10.00, "cache_read": 0.10,  "cache_write": 2.50},
    # Was recorded at $3/$15 — that is Sonnet 4.6's rate, not this model's.
    SONNET_5:        {"input": 2.00,  "output": 10.00, "cache_read": 0.20,  "cache_write": 2.50},
    SONNET_4_6:      {"input": 3.00,  "output": 15.00, "cache_read": 0.30,  "cache_write": 3.75},
    HAIKU_4_5:       {"input": 1.00,  "output": 5.00,  "cache_read": 0.10,  "cache_write": 1.25},

    # Gemini — Google's published standard text rates (checked 2026-12-10).
    # Claude's rates above are the authoritative part of this table; a
    # non-Claude rate is worth re-checking against the provider before it is
    # trusted for billing. gemini-2.0-flash was recorded here at $0.075/$0.30,
    # which is the *batch* rate, not the standard one.
    "gemini-2.0-flash": {"input": 0.15, "output": 0.60,
                         "cache_read": 0.0375, "cache_write": 0.1875},
    "gemini-2.5-flash": {"input": 0.30, "output": 2.50,
                         "cache_read": 0.075, "cache_write": 0.375},

    # Run on the developer's own machine, or on OpenRouter's free tier: no API
    # charge at all. Priced explicitly at zero so they are *known* to be free
    # rather than falling to the unpriced-model rate below.
    "qwen2.5-coder:32b": {"input": 0.0, "output": 0.0, "cache_read": 0.0, "cache_write": 0.0},
    "qwen2.5-coder:7b":  {"input": 0.0, "output": 0.0, "cache_read": 0.0, "cache_write": 0.0},
    "llama3.2":          {"input": 0.0, "output": 0.0, "cache_read": 0.0, "cache_write": 0.0},
}

#: Some setups pin the dated Haiku 4.5 snapshot. It is the same model, so it
#: shares the alias's entry rather than a copy that could be edited apart.
PRICES[HAIKU_4_5_DATED] = PRICES[HAIKU_4_5]

# Not priced here, and so charged at HIGHEST_PRICE with a warning: the
# `deepseek` stack's models. Their published rates could not be confirmed —
# DeepSeek retired the `deepseek-chat`/`deepseek-reasoner` ids — and a figure
# invented here would under-charge or over-charge silently, which is the bug
# this table exists to stop. Over-charging loudly is the safe failure.

#: Suffix OpenRouter puts on a model served at no charge.
_FREE_SUFFIX = ":free"
_FREE_PRICE: dict[str, float] = {
    "input": 0.0, "output": 0.0, "cache_read": 0.0, "cache_write": 0.0,
}

#: What a call eng-crew cannot price is charged at: the dearest rate it knows.
#: Overcharging an unknown model makes a ticket's budget stop a run early,
#: which someone notices and can raise. Charging it $0 — what used to happen —
#: makes the budget miss the spend entirely, which nobody notices until the
#: bill arrives.
HIGHEST_PRICE: dict[str, float] = max(
    PRICES.values(), key=lambda p: (p["output"], p["input"])
)

#: Models already warned about, so an unpriced model costs one log line per
#: process rather than one per cost calculation.
_warned_unpriced: set[str] = set()


def price_of(model: str) -> dict[str, float] | None:
    """The published price for a model, or ``None`` if eng-crew has none.

    An exact id wins. Failing that a dated snapshot (``claude-haiku-4-5-2025…``)
    resolves to the alias it is a snapshot of, and an OpenRouter free-tier model
    resolves to free. Nothing else matches: a guess at a price is how
    ``claude-sonnet-5`` came to be billed at Sonnet 4.6's rate.
    """
    name = str(model or "").strip()
    if not name:
        return None
    if name in PRICES:
        return PRICES[name]
    if name.endswith(_FREE_SUFFIX):
        return _FREE_PRICE
    # A dated snapshot of a model we do price. The *longest* matching id wins,
    # because one generation's id is a prefix of the next one's — matching on
    # whichever came first in the table is how a model gets its predecessor's
    # prices.
    candidates = [
        known for known in PRICES
        if known.startswith("claude-") and name.startswith(known + "-")
    ]
    if candidates:
        return PRICES[max(candidates, key=len)]
    return None


def price_for(model: str) -> dict[str, float]:
    """The price to charge a call at — never nothing.

    A model with no known price is logged as a warning and charged at
    :data:`HIGHEST_PRICE`, so a ticket's budget still sees the spend and still
    stops the run. The alternative, recording the call at $0, means the budget
    silently stops working.
    """
    price = price_of(model)
    if price is not None:
        return price
    name = str(model or "(unnamed)")
    if name not in _warned_unpriced:
        _warned_unpriced.add(name)
        log.warning(
            "no price is known for model %r — charging it at the highest known "
            "rate ($%.2f/$%.2f per Mtok) so budgets still stop spend. Add it to "
            "eng_crew.models.PRICES.",
            name, HIGHEST_PRICE["input"], HIGHEST_PRICE["output"],
        )
    return HIGHEST_PRICE


# --- Effort -----------------------------------------------------------------
#: The levels the Claude CLI accepts for ``--effort``, cheapest first.
EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")

#: What a session runs at when the caller knows no tier. Named rather than left
#: out: the model's own default differs between models, so leaving `--effort`
#: off makes a build's depth depend on which model it happened to resolve to.
DEFAULT_EFFORT = "medium"

#: How hard to think per complexity tier (eng_crew.agents.complexity_classifier).
TIER_EFFORT: dict[str, str] = {
    "simple": "low",
    "medium": "medium",
    "complex": "high",
}

#: The floor for work that cannot afford a shallow pass: a ticket with
#: acceptance criteria (test-first — write failing tests, then implement), and
#: anything in a security area.
CAREFUL_EFFORT = "high"

#: Area labels that mean the work is security-sensitive. Matched on whole words
#: so "Authoring" is not "auth" and "Secretary" is not "secret".
_SECURITY_AREA = re.compile(
    r"\b(security|secure|auth|authn|authz|authentication|authorisation|"
    r"authorization|crypto|cryptography|secret|secrets|credential|credentials|"
    r"permission|permissions|privacy)\b",
    re.IGNORECASE,
)


def is_security_area(area: str | None) -> bool:
    """Whether a ticket's area name marks the work as security-sensitive."""
    return bool(area) and bool(_SECURITY_AREA.search(str(area)))


def at_least(level: str, floor: str) -> str:
    """``level``, raised to ``floor`` if it sits below it. Never lowered."""
    try:
        return level if EFFORTS.index(level) >= EFFORTS.index(floor) else floor
    except ValueError:
        return floor


def effort_for(
    tier: str | None = None,
    *,
    test_first: bool = False,
    area: str | None = None,
) -> str:
    """The effort level a Claude session should run at.

    The ticket's complexity tier sets it — simple work does not repay deep
    thinking, and complex work does. Two things then raise it, never lower it:
    acceptance criteria, because the run has to write failing tests before it
    implements and a shallow pass writes tests that prove nothing; and a
    security area, where being wrong is expensive in a way a cheap pass does
    not save.
    """
    level = TIER_EFFORT.get(str(tier or "").strip().lower(), DEFAULT_EFFORT)
    if test_first or is_security_area(area):
        level = at_least(level, CAREFUL_EFFORT)
    return level
