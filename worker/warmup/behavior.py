"""Probabilistic warmup behavior engine primitives."""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from .. import database


ACTION_VIEW_REELS = "view_reels"
ACTION_SCROLL_FEED = "scroll_feed"
ACTION_OPEN_PROFILE = "open_profile"
ACTION_VIEW_PROFILE_POSTS = "view_profile_posts"
ACTION_LIKE = "like"
ACTION_FOLLOW = "follow"
ACTION_VIEW_STORIES = "view_stories"
ACTION_COMMENT = "comment"
ACTION_IDLE = "idle"
ACTION_FINISH = "finish"


@dataclass(frozen=True)
class BehaviorEngineConfig:
    enabled: bool
    use_leads: bool
    max_profiles_per_account: int
    probabilities: Dict[str, float]
    min_seconds_between_actions: int
    max_seconds_between_actions: int
    min_seconds_viewing_reels: int
    max_seconds_viewing_reels: int
    min_seconds_in_profile: int
    max_seconds_in_profile: int
    max_comments_per_account: int
    max_follows_per_account: int
    max_likes_per_account: int
    comment_enabled: bool
    comment_templates: Tuple[str, ...]
    openai_comments_enabled: bool = False

    @classmethod
    def from_dict(cls, values: Dict[str, Any]) -> "BehaviorEngineConfig":
        source = dict(database.DEFAULT_WARMUP_BEHAVIOR_ENGINE_SETTINGS)
        source.update(values or {})
        return cls(
            enabled=bool(source.get("enabled")),
            use_leads=bool(source.get("use_leads")),
            max_profiles_per_account=max(0, int(source.get("max_profiles_per_account") or 0)),
            probabilities={
                ACTION_VIEW_REELS: max(0.0, float(source.get("probability_view_reels") or 0)),
                ACTION_SCROLL_FEED: max(0.0, float(source.get("probability_scroll_feed") or 0)),
                ACTION_OPEN_PROFILE: max(0.0, float(source.get("probability_open_profile") or 0)),
                ACTION_VIEW_PROFILE_POSTS: max(
                    0.0,
                    float(source.get("probability_view_profile_posts") or 0),
                ),
                ACTION_LIKE: max(0.0, float(source.get("probability_like") or 0)),
                ACTION_FOLLOW: max(0.0, float(source.get("probability_follow") or 0)),
                ACTION_VIEW_STORIES: max(0.0, float(source.get("probability_view_stories") or 0)),
                ACTION_COMMENT: max(0.0, float(source.get("probability_comment") or 0)),
                ACTION_IDLE: max(0.0, float(source.get("probability_idle") or 0)),
            },
            min_seconds_between_actions=max(0, int(source.get("min_seconds_between_actions") or 0)),
            max_seconds_between_actions=max(0, int(source.get("max_seconds_between_actions") or 0)),
            min_seconds_viewing_reels=max(1, int(source.get("min_seconds_viewing_reels") or 1)),
            max_seconds_viewing_reels=max(1, int(source.get("max_seconds_viewing_reels") or 1)),
            min_seconds_in_profile=max(1, int(source.get("min_seconds_in_profile") or 1)),
            max_seconds_in_profile=max(1, int(source.get("max_seconds_in_profile") or 1)),
            max_comments_per_account=max(0, int(source.get("max_comments_per_account") or 0)),
            max_follows_per_account=max(0, int(source.get("max_follows_per_account") or 0)),
            max_likes_per_account=max(0, int(source.get("max_likes_per_account") or 0)),
            comment_enabled=bool(source.get("comment_enabled")),
            comment_templates=tuple(str(item).strip() for item in source.get("comment_templates") or () if str(item).strip()),
            openai_comments_enabled=bool(source.get("openai_comments_enabled")),
        )

    def random_delay(self) -> float:
        low = min(self.min_seconds_between_actions, self.max_seconds_between_actions)
        high = max(self.min_seconds_between_actions, self.max_seconds_between_actions)
        return random.uniform(float(low), float(high))

    def random_reel_watch_seconds(self) -> float:
        low = min(self.min_seconds_viewing_reels, self.max_seconds_viewing_reels)
        high = max(self.min_seconds_viewing_reels, self.max_seconds_viewing_reels)
        return random.uniform(float(low), float(high))

    def random_profile_seconds(self) -> float:
        low = min(self.min_seconds_in_profile, self.max_seconds_in_profile)
        high = max(self.min_seconds_in_profile, self.max_seconds_in_profile)
        return random.uniform(float(low), float(high))


@dataclass(frozen=True)
class WarmUpConfig:
    duration_seconds: int
    failure_threshold: int
    behavior: BehaviorEngineConfig

    @classmethod
    def from_dict(cls, values: Dict[str, Any]) -> "WarmUpConfig":
        behavior_values = values.get("behavior_engine") or {}
        return cls(
            duration_seconds=max(1, int(values.get("duration_minutes") or 1) * 60),
            failure_threshold=max(1, int(values.get("failure_threshold") or 1)),
            behavior=BehaviorEngineConfig.from_dict(behavior_values),
        )


@dataclass
class SessionState:
    account_id: str
    account_username: str
    started_at: float
    finish_at: float
    likes_done: int = 0
    follows_done: int = 0
    comments_done: int = 0
    profiles_visited: Set[str] = field(default_factory=set)
    reels_viewed: int = 0
    feed_scrolls: int = 0
    stories_viewed: int = 0
    failures: int = 0
    current_profile_username: str = ""
    last_action: str = ""
    repeated_last_action_count: int = 0
    recent_failed_actions: List[str] = field(default_factory=list)
    logged_limits: Set[str] = field(default_factory=set)
    final_status: str = "completed"
    final_reason: str = ""

    def seconds_remaining(self, now: float) -> float:
        return max(0.0, self.finish_at - now)

    def mark_action(self, action: str) -> None:
        if action == self.last_action:
            self.repeated_last_action_count += 1
        else:
            self.last_action = action
            self.repeated_last_action_count = 1


