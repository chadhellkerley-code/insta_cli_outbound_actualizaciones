from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence


DM_CONTACT_METHOD_ROTATION = (
    "story_reply",
    "profile_message",
)

_rotation_index = 0


def _dedupe_supported_strategies(strategies: Sequence[str]) -> list[str]:
    supported = set(DM_CONTACT_METHOD_ROTATION)
    ordered: list[str] = []
    for strategy in strategies:
        normalized = str(strategy or "").strip()
        if normalized and normalized in supported and normalized not in ordered:
            ordered.append(normalized)
    return ordered


def _append_missing_fallback_strategies(strategies: Sequence[str]) -> list[str]:
    ordered = _dedupe_supported_strategies(strategies)
    for strategy in DM_CONTACT_METHOD_ROTATION:
        if strategy not in ordered:
            ordered.append(strategy)
    return ordered


def reset_dm_contact_method_rotation(index: int = 0) -> None:
    global _rotation_index
    try:
        normalized_index = int(index)
    except (TypeError, ValueError):
        normalized_index = 0
    _rotation_index = max(0, normalized_index)


def available_dm_contact_methods(
    *,
    has_active_story: bool = False,
    has_story_highlights: bool = False,
) -> list[str]:
    return list(DM_CONTACT_METHOD_ROTATION)


def next_rotating_dm_contact_methods(available_methods: Sequence[str]) -> tuple[list[str], int]:
    normalized_methods = _dedupe_supported_strategies(available_methods)
    if not normalized_methods:
        normalized_methods = list(DM_CONTACT_METHOD_ROTATION)

    if len(normalized_methods) <= 1:
        return normalized_methods, 0

    global _rotation_index
    rotation_offset = _rotation_index % len(normalized_methods)
    _rotation_index = (_rotation_index + 1) % len(normalized_methods)
    return (
        normalized_methods[rotation_offset:] + normalized_methods[:rotation_offset],
        rotation_offset,
    )


@dataclass(frozen=True)
class DmStrategyPlan:
    ordered: tuple[str, ...] = ()
    has_active_story: bool = False
    has_story_highlights: bool = False
    rotation_offset: int = 0
    probe_failed: bool = False

    @property
    def primary(self) -> str:
        ordered = self.ordered_strategies()
        return ordered[0] if ordered else ""

    @property
    def fallbacks(self) -> tuple[str, ...]:
        ordered = self.ordered_strategies()
        return tuple(ordered[1:])

    def ordered_strategies(self) -> list[str]:
        return _dedupe_supported_strategies(self.ordered)


def build_dm_strategy_plan(
    *,
    has_active_story: bool = False,
    has_story_highlights: bool = False,
) -> DmStrategyPlan:
    ordered_methods, rotation_offset = next_rotating_dm_contact_methods(
        available_dm_contact_methods(
            has_active_story=has_active_story,
            has_story_highlights=has_story_highlights,
        )
    )
    return DmStrategyPlan(
        ordered=tuple(_append_missing_fallback_strategies(ordered_methods)),
        has_active_story=has_active_story,
        has_story_highlights=has_story_highlights,
        rotation_offset=rotation_offset,
    )


def build_unknown_dm_strategy_plan() -> DmStrategyPlan:
    ordered_methods, rotation_offset = next_rotating_dm_contact_methods(DM_CONTACT_METHOD_ROTATION)
    return DmStrategyPlan(
        ordered=tuple(_append_missing_fallback_strategies(ordered_methods)),
        has_active_story=False,
        has_story_highlights=False,
        rotation_offset=rotation_offset,
        probe_failed=True,
    )
