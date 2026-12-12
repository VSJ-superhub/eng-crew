"""Calibrate the model stack against what the provider offers now.

``eng-crew calibrate models`` lists the models Anthropic's Models API offers,
marks the ones the active stack routes to, and reports any that is newer than
the stack's own — so a new generation is noticed instead of discovered months
later. It is read-only: it never changes the stack, the overrides or a .env.

The stack's model ids come from :mod:`eng_crew.stacks` and per-role settings,
which take them from :mod:`eng_crew.models`; a model's version is read by
:func:`eng_crew.models.version_of`. There is no second list of ids here.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import models, stacks
from .config import Settings, load_settings

__all__ = [
    "CalibrateError", "OfferedModel", "ModelReport",
    "calibrate_models", "load_settings", "stack_models",
]

#: The provider whose model list is read, and the stack providers that run its
#: models — the Claude CLI routes to the same Anthropic model ids.
PROVIDER = "anthropic"
_PROVIDER_FAMILY = frozenset({"anthropic", "claude_cli"})


class CalibrateError(RuntimeError):
    """The provider's model list could not be read. The message says why."""


@dataclass
class OfferedModel:
    id: str
    display_name: str = ""
    created_at: datetime | None = None
    #: The active stack's roles that route to this model; empty if none does.
    roles: list[str] = field(default_factory=list)
    #: Newer than the models the active stack uses.
    is_newer: bool = False

    @property
    def in_use(self) -> bool:
        return bool(self.roles)


@dataclass
class ModelReport:
    provider: str
    stack: str
    offered: list[OfferedModel]
    #: Model ids the stack uses that the provider did not list.
    not_offered: list[str]

    @property
    def newer(self) -> list[OfferedModel]:
        return [m for m in self.offered if m.is_newer]


def stack_models(settings: Settings) -> dict[str, list[str]]:
    """The provider's models the active stack uses, each with its roles.

    Each role is resolved the way a run resolves it (``get_agent_config``), so
    a per-role override in the environment counts as what the stack uses.
    """
    used: dict[str, list[str]] = {}
    for role, cfg in stacks.get_stack_config(settings.stack).items():
        if not isinstance(cfg, dict):
            continue
        resolved = settings.get_agent_config(role)
        if resolved.get("provider") in _PROVIDER_FAMILY:
            used.setdefault(str(resolved["model"]), []).append(role)
    return used


def _anthropic_client(api_key: str) -> Any:
    try:
        import anthropic
    except ImportError as exc:  # pragma: no cover - a declared dependency
        raise CalibrateError(f"the anthropic package is not installed ({exc})") from exc
    return anthropic.Anthropic(api_key=api_key)


def _list_offered(settings: Settings) -> list[OfferedModel]:
    api_key = settings.anthropic_api_key or os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key:
        raise CalibrateError(
            "Could not list models from Anthropic: ANTHROPIC_API_KEY is not set. "
            "Set it in your .env or environment and try again."
        )
    try:
        page = _anthropic_client(api_key).models.list(limit=1000)
        return [
            OfferedModel(
                id=str(item.id),
                display_name=str(getattr(item, "display_name", "") or ""),
                created_at=getattr(item, "created_at", None),
            )
            for item in page
        ]
    except CalibrateError:
        raise
    except Exception as exc:  # noqa: BLE001 — every provider failure is reported
        detail = str(exc).strip() or type(exc).__name__
        raise CalibrateError(f"Could not list models from Anthropic: {detail}") from exc


def _mark_newer(offered: list[OfferedModel], used: dict[str, list[str]]) -> None:
    """Flag each offered model that is newer than the stack's models.

    A model is compared with the stack's newest model of the same family
    (Opus with Opus), or with the stack's newest model overall when the stack
    uses none of that family. A model with no readable version falls back to
    its release date against the stack models the provider listed.
    """
    family_best: dict[str, tuple[int, int]] = {}
    for model_id in used:
        parsed = models.version_of(model_id)
        if parsed:
            family, version = parsed
            family_best[family] = max(version, family_best.get(family, version))
    overall_best = max(family_best.values(), default=None)
    released = [m.created_at for m in offered if m.in_use and m.created_at]
    latest_release = max(released, default=None)

    for model in offered:
        if model.in_use:
            continue
        parsed = models.version_of(model.id)
        if parsed:
            family, version = parsed
            baseline = family_best.get(family, overall_best)
            model.is_newer = baseline is not None and version > baseline
        elif model.created_at and latest_release:
            try:
                model.is_newer = model.created_at > latest_release
            except TypeError:  # naive vs aware dates: not comparable, not newer
                model.is_newer = False


def calibrate_models(settings: Settings) -> ModelReport:
    """List the provider's models against the active stack. Changes nothing.

    Raises :class:`CalibrateError` with a readable message when the provider's
    list cannot be read.
    """
    used = stack_models(settings)
    offered = _list_offered(settings)
    for model in offered:
        model.roles = list(used.get(model.id, []))
    _mark_newer(offered, used)
    listed = {m.id for m in offered}
    return ModelReport(
        provider=PROVIDER,
        stack=settings.stack,
        offered=offered,
        not_offered=sorted(m for m in used if m not in listed),
    )