class ActionSelector:
    def __init__(self, config: BehaviorEngineConfig) -> None:
        self._config = config

    def select_next_action(self, state: SessionState, now: float) -> Tuple[str, str]:
        if state.seconds_remaining(now) <= 2.0:
            return ACTION_FINISH, "sin tiempo restante"

        candidates = self._available_actions(state)
        if not candidates:
            return ACTION_FINISH, "sin acciones disponibles"

        if state.seconds_remaining(now) < 12.0 and len(candidates) > 1:
            candidates = [(action, weight) for action, weight in candidates if action in {ACTION_IDLE, ACTION_SCROLL_FEED}]
            if not candidates:
                return ACTION_FINISH, "ventana final de la sesion"

        total_weight = sum(weight for _, weight in candidates)
        if total_weight <= 0:
            return ACTION_IDLE, "sin pesos positivos, pausa fallback"

        selected = random.uniform(0.0, total_weight)
        cursor = 0.0
        for action, weight in candidates:
            cursor += weight
            if selected <= cursor:
                return action, "seleccion probabilistica"

        return candidates[-1][0], "seleccion probabilistica"

    def _available_actions(self, state: SessionState) -> List[Tuple[str, float]]:
        actions: List[Tuple[str, float]] = []
        for action, weight in self._config.probabilities.items():
            if weight <= 0:
                continue
            skip_reason = self.skip_reason(action, state)
            if skip_reason:
                continue
            adjusted_weight = weight
            if action == state.last_action:
                adjusted_weight *= 0.35
                if state.repeated_last_action_count >= 2:
                    adjusted_weight *= 0.2
            if action in state.recent_failed_actions[-3:]:
                adjusted_weight *= 0.35
            actions.append((action, adjusted_weight))
        return actions

    def skip_reason(self, action: str, state: SessionState) -> str:
        if action == ACTION_OPEN_PROFILE and len(state.profiles_visited) >= self._config.max_profiles_per_account:
            return "limite de perfiles alcanzado"
        if action in {
            ACTION_VIEW_PROFILE_POSTS,
            ACTION_LIKE,
            ACTION_FOLLOW,
            ACTION_VIEW_STORIES,
        } and not state.current_profile_username:
            return "no hay perfil abierto"
        if action == ACTION_LIKE and state.likes_done >= self._config.max_likes_per_account:
            return "limite de likes alcanzado"
        if action == ACTION_FOLLOW and state.follows_done >= self._config.max_follows_per_account:
            return "limite de follows alcanzado"
        if action == ACTION_COMMENT:
            if not self._config.comment_enabled:
                return "comentarios desactivados"
            if not state.current_profile_username:
                return "no hay perfil abierto"
            if state.comments_done >= self._config.max_comments_per_account:
                return "limite de comentarios alcanzado"
            if not self._config.comment_templates:
                return "sin comentarios predefinidos"
        return ""


class FailureHandler:
    def __init__(self, threshold: int) -> None:
        self._threshold = max(1, int(threshold or 1))

    def register_success(self, state: SessionState) -> None:
        return None

    def register_failure(self, state: SessionState, action: str) -> bool:
        state.failures += 1
        state.recent_failed_actions.append(action)
        state.recent_failed_actions = state.recent_failed_actions[-8:]
        return state.failures >= self._threshold


class LeadProfileProvider:
    def __init__(self, *, enabled: bool, max_profiles: int) -> None:
        self._enabled = enabled
        self._max_profiles = max(0, int(max_profiles or 0))
        self._leads: List[Dict[str, Any]] = []
        self._loaded = False

    async def load(self) -> None:
        if not self._enabled or self._loaded:
            return
        self._loaded = True
        self._leads = await database.list_warmup_leads(limit=max(50, self._max_profiles * 4 or 50))

    @property
    def has_profiles(self) -> bool:
        return bool(self._leads)

    async def next_profile(self, visited: Set[str]) -> Optional[str]:
        await self.load()
        if not self._enabled or not self._leads:
            return None
        available = [
            lead["username"]
            for lead in self._leads
            if lead.get("username") and lead["username"] not in visited
        ]
        if not available:
            return None
        return random.choice(available)


class ActionExecutor:
    """Small adapter so runner code can expose action execution as a unit."""

    def __init__(self, runner: Any) -> None:
        self._runner = runner

    async def execute(self, action: str, **kwargs: Any) -> Dict[str, str]:
        method = getattr(self._runner, f"_execute_behavior_{action}", None)
        if method is None:
            return {
                "status": "hard_failure",
                "message": f"Accion de warmup no soportada: {action}.",
            }
        return await method(**kwargs)


def summarize_state(state: SessionState, now: float) -> Dict[str, Any]:
    active_seconds = max(0, int(now - state.started_at))
    return {
        "active_seconds": active_seconds,
        "reels_viewed": state.reels_viewed,
        "feed_scrolls": state.feed_scrolls,
        "profiles_visited": len(state.profiles_visited),
        "likes_completed": state.likes_done,
        "follows_completed": state.follows_done,
        "comments_completed": state.comments_done,
        "stories_viewed": state.stories_viewed,
        "failures": state.failures,
        "final_status": state.final_status,
        "final_reason": state.final_reason,
    }
