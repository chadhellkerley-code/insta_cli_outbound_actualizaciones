"""
SQLite helpers for Insta CLI Outbound.

The worker still keeps its legacy campaign tables here, but the Accounts /
Proxies module now uses dedicated local-only tables that are owned by the
agent:

  * local_accounts
  * local_proxies
  * account_login_events

Sensitive Instagram and proxy secrets stay in SQLite on the client machine and
are never returned by the public account/proxy metadata helpers below.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import json
import os
import pathlib
import platform
import re
import shutil
import socket
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple
from urllib.parse import urlparse
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiosqlite

from .account_readiness import attach_account_readiness
from .proxy_check import normalize_proxy_protocol as _normalize_proxy_protocol
from .runtime_policy import DEFAULT_TIMEZONE_ID, normalize_spanish_locale, resolve_runtime_timezone_id


LOGIN_STATUS_ALIASES = {"blocked": "challenge"}
LOGIN_STATUSES = {"connected", "challenge", "disconnected"}
LOGIN_JOB_STATES = {"idle", "queued", "running"}
LOGGER = logging.getLogger(__name__)
SOFT_DELETE_RETENTION_DAYS = 5
WARMUP_SETTINGS_ROW_ID = 1
DEFAULT_ACCOUNT_HEALTH_SCORE = 100
MIN_ACCOUNT_HEALTH_SCORE = 0
MAX_ACCOUNT_HEALTH_SCORE = 100
ACCOUNT_SUCCESS_HEALTH_RECOVERY = 4
ACCOUNT_FAILURE_HEALTH_PENALTY = 8
ACCOUNT_CHALLENGE_HEALTH_PENALTY = 20
ACCOUNT_RESTRICTION_HEALTH_PENALTY = 35
ACCOUNT_CHALLENGE_COOLDOWN_HOURS = 2
ACCOUNT_AMBIGUOUS_DM_STRIKE_THRESHOLD = 3
ACCOUNT_AMBIGUOUS_DM_STRIKE_WINDOW_MINUTES = 10
ACCOUNT_AMBIGUOUS_DM_STRIKE_EVENT_PREFIX = "dm_ambiguous_strike"
DEFAULT_WARMUP_SETTINGS = {
    "account_ids": [],
    "duration_minutes": 20,
    "likes_per_account": 8,
    "follows_per_account": 3,
    "failure_threshold": 3,
    "behavior_engine": None,
    "created_at": None,
    "updated_at": None,
}
DEFAULT_WARMUP_BEHAVIOR_ENGINE_SETTINGS = {
    "enabled": False,
    "use_leads": True,
    "max_profiles_per_account": 8,
    "probability_view_reels": 18.0,
    "probability_scroll_feed": 18.0,
    "probability_open_profile": 18.0,
    "probability_view_profile_posts": 10.0,
    "probability_like": 12.0,
    "probability_follow": 6.0,
    "probability_view_stories": 5.0,
    "probability_comment": 1.0,
    "probability_idle": 12.0,
    "min_seconds_between_actions": 2,
    "max_seconds_between_actions": 7,
    "min_seconds_viewing_reels": 8,
    "max_seconds_viewing_reels": 25,
    "min_seconds_in_profile": 10,
    "max_seconds_in_profile": 35,
    "max_comments_per_account": 0,
    "max_follows_per_account": 3,
    "max_likes_per_account": 8,
    "comment_enabled": False,
    "comment_templates": [
        "muy bueno",
        "buen contenido",
        "interesante",
        "clave esto",
        "\ud83d\udc4f",
        "\ud83d\udd25",
    ],
    "openai_comments_enabled": False,
}
MAX_WARMUP_ACTIVITY_ROWS = 2000
ACCOUNT_DM_SUCCESS_WINDOW = 20
ACCOUNT_DM_ATTEMPT_HISTORY_LIMIT = 100
DEFAULT_RECOMMENDED_MAX_DAILY_DMS = 25
MIN_RECOMMENDED_MAX_DAILY_DMS = 5
DM_STRATEGY_METRIC_COLUMNS: Dict[str, Tuple[str, str]] = {
    "profile_message": ("attempts_profile_message", "success_profile_message"),
    "story_reply": ("attempts_story_reply", "success_story_reply"),
    "story_highlight_reply": ("attempts_story_highlight_reply", "success_story_highlight_reply"),
}
ACCOUNT_HEALTH_STRATEGY_COLUMNS = tuple(
    column_name
    for attempt_column, success_column in DM_STRATEGY_METRIC_COLUMNS.values()
    for column_name in (attempt_column, success_column)
)


class LocalDataError(Exception):
    """Base class for local account/proxy storage errors."""


class LocalValidationError(LocalDataError):
    """Raised when the payload is invalid."""


class LocalNotFoundError(LocalDataError):
    """Raised when the requested local record does not exist."""


class LocalConflictError(LocalDataError):
    """Raised when the payload conflicts with current local state."""

    def __init__(self, error: str, message: str, *, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.error = error
        self.message = message
        self.details = details or {}


_BASE_DIR = pathlib.Path(__file__).resolve().parent
_env_base = os.getenv("INSTA_CLI_BASE")
base_path = (pathlib.Path(_env_base) if _env_base else _BASE_DIR.parent).resolve()

_LOCALAPPDATA = os.getenv("LOCALAPPDATA")
if not _LOCALAPPDATA:
    raise RuntimeError("LOCALAPPDATA is required for InstaCliOutbound local SQLite storage.")

DATA_DIR = pathlib.Path(_LOCALAPPDATA) / "InstaCliOutbound" / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
DATABASE_FILE = DATA_DIR / "instacli.db"
MIGRATION_MARKER_FILE = DATA_DIR / ".legacy-db-migrated"
AGENT_ENV_FILE = pathlib.Path(
    os.getenv("INSTA_CLI_AGENT_ENV_FILE") or (base_path / "agent" / ".env")
).resolve()
PROFILES_DIR = base_path / "profiles"
PROFILES_DIR.mkdir(parents=True, exist_ok=True)
COOKIES_DIR = base_path / "cookies"
COOKIES_DIR.mkdir(parents=True, exist_ok=True)
STATE_DIR = base_path / "runtime"
STATE_DIR.mkdir(parents=True, exist_ok=True)

DEVICE_SCOPED_TABLES = (
    "accounts",
    "proxies",
    "leads",
    "messages",
    "workspace_settings",
    "local_proxies",
    "local_accounts",
    "account_login_events",
    "account_health",
    "account_dm_attempts",
    "account_health_events",
    "campaign_dm_attempts",
    "warmup_settings",
    "warmup_account_targets",
    "warmup_activity_events",
    "daily_metrics",
    "daily_dm_events",
)


def _read_env_value(contents: str, key: str) -> str:
    for line in contents.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            continue
        current_key, current_value = line.split("=", 1)
        if current_key.strip() == key:
            return current_value.strip()
    return ""


def _upsert_env_value(contents: str, key: str, value: str) -> str:
    lines = contents.splitlines()
    replacement = f"{key}={value}"
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            continue
        current_key, _ = line.split("=", 1)
        if current_key.strip() == key:
            lines[index] = replacement
            break
    else:
        lines.append(replacement)
    return "\n".join(lines).rstrip() + "\n"


def _ensure_agent_install_key() -> str:
    env_install_key = (os.getenv("AGENT_INSTALL_KEY") or "").strip()
    contents = ""
    if AGENT_ENV_FILE.exists():
        try:
            contents = AGENT_ENV_FILE.read_text(encoding="utf-8")
        except OSError:
            contents = ""
    install_key = _read_env_value(contents, "AGENT_INSTALL_KEY") or env_install_key
    if not install_key:
        install_key = str(uuid4())
        try:
            AGENT_ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
            AGENT_ENV_FILE.write_text(
                _upsert_env_value(contents, "AGENT_INSTALL_KEY", install_key),
                encoding="utf-8",
            )
        except OSError:
            LOGGER.warning("could not persist AGENT_INSTALL_KEY to %s", AGENT_ENV_FILE, exc_info=True)
    os.environ["AGENT_INSTALL_KEY"] = install_key
    return install_key


def get_current_device_id() -> str:
    override = (os.getenv("INSTA_CLI_DEVICE_ID_OVERRIDE") or "").strip()
    if override:
        return override
    install_key = _ensure_agent_install_key()
    hostname = socket.gethostname().strip()
    os_name = platform.system().strip()
    os_version = platform.version().strip() or platform.release().strip()
    fingerprint_source = f"{install_key}|{hostname}|{os_name}|{os_version}|{base_path}"
    return hashlib.sha256(fingerprint_source.encode("utf-8")).hexdigest()


def get_current_client_user_id() -> str:
    return _stringify(os.getenv("WORKSPACE_OWNER_ID"))


def _iter_legacy_database_candidates() -> List[pathlib.Path]:
    candidates = [
        base_path / "data" / "instacli.db",
        _BASE_DIR.parent / "data" / "instacli.db",
        pathlib.Path.cwd() / "data" / "instacli.db",
    ]
    for env_name in ("USERPROFILE", "OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        root = os.getenv(env_name)
        if not root:
            continue
        root_path = pathlib.Path(root)
        candidates.extend(
            [
                root_path / "data" / "instacli.db",
                root_path / "InstaCliOutbound" / "data" / "instacli.db",
                root_path / "insta_cli_outbound-main" / "data" / "instacli.db",
            ]
        )

    seen: set[pathlib.Path] = set()
    unique: List[pathlib.Path] = []
    for candidate in candidates:
        resolved = candidate.resolve(strict=False)
        if resolved == DATABASE_FILE.resolve(strict=False) or resolved in seen:
            continue
        seen.add(resolved)
        unique.append(resolved)
    return unique


def _migrate_legacy_database_file_once() -> Optional[pathlib.Path]:
    if DATABASE_FILE.exists() or MIGRATION_MARKER_FILE.exists():
        return None
    for candidate in _iter_legacy_database_candidates():
        if candidate.exists() and candidate.is_file():
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            shutil.copy2(candidate, DATABASE_FILE)
            MIGRATION_MARKER_FILE.write_text(
                f"copied_from={candidate}\ndevice_id={get_current_device_id()}\n",
                encoding="utf-8",
            )
            LOGGER.info("copied legacy SQLite database from %s to %s", candidate, DATABASE_FILE)
            return candidate
    MIGRATION_MARKER_FILE.write_text(
        f"created_new=1\ndevice_id={get_current_device_id()}\n",
        encoding="utf-8",
    )
    return None


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _utc_now_datetime() -> datetime:
    return datetime.now(timezone.utc)


def _parse_utc_iso8601(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _parse_optional_utc_iso8601(value: Any) -> Optional[datetime]:
    text = _stringify(value)
    if not text:
        return None
    try:
        return _parse_utc_iso8601(text)
    except (TypeError, ValueError):
        return None


def normalize_username(value: str = "") -> str:
    return value.strip().replace("@", "").replace(" ", "").lower()


def _build_campaign_dm_attempt_lookup_key(*, lead_id: Any = "", lead_username: str = "") -> str:
    normalized_lead_id = _stringify(lead_id)
    if normalized_lead_id:
        return f"id:{normalized_lead_id}"
    normalized_lead_username = normalize_username(lead_username)
    if normalized_lead_username:
        return f"user:{normalized_lead_username}"
    return ""


def normalize_proxy_protocol(value: Any = "") -> str:
    return _normalize_proxy_protocol(value)


def split_proxy_endpoint(host_value: Any = "", protocol_value: Any = "") -> Tuple[str, str, Optional[int]]:
    raw_host = str(host_value or "").strip().lower()
    protocol = normalize_proxy_protocol(protocol_value)
    parsed_port: Optional[int] = None

    if "://" in raw_host:
        parsed = urlparse(raw_host)
        if parsed.scheme:
            protocol = normalize_proxy_protocol(protocol_value or parsed.scheme)
        if parsed.hostname:
            raw_host = parsed.hostname.lower()
        try:
            parsed_port = parsed.port
        except ValueError:
            parsed_port = None

    return raw_host, protocol, parsed_port


def normalize_proxy_host(value: str = "") -> str:
    host, _, _ = split_proxy_endpoint(value)
    return host


def _stringify(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _today_for_timezone(timezone_id: Optional[str]) -> str:
    timezone_name = str(timezone_id or "").strip()
    target_timezone = timezone.utc
    if timezone_name:
        try:
            target_timezone = ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError:
            local_timezone = datetime.now().astimezone().tzinfo
            if local_timezone is not None:
                target_timezone = local_timezone
    return _utc_now_datetime().astimezone(target_timezone).date().isoformat()


def _recommended_max_daily_dms(
    dm_success_rate: float,
    restriction_streak: int,
) -> int:
    recommended = DEFAULT_RECOMMENDED_MAX_DAILY_DMS
    if dm_success_rate < 0.9:
        recommended = min(recommended, 20)
    if dm_success_rate < 0.75:
        recommended = min(recommended, 15)
    if dm_success_rate < 0.6:
        recommended = min(recommended, 10)

    if restriction_streak >= 1:
        recommended = min(recommended, 15)
    if restriction_streak >= 2:
        recommended = min(recommended, 10)
    if restriction_streak >= 3:
        recommended = min(recommended, MIN_RECOMMENDED_MAX_DAILY_DMS)

    return max(MIN_RECOMMENDED_MAX_DAILY_DMS, recommended)


def clamp_account_health_score(value: Any) -> int:
    try:
        parsed = int(round(float(value)))
    except (TypeError, ValueError):
        parsed = DEFAULT_ACCOUNT_HEALTH_SCORE
    return max(MIN_ACCOUNT_HEALTH_SCORE, min(MAX_ACCOUNT_HEALTH_SCORE, parsed))


def _strategy_metric_columns(strategy: str) -> Optional[Tuple[str, str]]:
    return DM_STRATEGY_METRIC_COLUMNS.get(_stringify(strategy))


def _strategy_metric_value(row: Dict[str, Any] | aiosqlite.Row, column_name: str) -> int:
    value = row[column_name] if column_name in row.keys() else row.get(column_name)
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def build_account_health_snapshot(
    row: Dict[str, Any] | aiosqlite.Row,
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    resolved_now = now or _utc_now_datetime()
    raw_cooldown_until = row["cooldown_until"] if "cooldown_until" in row.keys() else row.get("cooldown_until")
    cooldown_until_dt = _parse_optional_utc_iso8601(raw_cooldown_until)
    in_cooldown = cooldown_until_dt is not None and cooldown_until_dt > resolved_now
    cooldown_remaining_seconds = (
        max(0, int((cooldown_until_dt - resolved_now).total_seconds()))
        if in_cooldown and cooldown_until_dt is not None
        else 0
    )
    restriction_count_value = (
        row["restriction_count"] if "restriction_count" in row.keys() else row.get("restriction_count")
    )
    raw_restricted_until = (
        row["restricted_until"] if "restricted_until" in row.keys() else row.get("restricted_until")
    )
    restricted_until_dt = _parse_optional_utc_iso8601(raw_restricted_until)
    active_restricted_until = raw_restricted_until
    if restricted_until_dt is not None and restricted_until_dt <= resolved_now:
        active_restricted_until = None

    dm_success_rate_value = (
        row["dm_success_rate"] if "dm_success_rate" in row.keys() else row.get("dm_success_rate")
    )
    restriction_streak_value = (
        row["restriction_streak"] if "restriction_streak" in row.keys() else row.get("restriction_streak")
    )
    recommended_max_daily_dms_value = (
        row["recommended_max_daily_dms"]
        if "recommended_max_daily_dms" in row.keys()
        else row.get("recommended_max_daily_dms")
    )
    try:
        dm_success_rate = max(0.0, min(1.0, float(dm_success_rate_value or 1.0)))
    except (TypeError, ValueError):
        dm_success_rate = 1.0
    try:
        recommended_max_daily_dms = max(
            MIN_RECOMMENDED_MAX_DAILY_DMS,
            int(recommended_max_daily_dms_value or DEFAULT_RECOMMENDED_MAX_DAILY_DMS),
        )
    except (TypeError, ValueError):
        recommended_max_daily_dms = DEFAULT_RECOMMENDED_MAX_DAILY_DMS
    snapshot = {
        "health_score": clamp_account_health_score(
            row["health_score"] if "health_score" in row.keys() else row.get("health_score")
        ),
        "cooldown_until": raw_cooldown_until if in_cooldown else None,
        "cooldown_reason": _stringify(
            row["cooldown_reason"] if "cooldown_reason" in row.keys() else row.get("cooldown_reason")
        ),
        "in_cooldown": in_cooldown,
        "cooldown_remaining_seconds": cooldown_remaining_seconds,
        "restriction_count": max(0, int(restriction_count_value or 0)),
        "last_restriction_type": _stringify(
            row["last_restriction_type"]
            if "last_restriction_type" in row.keys()
            else row.get("last_restriction_type")
        ),
        "last_restriction_at": (
            row["last_restriction_at"]
            if "last_restriction_at" in row.keys()
            else row.get("last_restriction_at")
        ),
        "restricted_until": active_restricted_until,
        "last_dm_sent_at": (
            row["last_dm_sent_at"] if "last_dm_sent_at" in row.keys() else row.get("last_dm_sent_at")
        ),
        "daily_dm_count": max(
            0,
            int((row["daily_dm_count"] if "daily_dm_count" in row.keys() else row.get("daily_dm_count")) or 0),
        ),
        "last_reset_date": (
            row["last_reset_date"] if "last_reset_date" in row.keys() else row.get("last_reset_date")
        ),
        "dm_success_rate": dm_success_rate,
        "restriction_streak": max(0, int(restriction_streak_value or 0)),
        "recommended_max_daily_dms": recommended_max_daily_dms,
    }
    for attempt_column, success_column in DM_STRATEGY_METRIC_COLUMNS.values():
        snapshot[attempt_column] = _strategy_metric_value(row, attempt_column)
        snapshot[success_column] = _strategy_metric_value(row, success_column)
    return snapshot


def build_account_storage_slug(value: str = "") -> str:
    normalized = normalize_username(value)
    slug = re.sub(r"[^a-z0-9._-]+", "-", normalized)
    return slug.strip("-") or "account"


def resolve_account_storage_key(profile_key: str = "", username: str = "") -> str:
    return build_account_storage_slug(profile_key or username)


def sanitize_login_status(value: Optional[str]) -> str:
    if value in LOGIN_STATUS_ALIASES:
        return LOGIN_STATUS_ALIASES[value]
    if value in LOGIN_STATUSES:
        return value
    return "disconnected"


def sanitize_login_job_state(value: Optional[str]) -> str:
    if value in LOGIN_JOB_STATES:
        return value
    return "idle"


def coerce_is_active(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)

    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "si", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return default


def format_proxy_label(host: str, port: int, username: str = "") -> str:
    base = f"{host}:{port}"
    return f"{base} ({username})" if username else base


def _default_local_account_paths(
    normalized_username: str = "",
    profile_key: str = "",
) -> tuple[str, str, str]:
    slug = resolve_account_storage_key(profile_key, normalized_username)
    profile_dir = PROFILES_DIR / slug
    session_state_path = STATE_DIR / f"{slug}-state.json"
    cookies_path = COOKIES_DIR / f"{slug}-cookies.json"
    return str(profile_dir), str(session_state_path), str(cookies_path)


def _json_dumps(value: Any) -> Optional[str]:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


def _json_loads(value: Any) -> Any:
    if value in (None, ""):
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(str(value))
    except (TypeError, ValueError, json.JSONDecodeError):
        return None


def _coerce_warmup_int(
    value: Any,
    *,
    field_name: str,
    minimum: int,
    maximum: Optional[int] = None,
) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError) as error:
        raise LocalValidationError(f"{field_name} must be an integer.") from error

    if parsed < minimum:
        raise LocalValidationError(f"{field_name} must be greater than or equal to {minimum}.")
    if maximum is not None and parsed > maximum:
        raise LocalValidationError(f"{field_name} must be less than or equal to {maximum}.")
    return parsed


def _coerce_warmup_bool(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "si", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    return default


def _coerce_warmup_float(
    value: Any,
    *,
    field_name: str,
    minimum: float,
    maximum: Optional[float] = None,
) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError) as error:
        raise LocalValidationError(f"{field_name} must be numeric.") from error

    if parsed < minimum:
        raise LocalValidationError(f"{field_name} must be greater than or equal to {minimum}.")
    if maximum is not None and parsed > maximum:
        raise LocalValidationError(f"{field_name} must be less than or equal to {maximum}.")
    return parsed


def _normalize_warmup_account_ids(values: Any) -> List[int]:
    if not isinstance(values, list) or not values:
        raise LocalValidationError("Select at least one account for warmup.")

    normalized: List[int] = []
    seen_ids: set[int] = set()
    for value in values:
        try:
            account_id = int(value)
        except (TypeError, ValueError) as error:
            raise LocalValidationError("Each warmup account id must be numeric.") from error
        if account_id in seen_ids:
            continue
        seen_ids.add(account_id)
        normalized.append(account_id)

    if not normalized:
        raise LocalValidationError("Select at least one account for warmup.")
    return normalized


def _normalize_warmup_comment_templates(value: Any) -> List[str]:
    if isinstance(value, str):
        raw_templates = value.splitlines()
    elif isinstance(value, list):
        raw_templates = value
    else:
        raw_templates = DEFAULT_WARMUP_BEHAVIOR_ENGINE_SETTINGS["comment_templates"]

    templates: List[str] = []
    seen: set[str] = set()
    for item in raw_templates:
        template = str(item or "").strip()
        if not template or template.lower() in seen:
            continue
        seen.add(template.lower())
        templates.append(template[:120])

    return templates[:50] or list(DEFAULT_WARMUP_BEHAVIOR_ENGINE_SETTINGS["comment_templates"])


def _normalize_warmup_behavior_engine_config(
    values: Any,
    *,
    likes_per_account: int,
    follows_per_account: int,
) -> Dict[str, Any]:
    source = values if isinstance(values, dict) else {}

    def pick(*keys: str, default: Any = None) -> Any:
        for key in keys:
            if key in source:
                return source.get(key)
        return default

    defaults = {
        **DEFAULT_WARMUP_BEHAVIOR_ENGINE_SETTINGS,
        "max_likes_per_account": likes_per_account,
        "max_follows_per_account": follows_per_account,
    }

    config = {
        "enabled": _coerce_warmup_bool(pick("enabled", "active"), default=defaults["enabled"]),
        "use_leads": _coerce_warmup_bool(pick("use_leads", "useLeads"), default=defaults["use_leads"]),
        "max_profiles_per_account": _coerce_warmup_int(
            pick("max_profiles_per_account", "maxProfilesPerAccount", default=defaults["max_profiles_per_account"]),
            field_name="max_profiles_per_account",
            minimum=0,
            maximum=500,
        ),
        "probability_view_reels": _coerce_warmup_float(
            pick("probability_view_reels", "probabilityViewReels", default=defaults["probability_view_reels"]),
            field_name="probability_view_reels",
            minimum=0,
            maximum=1000,
        ),
        "probability_scroll_feed": _coerce_warmup_float(
            pick("probability_scroll_feed", "probabilityScrollFeed", default=defaults["probability_scroll_feed"]),
            field_name="probability_scroll_feed",
            minimum=0,
            maximum=1000,
        ),
        "probability_open_profile": _coerce_warmup_float(
            pick("probability_open_profile", "probabilityOpenProfile", default=defaults["probability_open_profile"]),
            field_name="probability_open_profile",
            minimum=0,
            maximum=1000,
        ),
        "probability_view_profile_posts": _coerce_warmup_float(
            pick(
                "probability_view_profile_posts",
                "probabilityViewProfilePosts",
                default=defaults["probability_view_profile_posts"],
            ),
            field_name="probability_view_profile_posts",
            minimum=0,
            maximum=1000,
        ),
        "probability_like": _coerce_warmup_float(
            pick("probability_like", "probabilityLike", default=defaults["probability_like"]),
            field_name="probability_like",
            minimum=0,
            maximum=1000,
        ),
        "probability_follow": _coerce_warmup_float(
            pick("probability_follow", "probabilityFollow", default=defaults["probability_follow"]),
            field_name="probability_follow",
            minimum=0,
            maximum=1000,
        ),
        "probability_view_stories": _coerce_warmup_float(
            pick("probability_view_stories", "probabilityViewStories", default=defaults["probability_view_stories"]),
            field_name="probability_view_stories",
            minimum=0,
            maximum=1000,
        ),
        "probability_comment": _coerce_warmup_float(
            pick("probability_comment", "probabilityComment", default=defaults["probability_comment"]),
            field_name="probability_comment",
            minimum=0,
            maximum=1000,
        ),
        "probability_idle": _coerce_warmup_float(
            pick("probability_idle", "probabilityIdle", default=defaults["probability_idle"]),
            field_name="probability_idle",
            minimum=0,
            maximum=1000,
        ),
        "min_seconds_between_actions": _coerce_warmup_int(
            pick(
                "min_seconds_between_actions",
                "minSecondsBetweenActions",
                default=defaults["min_seconds_between_actions"],
            ),
            field_name="min_seconds_between_actions",
            minimum=0,
            maximum=3600,
        ),
        "max_seconds_between_actions": _coerce_warmup_int(
            pick(
                "max_seconds_between_actions",
                "maxSecondsBetweenActions",
                default=defaults["max_seconds_between_actions"],
            ),
            field_name="max_seconds_between_actions",
            minimum=0,
            maximum=3600,
        ),
        "min_seconds_viewing_reels": _coerce_warmup_int(
            pick(
                "min_seconds_viewing_reels",
                "minSecondsViewingReels",
                default=defaults["min_seconds_viewing_reels"],
            ),
            field_name="min_seconds_viewing_reels",
            minimum=1,
            maximum=3600,
        ),
        "max_seconds_viewing_reels": _coerce_warmup_int(
            pick(
                "max_seconds_viewing_reels",
                "maxSecondsViewingReels",
                default=defaults["max_seconds_viewing_reels"],
            ),
            field_name="max_seconds_viewing_reels",
            minimum=1,
            maximum=3600,
        ),
        "min_seconds_in_profile": _coerce_warmup_int(
            pick("min_seconds_in_profile", "minSecondsInProfile", default=defaults["min_seconds_in_profile"]),
            field_name="min_seconds_in_profile",
            minimum=1,
            maximum=3600,
        ),
        "max_seconds_in_profile": _coerce_warmup_int(
            pick("max_seconds_in_profile", "maxSecondsInProfile", default=defaults["max_seconds_in_profile"]),
            field_name="max_seconds_in_profile",
            minimum=1,
            maximum=3600,
        ),
        "max_comments_per_account": _coerce_warmup_int(
            pick("max_comments_per_account", "maxCommentsPerAccount", default=defaults["max_comments_per_account"]),
            field_name="max_comments_per_account",
            minimum=0,
            maximum=100,
        ),
        "max_follows_per_account": _coerce_warmup_int(
            pick("max_follows_per_account", "maxFollowsPerAccount", default=defaults["max_follows_per_account"]),
            field_name="max_follows_per_account",
            minimum=0,
            maximum=500,
        ),
        "max_likes_per_account": _coerce_warmup_int(
            pick("max_likes_per_account", "maxLikesPerAccount", default=defaults["max_likes_per_account"]),
            field_name="max_likes_per_account",
            minimum=0,
            maximum=500,
        ),
        "comment_enabled": _coerce_warmup_bool(
            pick("comment_enabled", "commentEnabled"),
            default=defaults["comment_enabled"],
        ),
        "comment_templates": _normalize_warmup_comment_templates(
            pick("comment_templates", "commentTemplates", default=defaults["comment_templates"])
        ),
        "openai_comments_enabled": _coerce_warmup_bool(
            pick("openai_comments_enabled", "openaiCommentsEnabled"),
            default=defaults["openai_comments_enabled"],
        ),
    }

    for min_key, max_key in (
        ("min_seconds_between_actions", "max_seconds_between_actions"),
        ("min_seconds_viewing_reels", "max_seconds_viewing_reels"),
        ("min_seconds_in_profile", "max_seconds_in_profile"),
    ):
        if config[min_key] > config[max_key]:
            config[min_key], config[max_key] = config[max_key], config[min_key]

    if not config["comment_enabled"]:
        config["max_comments_per_account"] = 0
    return config


def _normalize_warmup_settings_payload(values: Dict[str, Any]) -> Dict[str, Any]:
    def pick(*keys: str) -> Any:
        for key in keys:
            if key in values:
                return values.get(key)
        return None

    duration_minutes = _coerce_warmup_int(
        pick("duration_minutes", "durationMinutes"),
        field_name="duration_minutes",
        minimum=1,
        maximum=1440,
    )
    likes_per_account = _coerce_warmup_int(
        pick("likes_per_account", "likesPerAccount"),
        field_name="likes_per_account",
        minimum=0,
        maximum=500,
    )
    follows_per_account = _coerce_warmup_int(
        pick("follows_per_account", "followsPerAccount"),
        field_name="follows_per_account",
        minimum=0,
        maximum=500,
    )

    return {
        "account_ids": _normalize_warmup_account_ids(pick("account_ids", "accountIds")),
        "duration_minutes": duration_minutes,
        "likes_per_account": likes_per_account,
        "follows_per_account": follows_per_account,
        "failure_threshold": _coerce_warmup_int(
            pick("failure_threshold", "failureThreshold"),
            field_name="failure_threshold",
            minimum=1,
            maximum=20,
        ),
        "behavior_engine": _normalize_warmup_behavior_engine_config(
            pick("behavior_engine", "behaviorEngine"),
            likes_per_account=likes_per_account,
            follows_per_account=follows_per_account,
        ),
    }


def _default_warmup_settings() -> Dict[str, Any]:
    settings = dict(DEFAULT_WARMUP_SETTINGS)
    settings["behavior_engine"] = _normalize_warmup_behavior_engine_config(
        {},
        likes_per_account=settings["likes_per_account"],
        follows_per_account=settings["follows_per_account"],
    )
    return settings


def _map_warmup_settings(row: Optional[aiosqlite.Row], account_ids: Optional[List[int]] = None) -> Dict[str, Any]:
    if row is None:
        return _default_warmup_settings()

    likes_per_account = int(row["likes_per_account"] or DEFAULT_WARMUP_SETTINGS["likes_per_account"])
    follows_per_account = int(row["follows_per_account"] or DEFAULT_WARMUP_SETTINGS["follows_per_account"])
    behavior_source: Any = {}
    if "behavior_config" in row.keys():
        behavior_source = _json_loads(row["behavior_config"]) or {}

    return {
        "account_ids": list(account_ids or []),
        "duration_minutes": int(row["duration_minutes"] or DEFAULT_WARMUP_SETTINGS["duration_minutes"]),
        "likes_per_account": likes_per_account,
        "follows_per_account": follows_per_account,
        "failure_threshold": int(row["failure_threshold"] or DEFAULT_WARMUP_SETTINGS["failure_threshold"]),
        "behavior_engine": _normalize_warmup_behavior_engine_config(
            behavior_source,
            likes_per_account=likes_per_account,
            follows_per_account=follows_per_account,
        ),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _map_warmup_activity_event(row: aiosqlite.Row) -> Dict[str, Any]:
    return {
        "id": int(row["id"]),
        "run_id": row["run_id"] or "",
        "level": row["level"] or "info",
        "event_type": row["event_type"] or "info",
        "account_id": row["account_id"],
        "account_username": row["account_username"] or "",
        "message": row["message"] or "",
        "created_at": row["created_at"],
    }


@asynccontextmanager
async def connect_db() -> AsyncIterator[aiosqlite.Connection]:
    async with aiosqlite.connect(DATABASE_FILE) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA foreign_keys = ON")
        yield db


@asynccontextmanager
async def _connect() -> AsyncIterator[aiosqlite.Connection]:
    async with connect_db() as db:
        yield db


async def _table_exists(db: aiosqlite.Connection, table_name: str) -> bool:
    cursor = await db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    )
    return await cursor.fetchone() is not None


async def _table_columns(db: aiosqlite.Connection, table_name: str) -> set[str]:
    cursor = await db.execute(f"PRAGMA table_info({table_name})")
    rows = await cursor.fetchall()
    return {str(row["name"]) for row in rows}


async def _ensure_agent_device_columns(db: aiosqlite.Connection) -> None:
    for table_name in DEVICE_SCOPED_TABLES:
        if not await _table_exists(db, table_name):
            continue
        columns = await _table_columns(db, table_name)
        if "agent_device_id" in columns:
            continue
        await db.execute(f"ALTER TABLE {table_name} ADD COLUMN agent_device_id TEXT")


async def _database_has_assigned_device_scope(db: aiosqlite.Connection) -> bool:
    for table_name in DEVICE_SCOPED_TABLES:
        if not await _table_exists(db, table_name):
            continue
        columns = await _table_columns(db, table_name)
        if "agent_device_id" not in columns:
            continue
        cursor = await db.execute(
            f"""
            SELECT 1
            FROM {table_name}
            WHERE agent_device_id IS NOT NULL
              AND TRIM(agent_device_id) <> ''
            LIMIT 1
            """
        )
        if await cursor.fetchone() is not None:
            return True
    return False


async def _claim_unassigned_rows_for_current_device(db: aiosqlite.Connection) -> None:
    """Legacy DBs with no device scope: assign NULL rows to this machine before purge."""
    if await _database_has_assigned_device_scope(db):
        return

    device_id = get_current_device_id()
    for table_name in DEVICE_SCOPED_TABLES:
        if not await _table_exists(db, table_name):
            continue
        columns = await _table_columns(db, table_name)
        if "agent_device_id" not in columns:
            continue
        cursor = await db.execute(
            f"""
            UPDATE {table_name}
            SET agent_device_id = ?
            WHERE agent_device_id IS NULL OR TRIM(COALESCE(agent_device_id, '')) = ''
            """,
            (device_id,),
        )
        updated_count = int(cursor.rowcount or 0)
        if updated_count:
            LOGGER.info(
                "assigned %s legacy rows in %s to current device scope",
                updated_count,
                table_name,
            )


async def _purge_other_device_rows(db: aiosqlite.Connection) -> None:
    device_id = get_current_device_id()
    for table_name in DEVICE_SCOPED_TABLES:
        if not await _table_exists(db, table_name):
            continue
        columns = await _table_columns(db, table_name)
        if "agent_device_id" not in columns:
            continue
        cursor = await db.execute(
            f"DELETE FROM {table_name} WHERE agent_device_id IS NULL OR agent_device_id != ?",
            (device_id,),
        )
        deleted_count = int(cursor.rowcount or 0)
        if deleted_count:
            LOGGER.info(
                "purged %s rows from %s for non-current device scope",
                deleted_count,
                table_name,
            )


def _current_device_params(*params: Any) -> Tuple[Any, ...]:
    return (get_current_device_id(), *params)


def _current_client_scope_params(*params: Any) -> Tuple[Any, ...]:
    return (get_current_client_user_id(), *params)


async def claim_unassigned_client_scope() -> None:
    client_user_id = get_current_client_user_id()
    if not client_user_id:
        return
    async with _connect() as db:
        for table_name in ("local_accounts", "local_proxies", "leads", "messages", "workspace_settings"):
            if not await _table_exists(db, table_name):
                continue
            await db.execute(
                f"""
                UPDATE {table_name}
                SET client_user_id = ?
                WHERE agent_device_id = ?
                  AND (client_user_id IS NULL OR TRIM(COALESCE(client_user_id, '')) = '')
                """,
                (client_user_id, get_current_device_id()),
            )
        await db.commit()


def _map_local_account_public(row: aiosqlite.Row) -> Dict[str, Any]:
    assigned_proxy_id = row["assigned_proxy_id"]
    health_snapshot = build_account_health_snapshot(row)
    normalized_username = row["normalized_username"] or normalize_username(row["instagram_username"] or "")
    profile_key = row["profile_key"] or resolve_account_storage_key(username=normalized_username)
    browser_profile_path = row["browser_profile_path"] or ""
    profile_path = pathlib.Path(browser_profile_path) if browser_profile_path else PROFILES_DIR / profile_key
    cookies_path = pathlib.Path(row["cookies_path"] or (COOKIES_DIR / f"{profile_key}-cookies.json"))
    session_state_path = pathlib.Path(row["session_state_path"] or (STATE_DIR / f"{profile_key}-state.json"))
    expected_profile_path = PROFILES_DIR / normalized_username if normalized_username else PROFILES_DIR / profile_key
    profile_exists = profile_path.is_dir()
    profile_status = "ok" if profile_exists and profile_key == normalized_username else "missing"
    if profile_exists and profile_key != normalized_username:
        profile_status = "old"
    elif profile_exists and str(profile_path.resolve(strict=False)).lower() != str(expected_profile_path.resolve(strict=False)).lower():
        profile_status = "old"
    proxy_owned_by_account_id = row["proxy_owned_by_account_id"] if "proxy_owned_by_account_id" in row.keys() else None
    proxy_is_pool = bool(row["proxy_is_pool_proxy"]) if "proxy_is_pool_proxy" in row.keys() else False
    proxy_status = "local"
    if assigned_proxy_id:
        if proxy_is_pool:
            proxy_status = "pool"
        elif proxy_owned_by_account_id in (None, "", row["id"]):
            proxy_status = "assigned"
        else:
            proxy_status = "orphan"
    return attach_account_readiness(
        {
        "id": row["id"],
        "local_account_id": row["id"],
        "instagram_username": row["instagram_username"],
        "normalized_username": normalized_username,
        "account_uuid": row["account_uuid"] if "account_uuid" in row.keys() else "",
        "is_active": coerce_is_active(row["is_active"]),
        "assigned_proxy_id": assigned_proxy_id,
        "proxy_timezone_id": row["proxy_timezone_id"] or "",
        "assigned_proxy_label": row["assigned_proxy_label"] or "",
        "proxy_status": proxy_status,
        "proxy_is_pool_proxy": proxy_is_pool,
        "proxy_owned_by_account_id": proxy_owned_by_account_id,
        "login_status": sanitize_login_status(row["login_status"]),
        "status_detail": row["status_detail"] or "",
        "login_job_state": sanitize_login_job_state(row["login_job_state"]),
        "login_requested_at": row["login_requested_at"],
        "last_login_attempt_at": row["last_login_attempt_at"],
        "last_login_result_at": row["last_login_result_at"],
        "last_login_error_code": row["last_login_error_code"] or "",
        "user_agent": row["user_agent"] or "",
        "locale": normalize_spanish_locale(row["locale"]),
        "timezone_id": resolve_runtime_timezone_id(row["timezone_id"], row["proxy_timezone_id"]),
        "runtime_user_agent": row["runtime_user_agent"] or "",
        "runtime_locale": normalize_spanish_locale(row["runtime_locale"]),
        "runtime_timezone_id": resolve_runtime_timezone_id(
            row["runtime_timezone_id"],
            row["proxy_timezone_id"],
        ),
        "runtime_fingerprint_checked_at": row["runtime_fingerprint_checked_at"],
        "session_cookies": _json_loads(row["session_cookies"]),
        "cookies_extracted_at": row["cookies_extracted_at"],
        "session_storage_state": _json_loads(row["session_storage_state"]),
        "session_state_extracted_at": row["session_state_extracted_at"],
        "profile_key": profile_key,
        "browser_profile_path": str(profile_path),
        "session_state_path": str(session_state_path),
        "cookies_path": str(cookies_path),
        "profile_status": profile_status,
        "profile_exists": profile_exists,
        "profile_matches_username": profile_status == "ok",
        "cookies_file_exists": cookies_path.is_file(),
        "session_state_file_exists": session_state_path.is_file(),
        "has_password": bool(row["has_password"]),
        "has_totp": bool(row["has_totp"]),
        "has_proxy": bool(assigned_proxy_id),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        **health_snapshot,
        }
    )


def _map_local_proxy_public(row: aiosqlite.Row) -> Dict[str, Any]:
    return {
        "id": row["id"],
        "local_proxy_id": row["id"],
        "host": row["host"],
        "port": row["port"],
        "username": row["username"] or "",
        "protocol": row["protocol"] or "http",
        "label": format_proxy_label(row["host"], row["port"], row["username"] or ""),
        "timezone_id": row["timezone_id"] or "",
        "country_code": row["country_code"] or "",
        "country_name": row["country_name"] or "",
        "region_name": row["region_name"] or "",
        "city": row["city"] or "",
        "resolved_ip": row["resolved_ip"] or "",
        "timezone_source": row["timezone_source"] or "",
        "timezone_resolved_at": row["timezone_resolved_at"],
        "is_pool_proxy": bool(row["is_pool_proxy"]) if "is_pool_proxy" in row.keys() else False,
        "owned_by_account_id": row["owned_by_account_id"] if "owned_by_account_id" in row.keys() else None,
        "has_password": bool(row["has_password"]),
        "assigned_account_count": row["assigned_account_count"] or 0,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


async def init_db() -> None:
    """Initialise both the legacy worker schema and the local agent schema."""
    _migrate_legacy_database_file_once()
    async with _connect() as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL,
                password TEXT NOT NULL,
                totp TEXT,
                proxy_id INTEGER,
                agent_device_id TEXT,
                UNIQUE(username)
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS proxies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                host TEXT NOT NULL,
                port INTEGER NOT NULL,
                username TEXT,
                password TEXT,
                agent_device_id TEXT
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL,
                status TEXT DEFAULT 'free',
                last_contacted_at TEXT,
                agent_device_id TEXT,
                client_user_id TEXT
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                template TEXT NOT NULL,
                agent_device_id TEXT,
                client_user_id TEXT
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS workspace_settings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                messages_per_account INTEGER NOT NULL DEFAULT 25,
                min_delay_seconds INTEGER NOT NULL DEFAULT 45,
                max_delay_seconds INTEGER NOT NULL DEFAULT 120,
                max_failures INTEGER NOT NULL DEFAULT 3,
                simultaneous_workers INTEGER NOT NULL DEFAULT 2,
                accounts_per_worker INTEGER NOT NULL DEFAULT 3,
                agent_device_id TEXT,
                client_user_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS local_proxies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                host TEXT NOT NULL,
                port INTEGER NOT NULL,
                username TEXT NOT NULL DEFAULT '',
                password TEXT NOT NULL DEFAULT '',
                timezone_id TEXT,
                country_code TEXT,
                country_name TEXT,
                region_name TEXT,
                city TEXT,
                resolved_ip TEXT,
                timezone_source TEXT,
                timezone_resolved_at TEXT,
                owned_by_account_id INTEGER DEFAULT NULL REFERENCES local_accounts(id) ON DELETE SET NULL,
                is_pool_proxy INTEGER NOT NULL DEFAULT 0,
                agent_device_id TEXT,
                deleted_at TEXT DEFAULT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(host, port, username)
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS local_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                instagram_username TEXT NOT NULL,
                normalized_username TEXT NOT NULL UNIQUE,
                password TEXT NOT NULL,
                secret_totp TEXT,
                assigned_proxy_id INTEGER REFERENCES local_proxies(id) ON DELETE SET NULL,
                account_uuid TEXT,
                client_user_id TEXT,
                is_active INTEGER NOT NULL DEFAULT 1,
                login_status TEXT NOT NULL DEFAULT 'disconnected',
                status_detail TEXT,
                login_job_state TEXT NOT NULL DEFAULT 'idle',
                login_requested_at TEXT,
                last_login_attempt_at TEXT,
                last_login_result_at TEXT,
                last_login_error_code TEXT,
                browser_profile_path TEXT,
                session_state_path TEXT,
                cookies_path TEXT,
                user_agent TEXT,
                locale TEXT,
                timezone_id TEXT,
                session_cookies TEXT,
                cookies_extracted_at TEXT,
                session_storage_state TEXT,
                session_state_extracted_at TEXT,
                runtime_user_agent TEXT,
                runtime_locale TEXT,
                runtime_timezone_id TEXT,
                runtime_fingerprint_checked_at TEXT,
                agent_device_id TEXT,
                profile_key TEXT,
                last_seen_agent_at TEXT,
                last_seen_agent_version TEXT,
                health_score INTEGER NOT NULL DEFAULT 100,
                cooldown_until TEXT,
                cooldown_reason TEXT NOT NULL DEFAULT '',
                restriction_count INTEGER NOT NULL DEFAULT 0,
                last_restriction_type TEXT NOT NULL DEFAULT '',
                last_restriction_at TEXT,
                restricted_until TEXT,
                last_dm_sent_at TEXT,
                daily_dm_count INTEGER NOT NULL DEFAULT 0,
                last_reset_date TEXT,
                deleted_at TEXT DEFAULT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS account_login_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL REFERENCES local_accounts(id) ON DELETE CASCADE,
                event_type TEXT NOT NULL,
                login_job_state TEXT NOT NULL,
                login_status TEXT,
                status_detail TEXT,
                agent_device_id TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS account_health (
                account_id INTEGER PRIMARY KEY REFERENCES local_accounts(id) ON DELETE CASCADE,
                dm_success_rate REAL NOT NULL DEFAULT 1.0,
                restriction_streak INTEGER NOT NULL DEFAULT 0,
                last_restriction_at TEXT,
                recommended_max_daily_dms INTEGER NOT NULL DEFAULT 25,
                attempts_profile_message INTEGER NOT NULL DEFAULT 0,
                success_profile_message INTEGER NOT NULL DEFAULT 0,
                attempts_story_reply INTEGER NOT NULL DEFAULT 0,
                success_story_reply INTEGER NOT NULL DEFAULT 0,
                attempts_story_highlight_reply INTEGER NOT NULL DEFAULT 0,
                success_story_highlight_reply INTEGER NOT NULL DEFAULT 0,
                agent_device_id TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS account_dm_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL REFERENCES local_accounts(id) ON DELETE CASCADE,
                was_success INTEGER NOT NULL DEFAULT 0,
                was_restricted INTEGER NOT NULL DEFAULT 0,
                restriction_type TEXT NOT NULL DEFAULT '',
                status_detail TEXT NOT NULL DEFAULT '',
                agent_device_id TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS account_health_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL REFERENCES local_accounts(id) ON DELETE CASCADE,
                event_type TEXT NOT NULL,
                strategy TEXT NOT NULL DEFAULT '',
                failure_class TEXT NOT NULL DEFAULT '',
                evidence_source TEXT NOT NULL DEFAULT '',
                current_url TEXT NOT NULL DEFAULT '',
                lead_username TEXT NOT NULL DEFAULT '',
                health_score_before INTEGER NOT NULL,
                health_score_after INTEGER NOT NULL,
                cooldown_until TEXT,
                cooldown_reason TEXT NOT NULL DEFAULT '',
                restriction_type TEXT NOT NULL DEFAULT '',
                status_detail TEXT NOT NULL DEFAULT '',
                agent_device_id TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS campaign_dm_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id TEXT NOT NULL DEFAULT '',
                account_id TEXT NOT NULL DEFAULT '',
                lead_id TEXT NOT NULL DEFAULT '',
                lead_lookup_key TEXT NOT NULL DEFAULT '',
                lead_username_normalized TEXT NOT NULL DEFAULT '',
                selected_strategy TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT '',
                sent_at TEXT,
                confirmation_state TEXT NOT NULL DEFAULT '',
                failure_detail TEXT NOT NULL DEFAULT '',
                agent_device_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(campaign_id, account_id, lead_username_normalized)
            )
            """
        )
        for column_name in ACCOUNT_HEALTH_STRATEGY_COLUMNS:
            try:
                await db.execute(
                    f"""
                    ALTER TABLE account_health
                    ADD COLUMN {column_name} INTEGER NOT NULL DEFAULT 0
                    """
                )
            except aiosqlite.OperationalError as error:
                if f"duplicate column name: {column_name}" != str(error).strip().lower():
                    raise
        for statement in (
            "ALTER TABLE accounts ADD COLUMN agent_device_id TEXT",
            "ALTER TABLE proxies ADD COLUMN agent_device_id TEXT",
            "ALTER TABLE leads ADD COLUMN normalized_username TEXT",
            "ALTER TABLE leads ADD COLUMN source TEXT NOT NULL DEFAULT 'manual'",
            "ALTER TABLE leads ADD COLUMN created_at TEXT",
            "ALTER TABLE leads ADD COLUMN updated_at TEXT",
            "ALTER TABLE leads ADD COLUMN agent_device_id TEXT",
            "ALTER TABLE leads ADD COLUMN client_user_id TEXT",
            "ALTER TABLE messages ADD COLUMN title TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE messages ADD COLUMN created_at TEXT",
            "ALTER TABLE messages ADD COLUMN updated_at TEXT",
            "ALTER TABLE messages ADD COLUMN agent_device_id TEXT",
            "ALTER TABLE messages ADD COLUMN client_user_id TEXT",
            "ALTER TABLE workspace_settings ADD COLUMN agent_device_id TEXT",
            "ALTER TABLE workspace_settings ADD COLUMN client_user_id TEXT",
        ):
            try:
                await db.execute(statement)
            except aiosqlite.OperationalError as error:
                if "duplicate column name" not in str(error).strip().lower():
                    raise
        now = _utc_now()
        await db.execute(
            """
            UPDATE leads
            SET normalized_username = lower(replace(replace(trim(username), '@', ''), ' ', ''))
            WHERE normalized_username IS NULL OR trim(normalized_username) = ''
            """
        )
        await db.execute("UPDATE leads SET created_at = ? WHERE created_at IS NULL", (now,))
        await db.execute("UPDATE leads SET updated_at = ? WHERE updated_at IS NULL", (now,))
        await db.execute("UPDATE messages SET title = 'Mensaje ' || id WHERE trim(coalesce(title, '')) = ''")
        await db.execute("UPDATE messages SET created_at = ? WHERE created_at IS NULL", (now,))
        await db.execute("UPDATE messages SET updated_at = ? WHERE updated_at IS NULL", (now,))
        await db.execute("DROP INDEX IF EXISTS idx_leads_normalized_username")
        await db.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_leads_device_normalized_username
            ON leads (agent_device_id, client_user_id, normalized_username)
            WHERE normalized_username IS NOT NULL
            """
        )
        await db.execute("DROP INDEX IF EXISTS idx_leads_username")
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_leads_status_updated_at
            ON leads (agent_device_id, client_user_id, status, updated_at DESC)
            """
        )
        try:
            await db.execute(
                """
                ALTER TABLE account_health_events
                ADD COLUMN strategy TEXT NOT NULL DEFAULT ''
                """
            )
        except aiosqlite.OperationalError as error:
            if "duplicate column name: strategy" != str(error).strip().lower():
                raise
        for column_name in ("failure_class", "evidence_source", "current_url", "lead_username"):
            try:
                await db.execute(
                    f"""
                    ALTER TABLE account_health_events
                    ADD COLUMN {column_name} TEXT NOT NULL DEFAULT ''
                    """
                )
            except aiosqlite.OperationalError as error:
                if f"duplicate column name: {column_name}" != str(error).strip().lower():
                    raise
        try:
            await db.execute(
                """
                ALTER TABLE campaign_dm_attempts
                ADD COLUMN lead_lookup_key TEXT NOT NULL DEFAULT ''
                """
            )
        except aiosqlite.OperationalError as error:
            if "duplicate column name: lead_lookup_key" != str(error).strip().lower():
                raise
        await db.execute(
            """
            UPDATE campaign_dm_attempts
            SET lead_lookup_key = CASE
                WHEN TRIM(COALESCE(lead_id, '')) <> '' THEN 'id:' || TRIM(lead_id)
                WHEN TRIM(COALESCE(lead_username_normalized, '')) <> '' THEN 'user:' || TRIM(lead_username_normalized)
                ELSE ''
            END
            WHERE TRIM(COALESCE(lead_lookup_key, '')) = ''
            """
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_local_accounts_proxy_id
            ON local_accounts (assigned_proxy_id)
            """
        )
        try:
            await db.execute(
                """
                ALTER TABLE local_proxies
                ADD COLUMN owned_by_account_id INTEGER DEFAULT NULL REFERENCES local_accounts(id) ON DELETE SET NULL
                """
            )
        except aiosqlite.OperationalError as error:
            if "duplicate column name: owned_by_account_id" != str(error).strip().lower():
                raise
        try:
            await db.execute(
                """
                ALTER TABLE local_proxies
                ADD COLUMN deleted_at TEXT DEFAULT NULL
                """
            )
        except aiosqlite.OperationalError as error:
            if "duplicate column name: deleted_at" != str(error).strip().lower():
                raise
        try:
            await db.execute(
                """
                ALTER TABLE local_proxies
                ADD COLUMN is_pool_proxy INTEGER NOT NULL DEFAULT 0
                """
            )
        except aiosqlite.OperationalError as error:
            if "duplicate column name: is_pool_proxy" != str(error).strip().lower():
                raise
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_local_proxies_deleted_at
            ON local_proxies (deleted_at)
            """
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_local_proxies_owned_by_account_id
            ON local_proxies (owned_by_account_id)
            """
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_local_accounts_updated_at
            ON local_accounts (updated_at DESC)
            """
        )
        try:
            await db.execute(
                """
                ALTER TABLE local_accounts
                ADD COLUMN deleted_at TEXT DEFAULT NULL
                """
            )
        except aiosqlite.OperationalError as error:
            if "duplicate column name: deleted_at" != str(error).strip().lower():
                raise
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_local_accounts_deleted_at
            ON local_accounts (deleted_at)
            """
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_account_login_events_account_id
            ON account_login_events (account_id, created_at DESC)
            """
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_account_health_events_account_id
            ON account_health_events (account_id, created_at DESC)
            """
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_account_dm_attempts_account_id
            ON account_dm_attempts (account_id, created_at DESC, id DESC)
            """
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_campaign_dm_attempts_lookup
            ON campaign_dm_attempts (campaign_id, account_id, lead_username_normalized, updated_at DESC, id DESC)
            """
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_campaign_dm_attempts_lead_lookup
            ON campaign_dm_attempts (campaign_id, account_id, lead_lookup_key, updated_at DESC, id DESC)
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS warmup_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                duration_minutes INTEGER NOT NULL,
                likes_per_account INTEGER NOT NULL,
                follows_per_account INTEGER NOT NULL,
                failure_threshold INTEGER NOT NULL,
                behavior_config TEXT,
                agent_device_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS warmup_account_targets (
                warmup_settings_id INTEGER NOT NULL REFERENCES warmup_settings(id) ON DELETE CASCADE,
                account_id INTEGER NOT NULL REFERENCES local_accounts(id) ON DELETE CASCADE,
                sort_order INTEGER NOT NULL,
                agent_device_id TEXT,
                created_at TEXT NOT NULL,
                PRIMARY KEY (warmup_settings_id, account_id)
            )
            """
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_warmup_account_targets_sort
            ON warmup_account_targets (warmup_settings_id, sort_order, account_id)
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS warmup_activity_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT,
                level TEXT NOT NULL DEFAULT 'info',
                event_type TEXT NOT NULL DEFAULT 'info',
                account_id INTEGER REFERENCES local_accounts(id) ON DELETE SET NULL,
                account_username TEXT NOT NULL DEFAULT '',
                message TEXT NOT NULL,
                agent_device_id TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_warmup_activity_events_created_at
            ON warmup_activity_events (created_at DESC, id DESC)
            """
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_warmup_activity_events_run_id
            ON warmup_activity_events (run_id, id DESC)
            """
        )
        for statement in (
            "ALTER TABLE local_proxies ADD COLUMN agent_device_id TEXT",
            "ALTER TABLE local_proxies ADD COLUMN client_user_id TEXT",
            "ALTER TABLE local_proxies ADD COLUMN protocol TEXT NOT NULL DEFAULT 'http'",
            "ALTER TABLE local_proxies ADD COLUMN label TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE local_proxies ADD COLUMN timezone_id TEXT",
            "ALTER TABLE local_proxies ADD COLUMN country_code TEXT",
            "ALTER TABLE local_proxies ADD COLUMN country_name TEXT",
            "ALTER TABLE local_proxies ADD COLUMN region_name TEXT",
            "ALTER TABLE local_proxies ADD COLUMN city TEXT",
            "ALTER TABLE local_proxies ADD COLUMN resolved_ip TEXT",
            "ALTER TABLE local_proxies ADD COLUMN timezone_source TEXT",
            "ALTER TABLE local_proxies ADD COLUMN timezone_resolved_at TEXT",
            "ALTER TABLE local_proxies ADD COLUMN is_pool_proxy INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE local_accounts ADD COLUMN account_uuid TEXT",
            "ALTER TABLE local_accounts ADD COLUMN client_user_id TEXT",
            "ALTER TABLE local_accounts ADD COLUMN last_login_error_code TEXT",
            "ALTER TABLE local_accounts ADD COLUMN user_agent TEXT",
            "ALTER TABLE local_accounts ADD COLUMN locale TEXT",
            "ALTER TABLE local_accounts ADD COLUMN timezone_id TEXT",
            "ALTER TABLE local_accounts ADD COLUMN session_cookies TEXT",
            "ALTER TABLE local_accounts ADD COLUMN cookies_extracted_at TEXT",
            "ALTER TABLE local_accounts ADD COLUMN session_storage_state TEXT",
            "ALTER TABLE local_accounts ADD COLUMN session_state_extracted_at TEXT",
            "ALTER TABLE local_accounts ADD COLUMN runtime_user_agent TEXT",
            "ALTER TABLE local_accounts ADD COLUMN runtime_locale TEXT",
            "ALTER TABLE local_accounts ADD COLUMN runtime_timezone_id TEXT",
            "ALTER TABLE local_accounts ADD COLUMN runtime_fingerprint_checked_at TEXT",
            "ALTER TABLE local_accounts ADD COLUMN agent_device_id TEXT",
            "ALTER TABLE local_accounts ADD COLUMN profile_key TEXT",
            "ALTER TABLE local_accounts ADD COLUMN last_seen_agent_at TEXT",
            "ALTER TABLE local_accounts ADD COLUMN last_seen_agent_version TEXT",
            "ALTER TABLE local_accounts ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1",
            f"ALTER TABLE local_accounts ADD COLUMN health_score INTEGER NOT NULL DEFAULT {DEFAULT_ACCOUNT_HEALTH_SCORE}",
            "ALTER TABLE local_accounts ADD COLUMN cooldown_until TEXT",
            "ALTER TABLE local_accounts ADD COLUMN cooldown_reason TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE local_accounts ADD COLUMN restriction_count INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE local_accounts ADD COLUMN last_restriction_type TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE local_accounts ADD COLUMN last_restriction_at TEXT",
            "ALTER TABLE local_accounts ADD COLUMN restricted_until TEXT",
            "ALTER TABLE local_accounts ADD COLUMN last_dm_sent_at TEXT",
            "ALTER TABLE local_accounts ADD COLUMN daily_dm_count INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE local_accounts ADD COLUMN last_reset_date TEXT",
            "ALTER TABLE warmup_settings ADD COLUMN behavior_config TEXT",
            "ALTER TABLE warmup_settings ADD COLUMN agent_device_id TEXT",
            "ALTER TABLE warmup_account_targets ADD COLUMN agent_device_id TEXT",
            "ALTER TABLE warmup_activity_events ADD COLUMN agent_device_id TEXT",
            "ALTER TABLE account_login_events ADD COLUMN agent_device_id TEXT",
            "ALTER TABLE account_health ADD COLUMN agent_device_id TEXT",
            "ALTER TABLE account_dm_attempts ADD COLUMN agent_device_id TEXT",
            "ALTER TABLE account_health_events ADD COLUMN agent_device_id TEXT",
            "ALTER TABLE campaign_dm_attempts ADD COLUMN agent_device_id TEXT",
        ):
            try:
                await db.execute(statement)
            except aiosqlite.OperationalError as error:
                if "duplicate column name" not in str(error).strip().lower():
                    raise
        await db.execute(
            """
            UPDATE local_accounts
            SET restricted_until = cooldown_until
            WHERE restricted_until IS NULL
              AND cooldown_until IS NOT NULL
            """
        )
        await db.execute(
            f"""
            INSERT INTO account_health (
                account_id,
                dm_success_rate,
                restriction_streak,
                last_restriction_at,
                recommended_max_daily_dms,
                agent_device_id,
                created_at
            )
            SELECT
                id,
                1.0,
                CASE WHEN restriction_count > 0 THEN 1 ELSE 0 END,
                last_restriction_at,
                {DEFAULT_RECOMMENDED_MAX_DAILY_DMS},
                agent_device_id,
                COALESCE(created_at, CURRENT_TIMESTAMP)
            FROM local_accounts
            WHERE agent_device_id = ?
              AND deleted_at IS NULL
            ON CONFLICT(account_id) DO NOTHING
            """,
            (get_current_device_id(),),
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_local_accounts_account_uuid
            ON local_accounts (account_uuid)
            """
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_local_accounts_client_user_id
            ON local_accounts (client_user_id)
            """
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_local_proxies_client_user_id
            ON local_proxies (client_user_id)
            """
        )
        await _ensure_agent_device_columns(db)
        await _claim_unassigned_rows_for_current_device(db)
        await _purge_other_device_rows(db)
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_local_accounts_agent_device_id
            ON local_accounts (agent_device_id, deleted_at, updated_at DESC)
            """
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_local_proxies_agent_device_id
            ON local_proxies (agent_device_id, deleted_at)
            """
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_leads_agent_device_id
            ON leads (agent_device_id, status, updated_at DESC)
            """
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_messages_agent_device_id
            ON messages (agent_device_id, updated_at DESC)
            """
        )
        await db.commit()


async def _get_local_proxy_row(
    db: aiosqlite.Connection,
    proxy_id: int,
    *,
    include_deleted: bool = False,
) -> Optional[aiosqlite.Row]:
    query = "SELECT * FROM local_proxies WHERE agent_device_id = ? AND client_user_id = ? AND id = ?"
    if not include_deleted:
        query += " AND deleted_at IS NULL"
    cursor = await db.execute(query, _current_device_params(get_current_client_user_id(), proxy_id))
    return await cursor.fetchone()


async def _get_local_proxy_row_by_key(
    db: aiosqlite.Connection,
    host: str,
    port: int,
    username: str,
    *,
    include_deleted: bool = False,
) -> Optional[aiosqlite.Row]:
    query = """
        SELECT *
        FROM local_proxies
        WHERE agent_device_id = ?
          AND client_user_id = ?
          AND host = ?
          AND port = ?
          AND username = ?
    """
    if not include_deleted:
        query += " AND deleted_at IS NULL"
    cursor = await db.execute(query, _current_device_params(get_current_client_user_id(), host, port, username))
    return await cursor.fetchone()


def _extract_account_proxy_values(values: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    proxy_payload = values.get("proxy")
    if isinstance(proxy_payload, dict):
        source = proxy_payload
        row_number = values.get("row_number") or values.get("rowNumber")
    else:
        source = {
            "host": values.get("host"),
            "port": values.get("port"),
            "username": values.get("proxy_username"),
            "password": values.get("proxy_password"),
        }
        row_number = values.get("row_number") or values.get("rowNumber")

    host, protocol, parsed_port = split_proxy_endpoint(
        source.get("host") or "",
        source.get("protocol"),
    )
    port_value = source.get("port") or parsed_port
    username = (source.get("username") or "").strip()
    password = source.get("password") or ""
    has_proxy_data = bool(host or port_value not in (None, "") or username or password)

    if not has_proxy_data:
        return None

    if not host:
        raise LocalValidationError("Proxy host/IP is required when proxy fields are provided.")

    try:
        port = int(port_value)
    except (TypeError, ValueError) as exc:
        raise LocalValidationError("Port must be a whole number between 1 and 65535.") from exc

    if port < 1 or port > 65535:
        raise LocalValidationError("Port must be a whole number between 1 and 65535.")

    payload: Dict[str, Any] = {
        "host": host,
        "port": port,
        "username": username,
        "password": password,
        "protocol": protocol,
    }
    if row_number not in (None, ""):
        payload["row_number"] = row_number
    return payload


async def _insert_local_proxy_row(
    db: aiosqlite.Connection,
    *,
    host: str,
    port: int,
    username: str,
    password: str,
    protocol: str,
    timezone_id: Optional[str],
    country_code: Optional[str],
    country_name: Optional[str],
    region_name: Optional[str],
    city: Optional[str],
    resolved_ip: Optional[str],
    timezone_source: Optional[str],
    timezone_resolved_at: Optional[str],
    owned_by_account_id: Optional[int],
    now: str,
    is_pool_proxy: bool = False,
) -> int:
    existing = await _get_local_proxy_row_by_key(
        db,
        host,
        port,
        username,
        include_deleted=True,
    )
    if existing is not None:
        if existing["deleted_at"] is None:
            raise LocalValidationError("That proxy already exists in local storage.")
        await db.execute(
            """
            UPDATE local_proxies
            SET password = ?,
                protocol = ?,
                timezone_id = ?,
                country_code = ?,
                country_name = ?,
                region_name = ?,
                city = ?,
                resolved_ip = ?,
                timezone_source = ?,
                timezone_resolved_at = ?,
                owned_by_account_id = ?,
                is_pool_proxy = ?,
                agent_device_id = ?,
                client_user_id = ?,
                deleted_at = NULL,
                updated_at = ?
            WHERE agent_device_id = ? AND id = ?
            """,
            (
                password,
                protocol or "http",
                timezone_id,
                country_code,
                country_name,
                region_name,
                city,
                resolved_ip,
                timezone_source,
                timezone_resolved_at,
                owned_by_account_id,
                int(bool(is_pool_proxy)),
                get_current_device_id(),
                get_current_client_user_id() or None,
                now,
                get_current_device_id(),
                int(existing["id"]),
            ),
        )
        return int(existing["id"])

    cursor = await db.execute(
        """
        INSERT INTO local_proxies (
            host,
            port,
            username,
            password,
            protocol,
            timezone_id,
            country_code,
            country_name,
            region_name,
            city,
            resolved_ip,
            timezone_source,
            timezone_resolved_at,
            owned_by_account_id,
            is_pool_proxy,
            agent_device_id,
            deleted_at,
            created_at,
            updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
        """,
        (
            host,
            port,
            username,
            password,
            protocol or "http",
            timezone_id,
            country_code,
            country_name,
            region_name,
            city,
            resolved_ip,
            timezone_source,
            timezone_resolved_at,
            owned_by_account_id,
            int(bool(is_pool_proxy)),
            get_current_device_id(),
            get_current_client_user_id() or None,
            now,
            now,
        ),
    )
    return int(cursor.lastrowid)


async def _get_local_account_row(
    db: aiosqlite.Connection,
    account_id: int,
    *,
    include_deleted: bool = False,
) -> Optional[aiosqlite.Row]:
    query = "SELECT * FROM local_accounts WHERE agent_device_id = ? AND client_user_id = ? AND id = ?"
    if not include_deleted:
        query += " AND deleted_at IS NULL"
    cursor = await db.execute(query, _current_device_params(get_current_client_user_id(), account_id))
    return await cursor.fetchone()


async def _get_local_account_row_by_username(
    db: aiosqlite.Connection,
    normalized_username: str,
    *,
    include_deleted: bool = False,
) -> Optional[aiosqlite.Row]:
    query = """
        SELECT *
        FROM local_accounts
        WHERE agent_device_id = ?
          AND client_user_id = ?
          AND normalized_username = ?
    """
    if not include_deleted:
        query += " AND deleted_at IS NULL"
    cursor = await db.execute(query, _current_device_params(get_current_client_user_id(), normalized_username))
    return await cursor.fetchone()


async def _get_account_health_row(
    db: aiosqlite.Connection,
    account_id: int,
) -> Optional[aiosqlite.Row]:
    cursor = await db.execute(
        """
        SELECT *
        FROM account_health
        WHERE agent_device_id = ?
          AND account_id = ?
        """,
        _current_device_params(account_id),
    )
    return await cursor.fetchone()


async def _ensure_account_health_row(
    db: aiosqlite.Connection,
    account_id: int,
) -> aiosqlite.Row:
    await db.execute(
        """
        INSERT INTO account_health (
            account_id,
            dm_success_rate,
            restriction_streak,
            last_restriction_at,
            recommended_max_daily_dms,
            agent_device_id,
            created_at
        ) VALUES (?, 1.0, 0, NULL, ?, ?, ?)
        ON CONFLICT(account_id) DO NOTHING
        """,
        (
            account_id,
            DEFAULT_RECOMMENDED_MAX_DAILY_DMS,
            get_current_device_id(),
            _utc_now(),
        ),
    )
    row = await _get_account_health_row(db, account_id)
    if row is None:
        raise LocalNotFoundError("Account health row could not be loaded.")
    return row


async def _resolve_account_day_reset_date(
    db: aiosqlite.Connection,
    account_row: aiosqlite.Row,
) -> str:
    proxy_timezone_id = ""
    assigned_proxy_id = account_row["assigned_proxy_id"]
    if assigned_proxy_id:
        proxy_row = await _get_local_proxy_row(db, int(assigned_proxy_id))
        if proxy_row is not None:
            proxy_timezone_id = _stringify(proxy_row["timezone_id"])
    resolved_timezone_id = resolve_runtime_timezone_id(
        account_row["timezone_id"],
        proxy_timezone_id,
    )
    return _today_for_timezone(resolved_timezone_id)


async def _ensure_account_daily_dm_state(
    db: aiosqlite.Connection,
    account_row: aiosqlite.Row,
) -> tuple[str, int]:
    current_reset_date = await _resolve_account_day_reset_date(db, account_row)
    existing_reset_date = _stringify(account_row["last_reset_date"])
    current_daily_count = max(0, int(account_row["daily_dm_count"] or 0))

    if existing_reset_date == current_reset_date:
        return current_reset_date, current_daily_count

    await db.execute(
        """
        UPDATE local_accounts
        SET daily_dm_count = 0,
            last_reset_date = ?,
            updated_at = ?
        WHERE agent_device_id = ? AND id = ? AND deleted_at IS NULL
        """,
        (
            current_reset_date,
            _utc_now(),
            get_current_device_id(),
            int(account_row["id"]),
        ),
    )
    return current_reset_date, 0


async def _record_account_dm_attempt_event(
    db: aiosqlite.Connection,
    *,
    account_id: int,
    was_success: bool,
    was_restricted: bool,
    restriction_type: str,
    status_detail: str,
    created_at: str,
) -> None:
    await db.execute(
        """
        INSERT INTO account_dm_attempts (
            account_id,
            was_success,
            was_restricted,
            restriction_type,
            status_detail,
            agent_device_id,
            created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            account_id,
            int(bool(was_success)),
            int(bool(was_restricted)),
            restriction_type.strip(),
            status_detail.strip(),
            get_current_device_id(),
            created_at,
        ),
    )
    await db.execute(
        """
        DELETE FROM account_dm_attempts
        WHERE agent_device_id = ?
          AND account_id = ?
          AND id NOT IN (
              SELECT id
              FROM account_dm_attempts
              WHERE agent_device_id = ?
                AND account_id = ?
              ORDER BY id DESC
              LIMIT ?
          )
        """,
        (
            get_current_device_id(),
            account_id,
            get_current_device_id(),
            account_id,
            ACCOUNT_DM_ATTEMPT_HISTORY_LIMIT,
        ),
    )


async def _calculate_account_dm_success_rate(
    db: aiosqlite.Connection,
    account_id: int,
) -> float:
    cursor = await db.execute(
        """
        SELECT was_success
        FROM account_dm_attempts
        WHERE agent_device_id = ?
          AND account_id = ?
        ORDER BY id DESC
        LIMIT ?
        """,
        (
            get_current_device_id(),
            account_id,
            ACCOUNT_DM_SUCCESS_WINDOW,
        ),
    )
    rows = await cursor.fetchall()
    if not rows:
        return 1.0
    successes = sum(int(row["was_success"] or 0) for row in rows)
    return successes / len(rows)


async def _sync_account_health_rollup(
    db: aiosqlite.Connection,
    *,
    account_id: int,
    restriction_streak: Optional[int] = None,
    last_restriction_at: Optional[str] = None,
) -> aiosqlite.Row:
    existing = await _ensure_account_health_row(db, account_id)
    resolved_restriction_streak = max(
        0,
        int(existing["restriction_streak"] if restriction_streak is None else restriction_streak),
    )
    resolved_last_restriction_at = (
        existing["last_restriction_at"] if last_restriction_at is None else last_restriction_at
    )
    dm_success_rate = await _calculate_account_dm_success_rate(db, account_id)
    recommended_max_daily_dms = _recommended_max_daily_dms(
        dm_success_rate,
        resolved_restriction_streak,
    )
    await db.execute(
        """
        UPDATE account_health
        SET dm_success_rate = ?,
            restriction_streak = ?,
            last_restriction_at = ?,
            recommended_max_daily_dms = ?
        WHERE agent_device_id = ? AND account_id = ?
        """,
        (
            dm_success_rate,
            resolved_restriction_streak,
            resolved_last_restriction_at,
            recommended_max_daily_dms,
            get_current_device_id(),
            account_id,
        ),
    )
    row = await _get_account_health_row(db, account_id)
    if row is None:
        raise LocalNotFoundError("Account health rollup could not be loaded.")
    return row


async def _increment_account_strategy_metrics(
    db: aiosqlite.Connection,
    *,
    account_id: int,
    strategy: str,
    was_success: bool,
) -> None:
    columns = _strategy_metric_columns(strategy)
    if columns is None:
        return

    attempt_column, success_column = columns
    await db.execute(
        f"""
        UPDATE account_health
        SET {attempt_column} = COALESCE({attempt_column}, 0) + 1,
            {success_column} = COALESCE({success_column}, 0) + ?
        WHERE agent_device_id = ? AND account_id = ?
        """,
        (
            1 if was_success else 0,
            get_current_device_id(),
            account_id,
        ),
    )


async def _ensure_local_account_runtime_paths(
    db: aiosqlite.Connection, row: aiosqlite.Row
) -> aiosqlite.Row:
    profile_path, session_state_path, cookies_path = _default_local_account_paths(
        row["normalized_username"],
        row["profile_key"] or "",
    )
    needs_update = (
        row["browser_profile_path"] != profile_path
        or row["session_state_path"] != session_state_path
        or row["cookies_path"] != cookies_path
    )
    if not needs_update:
        return row

    if row["browser_profile_path"] and row["browser_profile_path"] != profile_path:
        LOGGER.info(
            "Normalizing managed Chrome profile path for account %s: %s -> %s",
            row["id"],
            row["browser_profile_path"],
            profile_path,
        )
    await db.execute(
        """
        UPDATE local_accounts
        SET browser_profile_path = ?,
            session_state_path = ?,
            cookies_path = ?,
            updated_at = ?
        WHERE agent_device_id = ? AND id = ? AND deleted_at IS NULL
        """,
        (profile_path, session_state_path, cookies_path, _utc_now(), get_current_device_id(), row["id"]),
    )
    cursor = await db.execute(
        "SELECT * FROM local_accounts WHERE agent_device_id = ? AND id = ? AND deleted_at IS NULL",
        _current_device_params(row["id"]),
    )
    refreshed = await cursor.fetchone()
    assert refreshed is not None
    return refreshed


async def _ensure_proxy_exists(
    db: aiosqlite.Connection, assigned_proxy_id: Optional[int]
) -> Optional[int]:
    if assigned_proxy_id in (None, "", 0):
        return None

    try:
        proxy_id = int(assigned_proxy_id)
    except (TypeError, ValueError) as exc:
        raise LocalValidationError("Assigned proxy must be a valid local proxy ID.") from exc

    proxy_row = await _get_local_proxy_row(db, proxy_id)
    if not proxy_row:
        raise LocalValidationError("Selected proxy is not available in local storage.")

    return proxy_id


async def get_account_by_proxy_id(
    db: aiosqlite.Connection,
    proxy_id: Optional[int],
    exclude_account_id: Optional[int] = None,
) -> Optional[aiosqlite.Row]:
    if proxy_id in (None, "", 0):
        return None

    query = """
        SELECT *
        FROM local_accounts
        WHERE agent_device_id = ?
          AND client_user_id = ?
          AND assigned_proxy_id = ?
          AND deleted_at IS NULL
    """
    params: List[Any] = [get_current_device_id(), get_current_client_user_id(), int(proxy_id)]
    if exclude_account_id is not None:
        query += " AND id <> ?"
        params.append(int(exclude_account_id))
    query += " ORDER BY id ASC LIMIT 1"
    cursor = await db.execute(query, params)
    return await cursor.fetchone()


async def get_proxy_for_account(db: aiosqlite.Connection, account_id: int) -> Optional[Dict[str, Any]]:
    cursor = await db.execute(
        """
        SELECT p.*
        FROM local_accounts a
        JOIN local_proxies p
          ON p.id = a.assigned_proxy_id
         AND p.deleted_at IS NULL
         AND p.agent_device_id = a.agent_device_id
        WHERE a.id = ?
          AND a.agent_device_id = ?
          AND a.deleted_at IS NULL
        LIMIT 1
        """,
        (account_id, get_current_device_id()),
    )
    row = await cursor.fetchone()
    return dict(row) if row else None


async def _fetch_local_account_public_rows(
    db: aiosqlite.Connection, account_ids: Optional[List[int]] = None
) -> List[Dict[str, Any]]:
    query = """
        SELECT
            a.id,
            a.instagram_username,
            a.normalized_username,
            a.account_uuid,
            a.assigned_proxy_id,
            a.is_active,
            a.login_status,
            a.status_detail,
            a.login_job_state,
            a.login_requested_at,
            a.last_login_attempt_at,
            a.last_login_result_at,
            a.last_login_error_code,
            a.user_agent,
            a.locale,
            a.timezone_id,
            a.runtime_user_agent,
            a.runtime_locale,
            a.runtime_timezone_id,
            a.runtime_fingerprint_checked_at,
            a.session_cookies,
            a.cookies_extracted_at,
            a.session_storage_state,
            a.session_state_extracted_at,
            a.profile_key,
            a.browser_profile_path,
            a.session_state_path,
            a.cookies_path,
            a.health_score,
            a.cooldown_until,
            a.cooldown_reason,
            a.restriction_count,
            a.last_restriction_type,
            a.last_restriction_at,
            a.restricted_until,
            a.last_dm_sent_at,
            a.daily_dm_count,
            a.last_reset_date,
            h.dm_success_rate,
            h.restriction_streak,
            h.recommended_max_daily_dms,
            h.attempts_profile_message,
            h.success_profile_message,
            h.attempts_story_reply,
            h.success_story_reply,
            h.attempts_story_highlight_reply,
            h.success_story_highlight_reply,
            a.created_at,
            a.updated_at,
            p.timezone_id AS proxy_timezone_id,
            p.owned_by_account_id AS proxy_owned_by_account_id,
            p.is_pool_proxy AS proxy_is_pool_proxy,
            CASE WHEN a.password <> '' THEN 1 ELSE 0 END AS has_password,
            CASE WHEN a.secret_totp IS NOT NULL AND a.secret_totp <> '' THEN 1 ELSE 0 END AS has_totp,
            CASE
                WHEN p.id IS NULL THEN ''
                WHEN p.username <> '' THEN p.host || ':' || p.port || ' (' || p.username || ')'
                ELSE p.host || ':' || p.port
            END AS assigned_proxy_label
        FROM local_accounts a
        LEFT JOIN local_proxies p
          ON p.id = a.assigned_proxy_id
         AND p.agent_device_id = a.agent_device_id
         AND p.deleted_at IS NULL
        LEFT JOIN account_health h
          ON h.account_id = a.id
         AND h.agent_device_id = a.agent_device_id
    """
    params: List[Any] = [get_current_device_id(), get_current_client_user_id()]
    where_clauses = ["a.agent_device_id = ?", "a.client_user_id = ?", "a.deleted_at IS NULL"]
    if account_ids:
        placeholders = ", ".join("?" for _ in account_ids)
        where_clauses.append(f"a.id IN ({placeholders})")
        params.extend(account_ids)
    query += " WHERE " + " AND ".join(where_clauses)
    query += " ORDER BY a.updated_at DESC, a.id DESC"
    cursor = await db.execute(query, params)
    rows = await cursor.fetchall()
    return [_map_local_account_public(row) for row in rows]


async def _fetch_local_proxy_public_rows(db: aiosqlite.Connection) -> List[Dict[str, Any]]:
    cursor = await db.execute(
        """
        SELECT
            p.id,
            p.host,
            p.port,
            p.username,
            p.protocol,
            p.timezone_id,
            p.country_code,
            p.country_name,
            p.region_name,
            p.city,
            p.resolved_ip,
            p.timezone_source,
            p.timezone_resolved_at,
            p.owned_by_account_id,
            p.is_pool_proxy,
            p.created_at,
            p.updated_at,
            CASE WHEN p.password <> '' THEN 1 ELSE 0 END AS has_password,
            COUNT(a.id) AS assigned_account_count
        FROM local_proxies p
        LEFT JOIN local_accounts a
          ON a.assigned_proxy_id = p.id
         AND a.agent_device_id = p.agent_device_id
         AND a.deleted_at IS NULL
        WHERE p.agent_device_id = ?
          AND p.deleted_at IS NULL
        GROUP BY p.id
        ORDER BY p.host ASC, p.port ASC, p.username ASC
        """,
        (get_current_device_id(), get_current_client_user_id()),
    )
    rows = await cursor.fetchall()
    return [_map_local_proxy_public(row) for row in rows]


async def list_local_accounts(account_ids: Optional[List[int]] = None) -> List[Dict[str, Any]]:
    async with _connect() as db:
        return await _fetch_local_account_public_rows(db, account_ids)


async def list_local_account_statuses(account_ids: Optional[List[int]] = None) -> List[Dict[str, Any]]:
    rows = await list_local_accounts(account_ids)
    return [
        {
            "account_id": row["id"],
            "login_status": row["login_status"],
            "status_detail": row["status_detail"],
            "login_job_state": row["login_job_state"],
            "login_requested_at": row["login_requested_at"],
            "last_login_attempt_at": row["last_login_attempt_at"],
            "last_login_result_at": row["last_login_result_at"],
            "health_score": row.get("health_score", DEFAULT_ACCOUNT_HEALTH_SCORE),
            "cooldown_until": row.get("cooldown_until"),
            "cooldown_reason": row.get("cooldown_reason", ""),
            "in_cooldown": bool(row.get("in_cooldown")),
            "cooldown_remaining_seconds": int(row.get("cooldown_remaining_seconds") or 0),
            "restriction_count": int(row.get("restriction_count") or 0),
            "last_restriction_type": row.get("last_restriction_type") or "",
            "last_restriction_at": row.get("last_restriction_at"),
            "restricted_until": row.get("restricted_until"),
            "last_dm_sent_at": row.get("last_dm_sent_at"),
            "daily_dm_count": int(row.get("daily_dm_count") or 0),
            "last_reset_date": row.get("last_reset_date"),
            "dm_success_rate": float(row.get("dm_success_rate") or 1.0),
            "restriction_streak": int(row.get("restriction_streak") or 0),
            "recommended_max_daily_dms": int(
                row.get("recommended_max_daily_dms") or DEFAULT_RECOMMENDED_MAX_DAILY_DMS
            ),
            **{
                column_name: int(row.get(column_name) or 0)
                for column_name in ACCOUNT_HEALTH_STRATEGY_COLUMNS
            },
        }
        for row in rows
    ]


async def list_local_account_ids() -> List[int]:
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT id FROM local_accounts WHERE agent_device_id = ? AND deleted_at IS NULL ORDER BY id ASC",
            (get_current_device_id(),),
        )
        rows = await cursor.fetchall()
    return [row["id"] for row in rows]


async def get_warmup_settings() -> Dict[str, Any]:
    async with _connect() as db:
        cursor = await db.execute(
            """
            SELECT *
            FROM warmup_settings
            WHERE agent_device_id = ?
              AND id = ?
            """,
            _current_device_params(WARMUP_SETTINGS_ROW_ID),
        )
        settings_row = await cursor.fetchone()

        account_cursor = await db.execute(
            """
            SELECT account_id
            FROM warmup_account_targets
            WHERE agent_device_id = ?
              AND warmup_settings_id = ?
            ORDER BY sort_order ASC, account_id ASC
            """,
            _current_device_params(WARMUP_SETTINGS_ROW_ID),
        )
        account_rows = await account_cursor.fetchall()

    account_ids = [int(row["account_id"]) for row in account_rows]
    return {
        "exists": settings_row is not None,
        "settings": _map_warmup_settings(settings_row, account_ids),
    }


async def save_warmup_settings(values: Dict[str, Any]) -> Dict[str, Any]:
    normalized = _normalize_warmup_settings_payload(values)
    now = _utc_now()

    async with _connect() as db:
        placeholders = ",".join("?" for _ in normalized["account_ids"])
        cursor = await db.execute(
            f"""
            SELECT id
            FROM local_accounts
            WHERE deleted_at IS NULL
              AND agent_device_id = ?
              AND id IN ({placeholders})
            """,
            _current_device_params(*normalized["account_ids"]),
        )
        existing_rows = await cursor.fetchall()
        existing_ids = {int(row["id"]) for row in existing_rows}
        missing_ids = [account_id for account_id in normalized["account_ids"] if account_id not in existing_ids]
        if missing_ids:
            raise LocalValidationError(
                f"Some selected warmup accounts no longer exist locally: {', '.join(str(value) for value in missing_ids)}."
            )

        await db.execute(
            """
            INSERT INTO warmup_settings (
                id,
                duration_minutes,
                likes_per_account,
                follows_per_account,
                failure_threshold,
                behavior_config,
                agent_device_id,
                created_at,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                duration_minutes = excluded.duration_minutes,
                likes_per_account = excluded.likes_per_account,
                follows_per_account = excluded.follows_per_account,
                failure_threshold = excluded.failure_threshold,
                behavior_config = excluded.behavior_config,
                agent_device_id = excluded.agent_device_id,
                updated_at = excluded.updated_at
            """,
            (
                WARMUP_SETTINGS_ROW_ID,
                normalized["duration_minutes"],
                normalized["likes_per_account"],
                normalized["follows_per_account"],
                normalized["failure_threshold"],
                _json_dumps(normalized["behavior_engine"]),
                get_current_device_id(),
                now,
                now,
            ),
        )
        await db.execute(
            """
            DELETE FROM warmup_account_targets
            WHERE agent_device_id = ?
              AND warmup_settings_id = ?
            """,
            _current_device_params(WARMUP_SETTINGS_ROW_ID),
        )
        for index, account_id in enumerate(normalized["account_ids"]):
            await db.execute(
                """
                INSERT INTO warmup_account_targets (
                    warmup_settings_id,
                    account_id,
                    sort_order,
                    agent_device_id,
                    created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    WARMUP_SETTINGS_ROW_ID,
                    account_id,
                    index,
                    get_current_device_id(),
                    now,
                ),
            )
        await db.commit()

    saved = await get_warmup_settings()
    return saved["settings"]


async def add_warmup_activity_event(
    *,
    run_id: Optional[str] = None,
    level: str = "info",
    event_type: str = "info",
    account_id: Optional[int] = None,
    account_username: str = "",
    message: str,
) -> Dict[str, Any]:
    normalized_level = _stringify(level) or "info"
    normalized_event_type = _stringify(event_type) or "info"
    normalized_username = normalize_username(account_username)
    normalized_message = str(message or "").strip()
    if not normalized_message:
        raise LocalValidationError("Warmup activity message cannot be empty.")

    now = _utc_now()
    async with _connect() as db:
        cursor = await db.execute(
            """
            INSERT INTO warmup_activity_events (
                run_id,
                level,
                event_type,
                account_id,
                account_username,
                message,
                agent_device_id,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _stringify(run_id) or None,
                normalized_level,
                normalized_event_type,
                account_id,
                normalized_username,
                normalized_message,
                get_current_device_id(),
                now,
            ),
        )
        await db.execute(
            """
        DELETE FROM warmup_activity_events
            WHERE agent_device_id = ?
              AND id NOT IN (
                SELECT id
                FROM warmup_activity_events
                WHERE agent_device_id = ?
                ORDER BY id DESC
                LIMIT ?
            )
            """,
            (get_current_device_id(), get_current_device_id(), MAX_WARMUP_ACTIVITY_ROWS),
        )
        event_id = int(cursor.lastrowid or 0)
        event_cursor = await db.execute(
            """
            SELECT *
            FROM warmup_activity_events
            WHERE agent_device_id = ?
              AND id = ?
            """,
            _current_device_params(event_id),
        )
        row = await event_cursor.fetchone()
        await db.commit()

    if row is None:
        raise LocalNotFoundError("Warmup activity event could not be loaded after insert.")
    return _map_warmup_activity_event(row)


async def list_warmup_activity_events(limit: int = 250) -> List[Dict[str, Any]]:
    safe_limit = max(1, min(int(limit or 250), MAX_WARMUP_ACTIVITY_ROWS))
    async with _connect() as db:
        cursor = await db.execute(
            """
            SELECT *
            FROM warmup_activity_events
            WHERE agent_device_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (get_current_device_id(), safe_limit),
        )
        rows = await cursor.fetchall()

    return [_map_warmup_activity_event(row) for row in reversed(rows)]


async def get_local_account_runtime(account_id: int) -> Dict[str, Any]:
    async with _connect() as db:
        row = await _get_local_account_row(db, account_id)
        if not row:
            raise LocalNotFoundError("That local account no longer exists.")

        row = await _ensure_local_account_runtime_paths(db, row)
        proxy = None
        if row["assigned_proxy_id"]:
            proxy_row = await _get_local_proxy_row(db, row["assigned_proxy_id"])
            if proxy_row:
                proxy = {
                    "id": proxy_row["id"],
                    "host": proxy_row["host"],
                    "port": proxy_row["port"],
                    "username": proxy_row["username"],
                    "password": proxy_row["password"],
                    "protocol": proxy_row["protocol"] or "http",
                    "timezone_id": proxy_row["timezone_id"] or "",
                    "country_code": proxy_row["country_code"] or "",
                    "country_name": proxy_row["country_name"] or "",
                    "region_name": proxy_row["region_name"] or "",
                    "city": proxy_row["city"] or "",
                    "resolved_ip": proxy_row["resolved_ip"] or "",
                    "timezone_source": proxy_row["timezone_source"] or "",
                    "timezone_resolved_at": proxy_row["timezone_resolved_at"],
                }

        await db.commit()

        runtime_locale = normalize_spanish_locale(row["locale"])
        runtime_timezone_id = resolve_runtime_timezone_id(
            row["timezone_id"],
            (proxy or {}).get("timezone_id"),
        )
        health_row = await _ensure_account_health_row(db, int(row["id"]))
        await db.commit()
        health_snapshot = build_account_health_snapshot({**dict(row), **dict(health_row)})
        return attach_account_readiness(
            {
            "id": row["id"],
            "instagram_username": row["instagram_username"],
            "normalized_username": row["normalized_username"],
            "is_active": coerce_is_active(row["is_active"]),
            "password": row["password"],
            "secret_totp": row["secret_totp"] or "",
            "assigned_proxy_id": row["assigned_proxy_id"],
            "login_status": sanitize_login_status(row["login_status"]),
            "status_detail": row["status_detail"] or "",
            "login_job_state": sanitize_login_job_state(row["login_job_state"]),
            "login_requested_at": row["login_requested_at"],
            "last_login_attempt_at": row["last_login_attempt_at"],
            "last_login_result_at": row["last_login_result_at"],
            "last_login_error_code": row["last_login_error_code"] or "",
            "browser_profile_path": row["browser_profile_path"],
            "session_state_path": row["session_state_path"],
            "cookies_path": row["cookies_path"],
            "user_agent": row["user_agent"] or "",
            "locale": runtime_locale,
            "timezone_id": runtime_timezone_id,
            "runtime_user_agent": row["runtime_user_agent"] or "",
            "runtime_locale": normalize_spanish_locale(row["runtime_locale"]),
            "runtime_timezone_id": resolve_runtime_timezone_id(
                row["runtime_timezone_id"],
                (proxy or {}).get("timezone_id"),
            ),
            "runtime_fingerprint_checked_at": row["runtime_fingerprint_checked_at"],
            "session_cookies": _json_loads(row["session_cookies"]),
            "cookies_extracted_at": row["cookies_extracted_at"],
            "session_storage_state": _json_loads(row["session_storage_state"]),
            "session_state_extracted_at": row["session_state_extracted_at"],
            "agent_device_id": row["agent_device_id"] or "",
            "profile_key": row["profile_key"]
            or resolve_account_storage_key(username=row["normalized_username"] or ""),
            "last_seen_agent_at": row["last_seen_agent_at"],
            "last_seen_agent_version": row["last_seen_agent_version"] or "",
            "proxy": proxy,
            **health_snapshot,
            }
        )


async def get_local_account_record(account_id: int) -> Dict[str, Any]:
    async with _connect() as db:
        row = await _get_local_account_row(db, account_id)
        if not row:
            raise LocalNotFoundError("That local account no longer exists.")
        return dict(row)


async def get_local_account_record_by_username(username: str) -> Dict[str, Any]:
    normalized_username = normalize_username(username)
    if not normalized_username:
        raise LocalValidationError("Instagram username is required.")

    async with _connect() as db:
        row = await _get_local_account_row_by_username(db, normalized_username)
        if not row:
            raise LocalNotFoundError("That local account no longer exists.")
        return dict(row)


async def get_local_account_runtime_by_username(username: str) -> Dict[str, Any]:
    normalized_username = normalize_username(username)
    if not normalized_username:
        raise LocalValidationError("Instagram username is required.")

    async with _connect() as db:
        row = await _get_local_account_row_by_username(db, normalized_username)
        if not row:
            raise LocalNotFoundError("That local account no longer exists.")
        row_with_paths = await _ensure_local_account_runtime_paths(db, row)
        proxy = await get_proxy_for_account(db, int(row_with_paths["id"]))
        health_row = await _ensure_account_health_row(db, int(row_with_paths["id"]))
        await db.commit()
        health_snapshot = build_account_health_snapshot({**dict(row_with_paths), **dict(health_row)})

        return attach_account_readiness(
            {
            "id": row_with_paths["id"],
            "instagram_username": row_with_paths["instagram_username"],
            "normalized_username": row_with_paths["normalized_username"],
            "is_active": coerce_is_active(row_with_paths["is_active"]),
            "password": row_with_paths["password"],
            "secret_totp": row_with_paths["secret_totp"] or "",
            "assigned_proxy_id": row_with_paths["assigned_proxy_id"],
            "login_status": sanitize_login_status(row_with_paths["login_status"]),
            "status_detail": row_with_paths["status_detail"] or "",
            "login_job_state": sanitize_login_job_state(row_with_paths["login_job_state"]),
            "login_requested_at": row_with_paths["login_requested_at"],
            "last_login_attempt_at": row_with_paths["last_login_attempt_at"],
            "last_login_result_at": row_with_paths["last_login_result_at"],
            "last_login_error_code": row_with_paths["last_login_error_code"] or "",
            "browser_profile_path": row_with_paths["browser_profile_path"],
            "session_state_path": row_with_paths["session_state_path"],
            "cookies_path": row_with_paths["cookies_path"],
            "user_agent": row_with_paths["user_agent"] or "",
            "locale": row_with_paths["locale"] or "",
            "timezone_id": row_with_paths["timezone_id"] or "",
            "runtime_user_agent": row_with_paths["runtime_user_agent"] or "",
            "runtime_locale": row_with_paths["runtime_locale"] or "",
            "runtime_timezone_id": row_with_paths["runtime_timezone_id"] or "",
            "runtime_fingerprint_checked_at": row_with_paths["runtime_fingerprint_checked_at"],
            "session_cookies": _json_loads(row_with_paths["session_cookies"]),
            "cookies_extracted_at": row_with_paths["cookies_extracted_at"],
            "session_storage_state": _json_loads(row_with_paths["session_storage_state"]),
            "session_state_extracted_at": row_with_paths["session_state_extracted_at"],
            "agent_device_id": row_with_paths["agent_device_id"] or "",
            "profile_key": row_with_paths["profile_key"]
            or resolve_account_storage_key(username=row_with_paths["normalized_username"] or ""),
            "last_seen_agent_at": row_with_paths["last_seen_agent_at"],
            "last_seen_agent_version": row_with_paths["last_seen_agent_version"] or "",
            "proxy": proxy,
            **health_snapshot,
            }
        )


async def create_local_account(values: Dict[str, Any]) -> Dict[str, Any]:
    instagram_username = normalize_username(values.get("instagram_username") or values.get("username") or "")
    password = values.get("password") or ""
    secret_totp = (values.get("secret_totp") or values.get("secretTotp") or "").strip()
    inline_proxy = _extract_account_proxy_values(values)
    is_active = coerce_is_active(
        values.get("is_active") if "is_active" in values else values.get("isActive")
    )
    user_agent = (values.get("user_agent") or values.get("userAgent") or "").strip()
    locale = (values.get("locale") or "").strip()
    timezone_id = (values.get("timezone_id") or values.get("timezoneId") or "").strip()
    profile_key = (
        values.get("profile_key")
        or values.get("profileKey")
        or resolve_account_storage_key(username=instagram_username)
    )
    agent_device_id = _stringify(
        values.get("agent_device_id") or values.get("agentDeviceId") or get_current_device_id()
    )
    client_user_id = get_current_client_user_id()
    account_uuid = _stringify(values.get("account_uuid") or values.get("accountUuid"))
    last_seen_agent_at = values.get("last_seen_agent_at") or values.get("lastSeenAgentAt")
    last_seen_agent_version = _stringify(
        values.get("last_seen_agent_version") or values.get("lastSeenAgentVersion")
    )
    now = _utc_now()

    if not instagram_username:
        raise LocalValidationError("Instagram username is required.")

    if not password:
        raise LocalValidationError("Password is required when creating a local account.")

    async with _connect() as db:
        try:
            profile_path, session_state_path, cookies_path = _default_local_account_paths(
                instagram_username,
                profile_key,
            )
            existing_deleted = await _get_local_account_row_by_username(
                db,
                instagram_username,
                include_deleted=True,
            )
            if existing_deleted is not None and existing_deleted["deleted_at"] is not None:
                account_id = int(existing_deleted["id"])
                await db.execute(
                    """
                    UPDATE local_accounts
                    SET instagram_username = ?,
                        normalized_username = ?,
                        password = ?,
                        secret_totp = ?,
                        assigned_proxy_id = NULL,
                        is_active = ?,
                        login_status = 'disconnected',
                        status_detail = '',
                        login_job_state = 'idle',
                        login_requested_at = NULL,
                        last_login_attempt_at = NULL,
                        last_login_result_at = NULL,
                        last_login_error_code = NULL,
                        browser_profile_path = ?,
                        session_state_path = ?,
                        cookies_path = ?,
                        user_agent = ?,
                        locale = ?,
                        timezone_id = ?,
                        session_cookies = NULL,
                        cookies_extracted_at = NULL,
                        session_storage_state = NULL,
                        session_state_extracted_at = NULL,
                        runtime_user_agent = NULL,
                        runtime_locale = NULL,
                        runtime_timezone_id = NULL,
                        runtime_fingerprint_checked_at = NULL,
                        health_score = ?,
                        cooldown_until = NULL,
                        cooldown_reason = '',
                        restriction_count = 0,
                        last_restriction_type = '',
                        last_restriction_at = NULL,
                        restricted_until = NULL,
                        last_dm_sent_at = NULL,
                        daily_dm_count = 0,
                        last_reset_date = NULL,
                        agent_device_id = ?,
                        client_user_id = ?,
                        account_uuid = ?,
                        profile_key = ?,
                        last_seen_agent_at = ?,
                        last_seen_agent_version = ?,
                        deleted_at = NULL,
                        updated_at = ?
                    WHERE agent_device_id = ? AND id = ? AND deleted_at IS NOT NULL
                    """,
                    (
                        instagram_username,
                        instagram_username,
                        password,
                        secret_totp or None,
                        int(is_active),
                        profile_path,
                        session_state_path,
                        cookies_path,
                        user_agent or None,
                        locale or None,
                        timezone_id or None,
                        DEFAULT_ACCOUNT_HEALTH_SCORE,
                        agent_device_id or None,
                        client_user_id or None,
                        account_uuid or existing_deleted["account_uuid"],
                        profile_key,
                        last_seen_agent_at,
                        last_seen_agent_version or None,
                        now,
                        get_current_device_id(),
                        account_id,
                    ),
                )
            else:
                cursor = await db.execute(
                    """
                    INSERT INTO local_accounts (
                        instagram_username,
                        normalized_username,
                        password,
                        secret_totp,
                        assigned_proxy_id,
                        is_active,
                        login_status,
                        status_detail,
                        login_job_state,
                        last_login_error_code,
                        created_at,
                        updated_at,
                        user_agent,
                        locale,
                        timezone_id,
                        agent_device_id,
                        client_user_id,
                        account_uuid,
                        profile_key,
                        last_seen_agent_at,
                        last_seen_agent_version
                    ) VALUES (
                        ?,
                        ?,
                        ?,
                        ?,
                        NULL,
                        ?,
                        'disconnected',
                        '',
                        'idle',
                        NULL,
                        ?,
                        ?,
                        ?,
                        ?,
                        ?,
                        ?,
                        ?,
                        ?,
                        ?,
                        ?,
                        ?
                    )
                    """,
                    (
                        instagram_username,
                        instagram_username,
                        password,
                        secret_totp or None,
                        int(is_active),
                        now,
                        now,
                        user_agent or None,
                        locale or None,
                        timezone_id or None,
                        agent_device_id or None,
                        client_user_id or None,
                        account_uuid or None,
                        profile_key,
                        last_seen_agent_at,
                        last_seen_agent_version or None,
                    ),
                )
                account_id = int(cursor.lastrowid)
            assigned_proxy_id = await _ensure_proxy_exists(db, values.get("assigned_proxy_id"))

            if assigned_proxy_id is not None:
                existing_assignment = await get_account_by_proxy_id(db, assigned_proxy_id)
                if existing_assignment is not None:
                    raise LocalConflictError(
                        "proxy_already_assigned",
                        "Selected proxy is already assigned to another active account.",
                        details={"assigned_to_account_id": int(existing_assignment["id"])},
                    )

            if inline_proxy is not None:
                matching_proxy = await _get_local_proxy_row_by_key(
                    db,
                    inline_proxy["host"],
                    inline_proxy["port"],
                    inline_proxy["username"],
                )
                if matching_proxy is not None:
                    matching_proxy_id = int(matching_proxy["id"])
                    existing_assignment = await get_account_by_proxy_id(db, matching_proxy_id)
                    if existing_assignment is not None:
                        raise LocalConflictError(
                            "proxy_already_assigned",
                            "Selected proxy is already assigned to another active account.",
                            details={"assigned_to_account_id": int(existing_assignment["id"])},
                        )
                    if matching_proxy["owned_by_account_id"] not in (None, account_id):
                        raise LocalConflictError(
                            "proxy_in_use",
                            "That proxy already belongs to another account.",
                            details={"proxy_id": matching_proxy_id},
                        )
                    assigned_proxy_id = matching_proxy_id
                else:
                    assigned_proxy_id = await _insert_local_proxy_row(
                        db,
                        host=inline_proxy["host"],
                        port=inline_proxy["port"],
                        username=inline_proxy["username"],
                        password=inline_proxy["password"],
                        protocol=inline_proxy.get("protocol") or "http",
                        timezone_id=None,
                        country_code=None,
                        country_name=None,
                        region_name=None,
                        city=None,
                        resolved_ip=None,
                        timezone_source=None,
                        timezone_resolved_at=None,
                        owned_by_account_id=account_id,
                        now=now,
                    )

            await db.execute(
                """
                UPDATE local_accounts
                SET assigned_proxy_id = ?,
                    is_active = ?,
                    browser_profile_path = ?,
                    session_state_path = ?,
                    cookies_path = ?,
                    user_agent = ?,
                    locale = ?,
                    timezone_id = ?,
                    agent_device_id = ?,
                    client_user_id = ?,
                    profile_key = ?,
                    last_seen_agent_at = ?,
                    last_seen_agent_version = ?,
                    updated_at = ?
                WHERE agent_device_id = ? AND id = ? AND deleted_at IS NULL
                """,
                (
                    assigned_proxy_id,
                    int(is_active),
                    profile_path,
                    session_state_path,
                    cookies_path,
                    user_agent or None,
                    locale or None,
                    timezone_id or None,
                    agent_device_id or None,
                    client_user_id or None,
                    profile_key,
                    last_seen_agent_at,
                    last_seen_agent_version or None,
                    now,
                    get_current_device_id(),
                    account_id,
                ),
            )
            await db.execute(
                """
                INSERT INTO account_health (
                    account_id,
                    dm_success_rate,
                    restriction_streak,
                    last_restriction_at,
                    recommended_max_daily_dms,
                    agent_device_id,
                    created_at
                ) VALUES (?, 1.0, 0, NULL, ?, ?, ?)
                ON CONFLICT(account_id) DO UPDATE SET
                    dm_success_rate = excluded.dm_success_rate,
                    restriction_streak = excluded.restriction_streak,
                    last_restriction_at = excluded.last_restriction_at,
                    recommended_max_daily_dms = excluded.recommended_max_daily_dms,
                    agent_device_id = excluded.agent_device_id
                """,
                (
                    account_id,
                    DEFAULT_RECOMMENDED_MAX_DAILY_DMS,
                    get_current_device_id(),
                    now,
                ),
            )
        except LocalConflictError:
            await db.rollback()
            raise
        except aiosqlite.IntegrityError as exc:
            await db.rollback()
            integrity_error = str(exc).lower()
            if "local_accounts" in integrity_error or "normalized_username" in integrity_error:
                raise LocalValidationError("That Instagram username already exists in local storage.") from exc
            raise LocalValidationError("That proxy already exists in local storage.") from exc
        except Exception:
            await db.rollback()
            raise

        await db.commit()
        return (await _fetch_local_account_public_rows(db, [account_id]))[0]


async def update_local_account(account_id: int, values: Dict[str, Any]) -> Dict[str, Any]:
    instagram_username = normalize_username(values.get("instagram_username") or values.get("username") or "")
    secret_totp = (values.get("secret_totp") or values.get("secretTotp") or "").strip()
    user_agent = (values.get("user_agent") or values.get("userAgent") or "").strip()
    locale = (values.get("locale") or "").strip()
    timezone_id = (values.get("timezone_id") or values.get("timezoneId") or "").strip()
    profile_key = values.get("profile_key") or values.get("profileKey")
    agent_device_id = _stringify(
        values.get("agent_device_id") or values.get("agentDeviceId") or get_current_device_id()
    )
    client_user_id = get_current_client_user_id()
    last_seen_agent_at = values.get("last_seen_agent_at") or values.get("lastSeenAgentAt")
    last_seen_agent_version = _stringify(
        values.get("last_seen_agent_version") or values.get("lastSeenAgentVersion")
    )
    now = _utc_now()

    if not instagram_username:
        raise LocalValidationError("Instagram username is required.")

    async with _connect() as db:
        existing = await _get_local_account_row(db, account_id)
        if not existing:
            raise LocalNotFoundError("That local account no longer exists.")

        assigned_proxy_id = await _ensure_proxy_exists(db, values.get("assigned_proxy_id"))
        existing_assignment = await get_account_by_proxy_id(
            db,
            assigned_proxy_id,
            exclude_account_id=account_id,
        )
        if existing_assignment is not None:
            raise LocalConflictError(
                "proxy_already_assigned",
                "Selected proxy is already assigned to another active account.",
                details={"assigned_to_account_id": int(existing_assignment["id"])},
            )
        replacement_password = values.get("password")
        next_password = existing["password"] if not replacement_password else replacement_password
        next_secret_totp = existing["secret_totp"] if not secret_totp else secret_totp
        next_user_agent = existing["user_agent"] if not user_agent else user_agent
        next_locale = existing["locale"] if not locale else locale
        next_timezone_id = existing["timezone_id"] if not timezone_id else timezone_id
        next_is_active = coerce_is_active(
            values.get("is_active") if "is_active" in values else values.get("isActive"),
            default=coerce_is_active(existing["is_active"]),
        )
        next_profile_key = (
            _stringify(existing["profile_key"])
            if not profile_key
            else _stringify(profile_key)
        ) or resolve_account_storage_key(
            username=existing["normalized_username"] or instagram_username,
        )
        next_agent_device_id = (
            _stringify(existing["agent_device_id"])
            if not agent_device_id
            else agent_device_id
        )
        next_last_seen_agent_at = existing["last_seen_agent_at"] if not last_seen_agent_at else last_seen_agent_at
        next_last_seen_agent_version = (
            _stringify(existing["last_seen_agent_version"])
            if not last_seen_agent_version
            else last_seen_agent_version
        )
        default_profile_path, default_session_state_path, default_cookies_path = _default_local_account_paths(
            instagram_username,
            next_profile_key,
        )

        try:
            await db.execute(
                """
                UPDATE local_accounts
                SET instagram_username = ?,
                    normalized_username = ?,
                    password = ?,
                    secret_totp = ?,
                    assigned_proxy_id = ?,
                    is_active = ?,
                    browser_profile_path = ?,
                    session_state_path = ?,
                    cookies_path = ?,
                    user_agent = ?,
                    locale = ?,
                    timezone_id = ?,
                    agent_device_id = ?,
                    client_user_id = ?,
                    profile_key = ?,
                    last_seen_agent_at = ?,
                    last_seen_agent_version = ?,
                    updated_at = ?
                WHERE agent_device_id = ? AND id = ? AND deleted_at IS NULL
                """,
                (
                    instagram_username,
                    instagram_username,
                    next_password,
                    next_secret_totp,
                    assigned_proxy_id,
                    int(next_is_active),
                    default_profile_path,
                    default_session_state_path,
                    default_cookies_path,
                    next_user_agent or None,
                    next_locale or None,
                    next_timezone_id or None,
                    next_agent_device_id or None,
                    client_user_id or None,
                    next_profile_key,
                    next_last_seen_agent_at,
                    next_last_seen_agent_version or None,
                    now,
                    get_current_device_id(),
                    account_id,
                ),
            )
        except aiosqlite.IntegrityError as exc:
            raise LocalValidationError("That Instagram username already exists in local storage.") from exc

        await db.commit()
        return (await _fetch_local_account_public_rows(db, [account_id]))[0]


async def update_local_account_username(account_id: int, username: str) -> Dict[str, Any]:
    return await rename_account_profile_to_username(account_id, username)


async def soft_delete_local_account(db: aiosqlite.Connection, account_id: int) -> None:
    existing = await _get_local_account_row(db, account_id)
    if not existing:
        raise LocalNotFoundError("That local account no longer exists.")

    deleted_at = _utc_now()
    await db.execute(
        """
        UPDATE local_accounts
        SET deleted_at = ?,
            updated_at = ?
        WHERE agent_device_id = ? AND id = ? AND deleted_at IS NULL
        """,
        (deleted_at, deleted_at, get_current_device_id(), account_id),
    )


async def hard_delete_local_account(db: aiosqlite.Connection, account_id: int) -> None:
    existing = await _get_local_account_row(db, account_id, include_deleted=True)
    if not existing:
        raise LocalNotFoundError("That local account no longer exists.")

    await db.execute(
        "DELETE FROM local_accounts WHERE agent_device_id = ? AND id = ?",
        _current_device_params(account_id),
    )


def _path_is_inside(parent: pathlib.Path, candidate: pathlib.Path) -> bool:
    try:
        candidate.resolve(strict=False).relative_to(parent.resolve(strict=False))
        return True
    except ValueError:
        return False


def _managed_artifact_path(path_value: Any, allowed_roots: tuple[pathlib.Path, ...]) -> Optional[pathlib.Path]:
    text = _stringify(path_value)
    if not text:
        return None
    candidate = pathlib.Path(text)
    for root in allowed_roots:
        if _path_is_inside(root, candidate):
            return candidate
    return None


def _profile_has_lock_files(profile_path: pathlib.Path) -> bool:
    return any((profile_path / name).exists() for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"))


async def _delete_local_artifact(path: pathlib.Path) -> bool:
    if not path.exists():
        return False
    if path.is_dir():
        await asyncio.to_thread(shutil.rmtree, path)
    else:
        await asyncio.to_thread(path.unlink)
    return True


async def hard_delete_local_account_complete(account_id: int) -> Dict[str, Any]:
    """Remove a local account row, local dependants, owned proxy, and managed artifacts."""
    async with _connect() as db:
        account = await _get_local_account_row(db, account_id, include_deleted=True)
        if account is None:
            raise LocalNotFoundError("That local account no longer exists.")

        profile_key = resolve_account_storage_key(
            account["profile_key"] or "",
            account["normalized_username"] or account["instagram_username"] or "",
        )
        default_profile_path, default_state_path, default_cookies_path = _default_local_account_paths(
            account["normalized_username"] or account["instagram_username"] or "",
            profile_key,
        )
        allowed_roots = (
            PROFILES_DIR.resolve(strict=False),
            STATE_DIR.resolve(strict=False),
            COOKIES_DIR.resolve(strict=False),
        )
        profile_path = _managed_artifact_path(account["browser_profile_path"], allowed_roots) or pathlib.Path(
            default_profile_path
        )
        if _profile_has_lock_files(profile_path):
            raise LocalConflictError(
                "profile_locked",
                "Chrome profile is still locked. Close Chrome and retry.",
                details={"profile_path": str(profile_path)},
            )

        artifacts = [
            profile_path,
            _managed_artifact_path(account["session_state_path"], allowed_roots) or pathlib.Path(default_state_path),
            _managed_artifact_path(account["cookies_path"], allowed_roots) or pathlib.Path(default_cookies_path),
        ]
        deleted_artifacts: List[str] = []
        for artifact in artifacts:
            if not any(_path_is_inside(root, artifact) for root in allowed_roots):
                continue
            if await _delete_local_artifact(artifact):
                deleted_artifacts.append(str(artifact))

        account_tokens = {
            _stringify(account["id"]),
            _stringify(account["account_uuid"] if "account_uuid" in account.keys() else ""),
            normalize_username(account["instagram_username"] or ""),
            normalize_username(account["normalized_username"] or ""),
            profile_key,
        }
        account_tokens.discard("")
        dependency_counts: Dict[str, int] = {}
        for table_name in (
            "account_login_events",
            "account_health",
            "account_dm_attempts",
            "account_health_events",
            "warmup_account_targets",
        ):
            cursor = await db.execute(
                f"DELETE FROM {table_name} WHERE agent_device_id = ? AND account_id = ?",
                _current_device_params(account_id),
            )
            dependency_counts[table_name] = int(cursor.rowcount or 0)
        warmup_cursor = await db.execute(
            "UPDATE warmup_activity_events SET account_id = NULL WHERE agent_device_id = ? AND account_id = ?",
            _current_device_params(account_id),
        )
        dependency_counts["warmup_activity_events"] = int(warmup_cursor.rowcount or 0)
        if account_tokens:
            placeholders = ", ".join("?" for _ in account_tokens)
            campaign_cursor = await db.execute(
                f"DELETE FROM campaign_dm_attempts WHERE account_id IN ({placeholders})",
                tuple(account_tokens),
            )
            dependency_counts["campaign_dm_attempts"] = int(campaign_cursor.rowcount or 0)

        assigned_proxy_id = account["assigned_proxy_id"]
        assigned_proxy_row = (
            await _get_local_proxy_row(db, int(assigned_proxy_id), include_deleted=True)
            if assigned_proxy_id
            else None
        )
        deleted_proxy_ids: List[int] = []
        if assigned_proxy_id:
            if (
                assigned_proxy_row is not None
                and not bool(assigned_proxy_row["is_pool_proxy"] if "is_pool_proxy" in assigned_proxy_row.keys() else 0)
                and int(assigned_proxy_row["owned_by_account_id"] or 0) == int(account_id)
            ):
                cursor = await db.execute(
                    """
                    SELECT COUNT(*) AS usage_count
                    FROM local_accounts
                    WHERE agent_device_id = ?
                      AND assigned_proxy_id = ?
                    """,
                    _current_device_params(int(assigned_proxy_id)),
                )
                usage = await cursor.fetchone()
                if int(usage["usage_count"] or 0) <= 1:
                    await db.execute(
                        "DELETE FROM local_proxies WHERE agent_device_id = ? AND id = ?",
                        _current_device_params(int(assigned_proxy_id)),
                    )
                    deleted_proxy_ids.append(int(assigned_proxy_id))

        await db.execute(
            "DELETE FROM local_accounts WHERE agent_device_id = ? AND id = ?",
            _current_device_params(account_id),
        )

        cleanup_result = await cleanup_orphan_owned_proxies(db)
        await db.commit()
        return {
            "deleted_account_id": account_id,
            "deleted_artifacts": deleted_artifacts,
            "dependency_counts": dependency_counts,
            "deleted_proxy_ids": [*deleted_proxy_ids, *cleanup_result["deleted_proxy_ids"]],
            "garbage_proxy_ids": cleanup_result["garbage_proxy_ids"],
        }


async def cleanup_orphan_owned_proxies(db: Optional[aiosqlite.Connection] = None) -> Dict[str, Any]:
    async def _cleanup(connection: aiosqlite.Connection) -> Dict[str, Any]:
        cursor = await connection.execute(
            """
            SELECT p.id, p.owned_by_account_id, p.is_pool_proxy, COUNT(a.id) AS assigned_count
            FROM local_proxies p
            LEFT JOIN local_accounts a
              ON a.assigned_proxy_id = p.id
             AND a.agent_device_id = p.agent_device_id
            WHERE p.agent_device_id = ?
              AND p.deleted_at IS NULL
            GROUP BY p.id
            """,
            (get_current_device_id(),),
        )
        rows = await cursor.fetchall()
        deleted_proxy_ids: List[int] = []
        garbage_proxy_ids: List[int] = []
        for row in rows:
            assigned_count = int(row["assigned_count"] or 0)
            is_pool_proxy = bool(row["is_pool_proxy"] if "is_pool_proxy" in row.keys() else 0)
            owned_by_account_id = row["owned_by_account_id"]
            should_delete = False
            if owned_by_account_id not in (None, "") and assigned_count == 0 and not is_pool_proxy:
                should_delete = True
            elif owned_by_account_id in (None, "") and assigned_count == 0 and not is_pool_proxy:
                should_delete = True
                garbage_proxy_ids.append(int(row["id"]))
            if should_delete:
                await connection.execute(
                    "DELETE FROM local_proxies WHERE agent_device_id = ? AND id = ?",
                    _current_device_params(int(row["id"])),
                )
                deleted_proxy_ids.append(int(row["id"]))
        return {
            "deleted_count": len(deleted_proxy_ids),
            "deleted_proxy_ids": deleted_proxy_ids,
            "garbage_proxy_ids": garbage_proxy_ids,
        }

    if db is not None:
        return await _cleanup(db)
    async with _connect() as connection:
        result = await _cleanup(connection)
        await connection.commit()
        return result


async def rename_account_profile_to_username(account_id: int, new_username: str) -> Dict[str, Any]:
    normalized_username = normalize_username(new_username)
    if not normalized_username:
        raise LocalValidationError("Instagram username is required.")

    async with _connect() as db:
        account = await _get_local_account_row(db, account_id)
        if account is None:
            raise LocalNotFoundError("That local account no longer exists.")

        duplicate = await _get_local_account_row_by_username(db, normalized_username)
        if duplicate is not None and int(duplicate["id"]) != int(account_id):
            raise LocalValidationError("That Instagram username already exists in local storage.")

        old_profile_key = resolve_account_storage_key(
            account["profile_key"] or "",
            account["normalized_username"] or account["instagram_username"] or "",
        )
        new_profile_key = resolve_account_storage_key(username=normalized_username)
        old_profile_path = pathlib.Path(account["browser_profile_path"] or (PROFILES_DIR / old_profile_key))
        new_profile_path, new_state_path, new_cookies_path = _default_local_account_paths(
            normalized_username,
            new_profile_key,
        )
        new_profile = pathlib.Path(new_profile_path)
        if _profile_has_lock_files(old_profile_path):
            raise LocalConflictError(
                "profile_locked",
                "Chrome profile is still locked. Close Chrome and retry.",
                details={"profile_path": str(old_profile_path)},
            )
        if old_profile_path.exists() and old_profile_path != new_profile:
            if new_profile.exists():
                raise LocalConflictError(
                    "profile_destination_exists",
                    "The target Chrome profile folder already exists.",
                    details={"profile_path": str(new_profile)},
                )
            if not _path_is_inside(PROFILES_DIR, old_profile_path) or not _path_is_inside(PROFILES_DIR, new_profile):
                raise LocalValidationError("Profile rename is only allowed inside the managed profiles directory.")
            await asyncio.to_thread(new_profile.parent.mkdir, parents=True, exist_ok=True)
            await asyncio.to_thread(old_profile_path.rename, new_profile)

        now = _utc_now()
        try:
            await db.execute(
                """
                UPDATE local_accounts
                SET instagram_username = ?,
                    normalized_username = ?,
                    profile_key = ?,
                    browser_profile_path = ?,
                    session_state_path = ?,
                    cookies_path = ?,
                    updated_at = ?
                WHERE agent_device_id = ? AND id = ? AND deleted_at IS NULL
                """,
                (
                    normalized_username,
                    normalized_username,
                    new_profile_key,
                    new_profile_path,
                    new_state_path,
                    new_cookies_path,
                    now,
                    get_current_device_id(),
                    account_id,
                ),
            )
        except aiosqlite.IntegrityError as exc:
            raise LocalValidationError("That Instagram username already exists in local storage.") from exc
        await db.commit()
        rows = await _fetch_local_account_public_rows(db, [account_id])
        if not rows:
            raise LocalNotFoundError("That local account no longer exists.")
        return rows[0]


async def soft_delete_proxy(db: aiosqlite.Connection, proxy_id: int) -> None:
    existing = await _get_local_proxy_row(db, proxy_id)
    if not existing:
        raise LocalNotFoundError("That local proxy no longer exists.")

    deleted_at = _utc_now()
    await db.execute(
        """
        UPDATE local_proxies
        SET deleted_at = ?,
            updated_at = ?
        WHERE agent_device_id = ? AND id = ? AND deleted_at IS NULL
        """,
        (deleted_at, deleted_at, get_current_device_id(), proxy_id),
    )


async def hard_delete_local_proxy(db: aiosqlite.Connection, proxy_id: int) -> None:
    existing = await _get_local_proxy_row(db, proxy_id, include_deleted=True)
    if not existing:
        raise LocalNotFoundError("That local proxy no longer exists.")

    await db.execute(
        "DELETE FROM local_proxies WHERE agent_device_id = ? AND id = ?",
        _current_device_params(proxy_id),
    )


async def get_accounts_pending_purge(db: aiosqlite.Connection) -> List[Dict[str, Any]]:
    cutoff = (_utc_now_datetime() - timedelta(days=SOFT_DELETE_RETENTION_DAYS)).isoformat()
    cursor = await db.execute(
        """
        SELECT *
        FROM local_accounts
        WHERE agent_device_id = ?
          AND deleted_at IS NOT NULL
          AND deleted_at <= ?
        ORDER BY deleted_at ASC, id ASC
        """,
        _current_device_params(cutoff),
    )
    rows = await cursor.fetchall()
    return [dict(row) for row in rows]


async def set_local_account_execution_state(
    account_id: int,
    *,
    login_status: Optional[str] = None,
    status_detail: Optional[str] = None,
    login_job_state: Optional[str] = None,
    touch_login_attempt: bool = False,
    touch_login_result: bool = False,
    event_type: str = "execution_state_changed",
) -> Dict[str, Any]:
    now = _utc_now()
    async with _connect() as db:
        existing = await _get_local_account_row(db, account_id)
        if not existing:
            raise LocalNotFoundError("That local account no longer exists.")

        next_login_status = (
            sanitize_login_status(login_status)
            if login_status is not None
            else sanitize_login_status(existing["login_status"])
        )
        next_login_job_state = (
            sanitize_login_job_state(login_job_state)
            if login_job_state is not None
            else sanitize_login_job_state(existing["login_job_state"])
        )
        next_status_detail = (
            existing["status_detail"] or "" if status_detail is None else status_detail.strip()
        )
        next_last_login_attempt_at = now if touch_login_attempt else existing["last_login_attempt_at"]
        next_last_login_result_at = now if touch_login_result else existing["last_login_result_at"]

        await db.execute(
            """
            UPDATE local_accounts
            SET login_status = ?,
                status_detail = ?,
                login_job_state = ?,
                last_login_attempt_at = ?,
                last_login_result_at = ?,
                updated_at = ?
            WHERE agent_device_id = ? AND id = ? AND deleted_at IS NULL
            """,
            (
                next_login_status,
                next_status_detail,
                next_login_job_state,
                next_last_login_attempt_at,
                next_last_login_result_at,
                now,
                get_current_device_id(),
                account_id,
            ),
        )
        await db.execute(
            """
            INSERT INTO account_login_events (
                account_id,
                event_type,
                login_job_state,
                login_status,
                status_detail,
                agent_device_id,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                account_id,
                event_type,
                next_login_job_state,
                next_login_status,
                next_status_detail,
                get_current_device_id(),
                now,
            ),
        )
        await db.commit()
        return (await _fetch_local_account_public_rows(db, [account_id]))[0]


async def _append_account_health_event(
    db: aiosqlite.Connection,
    *,
    account_id: int,
    event_type: str,
    strategy: str,
    failure_class: str,
    evidence_source: str,
    current_url: str,
    lead_username: str,
    health_score_before: int,
    health_score_after: int,
    cooldown_until: Optional[str],
    cooldown_reason: str,
    restriction_type: str,
    status_detail: str,
    created_at: str,
) -> None:
    await db.execute(
        """
        INSERT INTO account_health_events (
            account_id,
            event_type,
            strategy,
            failure_class,
            evidence_source,
            current_url,
            lead_username,
            health_score_before,
            health_score_after,
            cooldown_until,
            cooldown_reason,
            restriction_type,
            status_detail,
            agent_device_id,
            created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            account_id,
            event_type,
            strategy.strip(),
            failure_class.strip(),
            evidence_source.strip(),
            current_url.strip(),
            _stringify(lead_username),
            health_score_before,
            health_score_after,
            cooldown_until,
            cooldown_reason,
            restriction_type,
            status_detail.strip(),
            get_current_device_id(),
            created_at,
        ),
    )


async def _update_account_health_state(
    db: aiosqlite.Connection,
    *,
    account_id: int,
    event_type: str,
    strategy: str,
    failure_class: str,
    evidence_source: str,
    current_url: str,
    lead_username: str,
    next_health_score: int,
    cooldown_until: Optional[str],
    cooldown_reason: str,
    restriction_type: str,
    restriction_count: int,
    last_restriction_at: Optional[str],
    status_detail: str = "",
) -> Dict[str, Any]:
    existing = await _get_local_account_row(db, account_id)
    if not existing:
        raise LocalNotFoundError("That local account no longer exists.")

    now = _utc_now()
    restricted_until = cooldown_until
    previous_health_score = clamp_account_health_score(existing["health_score"])
    resolved_health_score = clamp_account_health_score(next_health_score)
    await db.execute(
        """
        UPDATE local_accounts
        SET health_score = ?,
            cooldown_until = ?,
            cooldown_reason = ?,
            restriction_count = ?,
            last_restriction_type = ?,
            last_restriction_at = ?,
            restricted_until = ?,
            updated_at = ?
        WHERE agent_device_id = ? AND id = ? AND deleted_at IS NULL
        """,
        (
            resolved_health_score,
            cooldown_until,
            cooldown_reason.strip(),
            max(0, int(restriction_count)),
            restriction_type.strip(),
            last_restriction_at,
            restricted_until,
            now,
            get_current_device_id(),
            account_id,
        ),
    )
    await _append_account_health_event(
        db,
        account_id=account_id,
        event_type=event_type,
        strategy=strategy,
        failure_class=failure_class,
        evidence_source=evidence_source,
        current_url=current_url,
        lead_username=lead_username,
        health_score_before=previous_health_score,
        health_score_after=resolved_health_score,
        cooldown_until=cooldown_until,
        cooldown_reason=cooldown_reason,
        restriction_type=restriction_type,
        status_detail=status_detail,
        created_at=now,
    )
    await db.commit()
    return (await _fetch_local_account_public_rows(db, [account_id]))[0]


async def record_account_dm_success(
    account_id: int,
    *,
    status_detail: str = "dm delivered",
    strategy: str = "",
    failure_class: str = "",
    evidence_source: str = "",
    current_url: str = "",
    lead_username: str = "",
) -> Dict[str, Any]:
    async with _connect() as db:
        existing = await _get_local_account_row(db, account_id)
        if not existing:
            raise LocalNotFoundError("That local account no longer exists.")
        now = _utc_now()
        current_reset_date, current_daily_count = await _ensure_account_daily_dm_state(db, existing)
        await db.execute(
            """
            UPDATE local_accounts
            SET last_dm_sent_at = ?,
                daily_dm_count = ?,
                last_reset_date = ?,
                updated_at = ?
            WHERE agent_device_id = ? AND id = ? AND deleted_at IS NULL
            """,
            (
                now,
                current_daily_count + 1,
                current_reset_date,
                now,
                get_current_device_id(),
                account_id,
            ),
        )
        await _record_account_dm_attempt_event(
            db,
            account_id=account_id,
            was_success=True,
            was_restricted=False,
            restriction_type="",
            status_detail=status_detail,
            created_at=now,
        )
        await _sync_account_health_rollup(
            db,
            account_id=account_id,
            restriction_streak=0,
            last_restriction_at=existing["last_restriction_at"],
        )
        await _increment_account_strategy_metrics(
            db,
            account_id=account_id,
            strategy=strategy,
            was_success=True,
        )
        next_health_score = min(
            MAX_ACCOUNT_HEALTH_SCORE,
            clamp_account_health_score(existing["health_score"]) + ACCOUNT_SUCCESS_HEALTH_RECOVERY,
        )
        return await _update_account_health_state(
            db,
            account_id=account_id,
            event_type="dm_success",
            strategy=strategy,
            failure_class=failure_class,
            evidence_source=evidence_source,
            current_url=current_url,
            lead_username=lead_username,
            next_health_score=next_health_score,
            cooldown_until=None,
            cooldown_reason="",
            restriction_type=_stringify(existing["last_restriction_type"]),
            restriction_count=max(0, int(existing["restriction_count"] or 0)),
            last_restriction_at=existing["last_restriction_at"],
            status_detail=status_detail,
        )


async def record_account_dm_failure(
    account_id: int,
    *,
    failure_type: str = "normal_failure",
    status_detail: str = "",
    strategy: str = "",
    failure_class: str = "",
    evidence_source: str = "",
    current_url: str = "",
    lead_username: str = "",
) -> Dict[str, Any]:
    async with _connect() as db:
        existing = await _get_local_account_row(db, account_id)
        if not existing:
            raise LocalNotFoundError("That local account no longer exists.")
        now = _utc_now()
        await _ensure_account_daily_dm_state(db, existing)
        await _record_account_dm_attempt_event(
            db,
            account_id=account_id,
            was_success=False,
            was_restricted=False,
            restriction_type="",
            status_detail=status_detail,
            created_at=now,
        )
        await _sync_account_health_rollup(db, account_id=account_id)
        await _increment_account_strategy_metrics(
            db,
            account_id=account_id,
            strategy=strategy,
            was_success=False,
        )
        next_health_score = max(
            MIN_ACCOUNT_HEALTH_SCORE,
            clamp_account_health_score(existing["health_score"]) - ACCOUNT_FAILURE_HEALTH_PENALTY,
        )
        current_cooldown_until = _parse_optional_utc_iso8601(existing["cooldown_until"])
        cooldown_until = (
            existing["cooldown_until"]
            if current_cooldown_until is not None and current_cooldown_until > _utc_now_datetime()
            else None
        )
        cooldown_reason = (
            _stringify(existing["cooldown_reason"]) if cooldown_until is not None else ""
        )
        return await _update_account_health_state(
            db,
            account_id=account_id,
            event_type=f"dm_failure:{failure_type.strip() or 'normal_failure'}",
            strategy=strategy,
            failure_class=failure_class or failure_type,
            evidence_source=evidence_source,
            current_url=current_url,
            lead_username=lead_username,
            next_health_score=next_health_score,
            cooldown_until=cooldown_until,
            cooldown_reason=cooldown_reason,
            restriction_type=_stringify(existing["last_restriction_type"]),
            restriction_count=max(0, int(existing["restriction_count"] or 0)),
            last_restriction_at=existing["last_restriction_at"],
            status_detail=status_detail,
        )


async def record_account_dm_ambiguous_strike(
    account_id: int,
    *,
    strike_type: str = "dm_thread_technical_error",
    status_detail: str = "",
    strategy: str = "",
    failure_class: str = "",
    evidence_source: str = "",
    current_url: str = "",
    lead_username: str = "",
    threshold: int = ACCOUNT_AMBIGUOUS_DM_STRIKE_THRESHOLD,
    window_minutes: int = ACCOUNT_AMBIGUOUS_DM_STRIKE_WINDOW_MINUTES,
) -> Dict[str, Any]:
    normalized_strike_type = strike_type.strip() or "dm_thread_technical_error"
    resolved_threshold = max(1, int(threshold))
    resolved_window_minutes = max(1, int(window_minutes))
    event_type = f"{ACCOUNT_AMBIGUOUS_DM_STRIKE_EVENT_PREFIX}:{normalized_strike_type}"
    cutoff = (_utc_now_datetime() - timedelta(minutes=resolved_window_minutes)).isoformat()

    async with _connect() as db:
        existing = await _get_local_account_row(db, account_id)
        if not existing:
            raise LocalNotFoundError("That local account no longer exists.")

        current_cooldown_until = _parse_optional_utc_iso8601(existing["cooldown_until"])
        cooldown_until = (
            existing["cooldown_until"]
            if current_cooldown_until is not None and current_cooldown_until > _utc_now_datetime()
            else None
        )
        cooldown_reason = _stringify(existing["cooldown_reason"]) if cooldown_until is not None else ""
        now = _utc_now()
        current_health_score = clamp_account_health_score(existing["health_score"])
        await _append_account_health_event(
            db,
            account_id=account_id,
            event_type=event_type,
            strategy=strategy,
            failure_class=failure_class or normalized_strike_type,
            evidence_source=evidence_source,
            current_url=current_url,
            lead_username=lead_username,
            health_score_before=current_health_score,
            health_score_after=current_health_score,
            cooldown_until=cooldown_until,
            cooldown_reason=cooldown_reason,
            restriction_type="",
            status_detail=status_detail,
            created_at=now,
        )
        cursor = await db.execute(
            f"""
            SELECT COUNT(*)
            FROM account_health_events
            WHERE account_id = ?
              AND event_type LIKE ?
              AND created_at >= ?
            """,
            (
                account_id,
                f"{ACCOUNT_AMBIGUOUS_DM_STRIKE_EVENT_PREFIX}:%",
                cutoff,
            ),
        )
        row = await cursor.fetchone()
        strike_count = int((row[0] if row else 0) or 0)
        await db.commit()

        result = (await _fetch_local_account_public_rows(db, [account_id]))[0]
        result["ambiguous_strike_count"] = strike_count
        result["ambiguous_strike_threshold"] = resolved_threshold
        result["ambiguous_strike_window_minutes"] = resolved_window_minutes
        result["ambiguous_strike_threshold_reached"] = strike_count >= resolved_threshold
        result["ambiguous_strike_type"] = normalized_strike_type
        return result


def _map_campaign_dm_attempt_row(row: aiosqlite.Row) -> Dict[str, Any]:
    return {
        "id": int(row["id"]),
        "campaign_id": _stringify(row["campaign_id"]),
        "account_id": _stringify(row["account_id"]),
        "lead_id": _stringify(row["lead_id"]),
        "lead_lookup_key": _stringify(row["lead_lookup_key"]),
        "lead_username_normalized": _stringify(row["lead_username_normalized"]),
        "selected_strategy": _stringify(row["selected_strategy"]),
        "status": _stringify(row["status"]),
        "sent_at": row["sent_at"],
        "confirmation_state": _stringify(row["confirmation_state"]),
        "failure_detail": _stringify(row["failure_detail"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


async def _fetch_campaign_dm_attempt_row(
    db: aiosqlite.Connection,
    *,
    campaign_id: str,
    account_id: str,
    lead_username: str,
    lead_id: Any = "",
) -> Optional[aiosqlite.Row]:
    normalized_lead_username = normalize_username(lead_username)
    normalized_lead_id = _stringify(lead_id)
    lead_lookup_key = _build_campaign_dm_attempt_lookup_key(
        lead_id=normalized_lead_id,
        lead_username=normalized_lead_username,
    )

    if lead_lookup_key:
        cursor = await db.execute(
            """
            SELECT
                id,
                campaign_id,
                account_id,
                lead_id,
                lead_lookup_key,
                lead_username_normalized,
                selected_strategy,
                status,
                sent_at,
                confirmation_state,
                failure_detail,
                created_at,
                updated_at
            FROM campaign_dm_attempts
            WHERE agent_device_id = ?
              AND campaign_id = ?
              AND account_id = ?
              AND lead_lookup_key = ?
            ORDER BY updated_at DESC, id DESC
            LIMIT 1
            """,
            (
                get_current_device_id(),
                campaign_id,
                account_id,
                lead_lookup_key,
            ),
        )
        row = await cursor.fetchone()
        if row is not None:
            return row

    if not normalized_lead_username:
        return None

    cursor = await db.execute(
        """
        SELECT
            id,
            campaign_id,
            account_id,
            lead_id,
            lead_lookup_key,
            lead_username_normalized,
            selected_strategy,
            status,
            sent_at,
            confirmation_state,
            failure_detail,
            created_at,
            updated_at
        FROM campaign_dm_attempts
        WHERE agent_device_id = ?
          AND campaign_id = ?
          AND account_id = ?
          AND lead_username_normalized = ?
        ORDER BY updated_at DESC, id DESC
        LIMIT 1
        """,
        (
            get_current_device_id(),
            campaign_id,
            account_id,
            normalized_lead_username,
        ),
    )
    return await cursor.fetchone()


async def get_campaign_dm_attempt(
    campaign_id: str,
    account_id: Any,
    lead_username: str,
    lead_id: Any = "",
) -> Optional[Dict[str, Any]]:
    normalized_campaign_id = _stringify(campaign_id)
    normalized_account_id = _stringify(account_id)
    normalized_lead_username = normalize_username(lead_username)
    normalized_lead_id = _stringify(lead_id)
    lead_lookup_key = _build_campaign_dm_attempt_lookup_key(
        lead_id=normalized_lead_id,
        lead_username=normalized_lead_username,
    )
    if (
        not normalized_campaign_id
        or not normalized_account_id
        or (not normalized_lead_username and not lead_lookup_key)
    ):
        return None

    async with _connect() as db:
        row = await _fetch_campaign_dm_attempt_row(
            db,
            campaign_id=normalized_campaign_id,
            account_id=normalized_account_id,
            lead_username=normalized_lead_username,
            lead_id=normalized_lead_id,
        )
        return _map_campaign_dm_attempt_row(row) if row is not None else None


async def upsert_campaign_dm_attempt(
    *,
    campaign_id: str,
    account_id: Any,
    lead_username: str,
    lead_id: Any = "",
    selected_strategy: str = "",
    status: str = "",
    sent_at: Optional[str] = None,
    confirmation_state: str = "",
    failure_detail: str = "",
) -> Dict[str, Any]:
    normalized_campaign_id = _stringify(campaign_id)
    normalized_account_id = _stringify(account_id)
    normalized_lead_username = normalize_username(lead_username)
    normalized_lead_id = _stringify(lead_id)
    lead_lookup_key = _build_campaign_dm_attempt_lookup_key(
        lead_id=normalized_lead_id,
        lead_username=normalized_lead_username,
    )
    if not normalized_campaign_id:
        raise LocalValidationError("Campaign id is required.")
    if not normalized_account_id:
        raise LocalValidationError("Account id is required.")
    if not normalized_lead_username and not normalized_lead_id:
        raise LocalValidationError("Lead username or lead id is required.")

    now = _utc_now()
    async with _connect() as db:
        existing_row = await _fetch_campaign_dm_attempt_row(
            db,
            campaign_id=normalized_campaign_id,
            account_id=normalized_account_id,
            lead_username=normalized_lead_username,
            lead_id=normalized_lead_id,
        )
        existing_attempt = _map_campaign_dm_attempt_row(existing_row) if existing_row is not None else None
        if existing_attempt is None:
            await db.execute(
                """
                INSERT INTO campaign_dm_attempts (
                    campaign_id,
                    account_id,
                    lead_id,
                    lead_lookup_key,
                    lead_username_normalized,
                    selected_strategy,
                    status,
                    sent_at,
                    confirmation_state,
                    failure_detail,
                    agent_device_id,
                    created_at,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    normalized_campaign_id,
                    normalized_account_id,
                    normalized_lead_id,
                    lead_lookup_key,
                    normalized_lead_username,
                    _stringify(selected_strategy),
                    _stringify(status),
                    sent_at,
                    _stringify(confirmation_state),
                    _stringify(failure_detail),
                    get_current_device_id(),
                    now,
                    now,
                ),
            )
        else:
            persisted_lead_id = normalized_lead_id or _stringify(existing_attempt.get("lead_id"))
            persisted_lookup_key = (
                lead_lookup_key
                or _stringify(existing_attempt.get("lead_lookup_key"))
                or _build_campaign_dm_attempt_lookup_key(
                    lead_id=persisted_lead_id,
                    lead_username=_stringify(existing_attempt.get("lead_username_normalized")),
                )
            )
            persisted_username = _stringify(existing_attempt.get("lead_username_normalized"))
            if normalized_lead_username:
                if not persisted_username or persisted_username == normalized_lead_username:
                    persisted_username = normalized_lead_username
                elif persisted_lookup_key == _build_campaign_dm_attempt_lookup_key(
                    lead_id="",
                    lead_username=persisted_username,
                ):
                    persisted_username = normalized_lead_username
            await db.execute(
                """
                UPDATE campaign_dm_attempts
                SET
                    lead_id = ?,
                    lead_lookup_key = ?,
                    lead_username_normalized = ?,
                    selected_strategy = ?,
                    status = ?,
                    sent_at = ?,
                    confirmation_state = ?,
                    failure_detail = ?,
                    updated_at = ?
                WHERE agent_device_id = ? AND id = ?
                """,
                (
                    persisted_lead_id,
                    persisted_lookup_key,
                    persisted_username,
                    _stringify(selected_strategy) or _stringify(existing_attempt.get("selected_strategy")),
                    _stringify(status) or _stringify(existing_attempt.get("status")),
                    sent_at if sent_at is not None else existing_attempt.get("sent_at"),
                    _stringify(confirmation_state) or _stringify(existing_attempt.get("confirmation_state")),
                    _stringify(failure_detail),
                    now,
                    get_current_device_id(),
                    int(existing_attempt["id"]),
                ),
            )
        await db.commit()

    attempt = await get_campaign_dm_attempt(
        normalized_campaign_id,
        normalized_account_id,
        normalized_lead_username,
        lead_id=normalized_lead_id,
    )
    if attempt is None:
        raise LocalDataError("Failed to load campaign DM attempt after upsert.")
    return attempt


async def mark_account_challenged(
    account_id: int,
    *,
    challenge_type: str = "challenge",
    status_detail: str = "",
    cooldown_hours: int = ACCOUNT_CHALLENGE_COOLDOWN_HOURS,
    strategy: str = "",
    failure_class: str = "",
    evidence_source: str = "",
    current_url: str = "",
    lead_username: str = "",
) -> Dict[str, Any]:
    async with _connect() as db:
        existing = await _get_local_account_row(db, account_id)
        if not existing:
            raise LocalNotFoundError("That local account no longer exists.")
        now = _utc_now()
        await _ensure_account_daily_dm_state(db, existing)
        await _record_account_dm_attempt_event(
            db,
            account_id=account_id,
            was_success=False,
            was_restricted=True,
            restriction_type=challenge_type.strip() or "challenge",
            status_detail=status_detail,
            created_at=now,
        )
        await _sync_account_health_rollup(db, account_id=account_id)
        await _increment_account_strategy_metrics(
            db,
            account_id=account_id,
            strategy=strategy,
            was_success=False,
        )
        now_dt = _utc_now_datetime()
        cooldown_until = (now_dt + timedelta(hours=max(1, int(cooldown_hours)))).isoformat()
        next_health_score = max(
            MIN_ACCOUNT_HEALTH_SCORE,
            clamp_account_health_score(existing["health_score"]) - ACCOUNT_CHALLENGE_HEALTH_PENALTY,
        )
        return await _update_account_health_state(
            db,
            account_id=account_id,
            event_type=f"dm_cooldown:{challenge_type.strip() or 'challenge'}",
            strategy=strategy,
            failure_class=failure_class or challenge_type,
            evidence_source=evidence_source,
            current_url=current_url,
            lead_username=lead_username,
            next_health_score=next_health_score,
            cooldown_until=cooldown_until,
            cooldown_reason=challenge_type.strip() or "challenge",
            restriction_type=_stringify(existing["last_restriction_type"]),
            restriction_count=max(0, int(existing["restriction_count"] or 0)),
            last_restriction_at=existing["last_restriction_at"],
            status_detail=status_detail,
        )


async def mark_account_restricted(
    account_id: int,
    *,
    restriction_type: str,
    status_detail: str = "",
    strategy: str = "",
    failure_class: str = "",
    evidence_source: str = "",
    current_url: str = "",
    lead_username: str = "",
) -> Dict[str, Any]:
    normalized_restriction_type = restriction_type.strip() or "dm_thread_softban"
    async with _connect() as db:
        existing = await _get_local_account_row(db, account_id)
        if not existing:
            raise LocalNotFoundError("That local account no longer exists.")
        now = _utc_now()
        await _ensure_account_daily_dm_state(db, existing)
        await _record_account_dm_attempt_event(
            db,
            account_id=account_id,
            was_success=False,
            was_restricted=True,
            restriction_type=normalized_restriction_type,
            status_detail=status_detail,
            created_at=now,
        )
        now_dt = _utc_now_datetime()
        current_restriction_count = max(0, int(existing["restriction_count"] or 0))
        health_row = await _ensure_account_health_row(db, account_id)
        await _increment_account_strategy_metrics(
            db,
            account_id=account_id,
            strategy=strategy,
            was_success=False,
        )
        next_restriction_streak = max(0, int(health_row["restriction_streak"] or 0)) + 1
        cooldown_hours = 6 * (2 ** current_restriction_count)
        next_health_score = max(
            MIN_ACCOUNT_HEALTH_SCORE,
            clamp_account_health_score(existing["health_score"]) - ACCOUNT_RESTRICTION_HEALTH_PENALTY,
        )
        last_restriction_at = now_dt.isoformat()
        await _sync_account_health_rollup(
            db,
            account_id=account_id,
            restriction_streak=next_restriction_streak,
            last_restriction_at=last_restriction_at,
        )
        row = await _update_account_health_state(
            db,
            account_id=account_id,
            event_type=f"dm_restriction:{normalized_restriction_type}",
            strategy=strategy,
            failure_class=failure_class or normalized_restriction_type,
            evidence_source=evidence_source,
            current_url=current_url,
            lead_username=lead_username,
            next_health_score=next_health_score,
            cooldown_until=(now_dt + timedelta(hours=cooldown_hours)).isoformat(),
            cooldown_reason=normalized_restriction_type,
            restriction_type=normalized_restriction_type,
            restriction_count=current_restriction_count + 1,
            last_restriction_at=last_restriction_at,
            status_detail=status_detail,
        )
        row["applied_cooldown_hours"] = cooldown_hours
        return row


async def mark_local_account_login_running(
    account_id: int, status_detail: str = "opening browser"
) -> Dict[str, Any]:
    return await set_local_account_execution_state(
        account_id,
        login_job_state="running",
        status_detail=status_detail,
        touch_login_attempt=True,
        event_type="login_started",
    )


async def queue_local_account_login(account_id: int) -> Dict[str, Any]:
    now = _utc_now()
    async with _connect() as db:
        existing = await _get_local_account_row(db, account_id)
        if not existing:
            raise LocalNotFoundError("That local account no longer exists.")

        current_job_state = sanitize_login_job_state(existing["login_job_state"])
        current_status = sanitize_login_status(existing["login_status"])
        if current_job_state == "running":
            return (await _fetch_local_account_public_rows(db, [account_id]))[0]

        next_status_detail = "Login requested from the web panel. Waiting for local execution."

        await db.execute(
            """
            UPDATE local_accounts
            SET login_job_state = 'queued',
                login_requested_at = ?,
                status_detail = ?,
                last_login_error_code = NULL,
                updated_at = ?
            WHERE agent_device_id = ? AND id = ? AND deleted_at IS NULL
            """,
            (
                now,
                next_status_detail,
                now,
                get_current_device_id(),
                account_id,
            ),
        )
        await db.execute(
            """
            INSERT INTO account_login_events (
                account_id,
                event_type,
                login_job_state,
                login_status,
                status_detail,
                agent_device_id,
                created_at
            ) VALUES (?, 'login_requested', 'queued', ?, ?, ?, ?)
            """,
            (
                account_id,
                current_status,
                next_status_detail,
                get_current_device_id(),
                now,
            ),
        )
        await db.commit()
        return (await _fetch_local_account_public_rows(db, [account_id]))[0]


async def queue_local_account_logins(account_ids: List[int]) -> List[Dict[str, Any]]:
    queued_accounts: List[Dict[str, Any]] = []
    seen_ids = set()

    for account_id in account_ids:
        normalized_id = int(account_id)
        if normalized_id in seen_ids:
            continue
        seen_ids.add(normalized_id)
        queued_accounts.append(await queue_local_account_login(normalized_id))

    return queued_accounts


async def save_local_account_login_result(account_id: int, result: Dict[str, Any]) -> Dict[str, Any]:
    now = _utc_now()
    async with _connect() as db:
        existing = await _get_local_account_row(db, account_id)
        if not existing:
            raise LocalNotFoundError("That local account no longer exists.")

        touch_login_history = result.get("touch_login_history", True)
        preserve_login_status = bool(result.get("preserve_login_status"))
        login_status = (
            sanitize_login_status(existing["login_status"])
            if preserve_login_status
            else sanitize_login_status(result.get("status"))
        )
        login_job_state = sanitize_login_job_state(result.get("login_job_state"))
        status_detail = (result.get("status_detail") or "").strip()
        last_login_attempt_at = (
            result.get("last_login_attempt_at")
            or (now if touch_login_history else existing["last_login_attempt_at"])
        )
        last_login_result_at = (
            result.get("last_login_result_at")
            or (now if touch_login_history else existing["last_login_result_at"])
        )
        last_login_error_code = _stringify(result.get("error_code"))
        if not last_login_error_code and "last_login_error_code" in result:
            last_login_error_code = _stringify(result.get("last_login_error_code"))
        user_agent = _stringify(existing["user_agent"])
        locale = _stringify(existing["locale"])
        timezone_id = _stringify(existing["timezone_id"])
        runtime_user_agent = (
            _stringify(result.get("runtime_user_agent"))
            if "runtime_user_agent" in result
            else _stringify(existing["runtime_user_agent"])
        )
        runtime_locale = (
            _stringify(result.get("runtime_locale"))
            if "runtime_locale" in result
            else _stringify(existing["runtime_locale"])
        )
        runtime_timezone_id = (
            _stringify(result.get("runtime_timezone_id"))
            if "runtime_timezone_id" in result
            else _stringify(existing["runtime_timezone_id"])
        )
        runtime_fingerprint_checked_at = (
            result.get("runtime_fingerprint_checked_at")
            if "runtime_fingerprint_checked_at" in result
            else existing["runtime_fingerprint_checked_at"]
        )
        profile_key = (
            _stringify(result.get("profile_key"))
            or _stringify(existing["profile_key"])
            or resolve_account_storage_key(username=existing["normalized_username"] or "")
        )
        session_cookies = (
            _json_dumps(result.get("session_cookies"))
            if "session_cookies" in result
            else existing["session_cookies"]
        )
        cookies_extracted_at = (
            result.get("cookies_extracted_at")
            if "cookies_extracted_at" in result
            else existing["cookies_extracted_at"]
        )
        session_storage_state = (
            _json_dumps(result.get("session_storage_state"))
            if "session_storage_state" in result
            else existing["session_storage_state"]
        )
        session_state_extracted_at = (
            result.get("session_state_extracted_at")
            if "session_state_extracted_at" in result
            else existing["session_state_extracted_at"]
        )
        agent_device_id = (
            _stringify(result.get("agent_device_id")) or _stringify(existing["agent_device_id"])
        )
        last_seen_agent_at = result.get("last_seen_agent_at") or existing["last_seen_agent_at"]
        last_seen_agent_version = (
            _stringify(result.get("last_seen_agent_version"))
            or _stringify(existing["last_seen_agent_version"])
        )

        await db.execute(
            """
            UPDATE local_accounts
            SET login_status = ?,
                status_detail = ?,
                login_job_state = ?,
                last_login_attempt_at = ?,
                last_login_result_at = ?,
                last_login_error_code = ?,
                user_agent = ?,
                locale = ?,
                timezone_id = ?,
                runtime_user_agent = ?,
                runtime_locale = ?,
                runtime_timezone_id = ?,
                runtime_fingerprint_checked_at = ?,
                session_cookies = ?,
                cookies_extracted_at = ?,
                session_storage_state = ?,
                session_state_extracted_at = ?,
                agent_device_id = ?,
                profile_key = ?,
                last_seen_agent_at = ?,
                last_seen_agent_version = ?,
                updated_at = ?
            WHERE agent_device_id = ? AND id = ? AND deleted_at IS NULL
            """,
            (
                login_status,
                status_detail,
                login_job_state,
                last_login_attempt_at,
                last_login_result_at,
                last_login_error_code or None,
                user_agent or None,
                locale or None,
                timezone_id or None,
                runtime_user_agent or None,
                runtime_locale or None,
                runtime_timezone_id or None,
                runtime_fingerprint_checked_at,
                session_cookies,
                cookies_extracted_at,
                session_storage_state,
                session_state_extracted_at,
                agent_device_id or get_current_device_id(),
                profile_key,
                last_seen_agent_at,
                last_seen_agent_version or None,
                now,
                get_current_device_id(),
                account_id,
            ),
        )
        await db.execute(
            """
            INSERT INTO account_login_events (
                account_id,
                event_type,
                login_job_state,
                login_status,
                status_detail,
                agent_device_id,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                account_id,
                _stringify(result.get("event_type")) or ("login_result" if touch_login_history else "runtime_snapshot"),
                login_job_state,
                login_status,
                status_detail,
                get_current_device_id(),
                now,
            ),
        )
        await db.commit()
        return (await _fetch_local_account_public_rows(db, [account_id]))[0]


async def import_local_accounts(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    prepared_rows: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    seen_usernames = set()

    for row in rows:
        normalized_username = normalize_username(row.get("instagram_username") or row.get("username") or "")
        password = row.get("password") or ""
        secret_totp = (row.get("secret_totp") or row.get("secretTotp") or "").strip()
        row_number = row.get("row_number") or row.get("rowNumber")

        if not normalized_username:
            skipped.append({"row_number": row_number, "reason": "Missing username."})
            continue

        if not password:
            skipped.append(
                {
                    "row_number": row_number,
                    "reason": f"Missing password for @{normalized_username}.",
                }
            )
            continue

        if normalized_username in seen_usernames:
            skipped.append(
                {
                    "row_number": row_number,
                    "reason": f"Duplicate username @{normalized_username} in the same file.",
                }
            )
            continue

        try:
            proxy_values = _extract_account_proxy_values(
                {
                    "host": row.get("host"),
                    "port": row.get("port"),
                    "proxy_username": row.get("proxy_username"),
                    "proxy_password": row.get("proxy_password"),
                    "row_number": row_number,
                }
            )
        except LocalValidationError as error:
            skipped.append({"row_number": row_number, "reason": str(error)})
            continue

        seen_usernames.add(normalized_username)
        prepared_rows.append(
            {
                "row_number": row_number,
                "instagram_username": normalized_username,
                "password": password,
                "secret_totp": secret_totp,
                "proxy": proxy_values,
            }
        )

    if not prepared_rows:
        return {
            "total_rows": len(rows),
            "created_count": 0,
            "updated_count": 0,
            "skipped_count": len(skipped),
            "skipped": skipped,
        }

    async with _connect() as db:
        cursor = await db.execute(
            """
            SELECT id, normalized_username, assigned_proxy_id
            FROM local_accounts
            WHERE deleted_at IS NULL
            """
        )
        existing_rows = await cursor.fetchall()
        existing_by_username = {
            row["normalized_username"]: {
                "id": row["id"],
                "assigned_proxy_id": row["assigned_proxy_id"],
            }
            for row in existing_rows
        }

    created_count = 0
    updated_count = 0
    for row in prepared_rows:
        existing = existing_by_username.get(row["instagram_username"])
        try:
            assigned_proxy_id = existing["assigned_proxy_id"] if existing else None
            proxy_values = row.get("proxy")

            if proxy_values is not None:
                async with _connect() as db:
                    matching_proxy = await _get_local_proxy_row_by_key(
                        db,
                        proxy_values["host"],
                        proxy_values["port"],
                        proxy_values["username"],
                    )
                    target_account_id = existing["id"] if existing else None

                    if matching_proxy is not None:
                        matching_proxy_id = int(matching_proxy["id"])
                        owner_account_id = matching_proxy["owned_by_account_id"]
                        if owner_account_id not in (None, target_account_id):
                            skipped.append(
                                {
                                    "row_number": row["row_number"],
                                    "row": row["row_number"],
                                    "error": "proxy_in_use",
                                    "reason": (
                                        f"Proxy {format_proxy_label(proxy_values['host'], proxy_values['port'], proxy_values['username'])} "
                                        "already belongs to another account."
                                    ),
                                }
                            )
                            continue

                        conflicting_account = await get_account_by_proxy_id(
                            db,
                            matching_proxy_id,
                            exclude_account_id=target_account_id,
                        )
                        if conflicting_account is not None:
                            skipped.append(
                                {
                                    "row_number": row["row_number"],
                                    "row": row["row_number"],
                                    "error": "proxy_already_assigned",
                                    "assigned_to_account_id": int(conflicting_account["id"]),
                                    "reason": "Selected proxy is already assigned to another active account.",
                                }
                            )
                            continue

                        assigned_proxy_id = matching_proxy_id
                    elif existing:
                        created_proxy = await create_local_proxy(
                            {
                                "host": proxy_values["host"],
                                "port": proxy_values["port"],
                                "username": proxy_values["username"],
                                "password": proxy_values["password"],
                                "owned_by_account_id": existing["id"],
                            }
                        )
                        assigned_proxy_id = int(created_proxy["id"])

            if existing:
                await update_local_account(
                    existing["id"],
                    {
                        "instagram_username": row["instagram_username"],
                        "password": row["password"],
                        "secret_totp": row["secret_totp"],
                        "assigned_proxy_id": assigned_proxy_id,
                    },
                )
                updated_count += 1
            else:
                create_values = {
                    "instagram_username": row["instagram_username"],
                    "password": row["password"],
                    "secret_totp": row["secret_totp"],
                }
                if proxy_values is not None and assigned_proxy_id is None:
                    create_values["proxy"] = proxy_values
                else:
                    create_values["assigned_proxy_id"] = assigned_proxy_id
                created_account = await create_local_account(create_values)
                existing_by_username[row["instagram_username"]] = {
                    "id": created_account["id"],
                    "assigned_proxy_id": created_account["assigned_proxy_id"],
                }
                created_count += 1
                continue

            refreshed_accounts = await list_local_accounts([existing["id"]])
            if refreshed_accounts:
                existing_by_username[row["instagram_username"]] = {
                    "id": refreshed_accounts[0]["id"],
                    "assigned_proxy_id": refreshed_accounts[0]["assigned_proxy_id"],
                }
        except LocalConflictError as error:
            skipped.append(
                {
                    "row_number": row["row_number"],
                    "row": row["row_number"],
                    "error": error.error,
                    **error.details,
                    "reason": error.message,
                }
            )
        except LocalValidationError as error:
            skipped.append({"row_number": row["row_number"], "reason": str(error)})

    return {
        "total_rows": len(rows),
        "created_count": created_count,
        "updated_count": updated_count,
        "skipped_count": len(skipped),
        "skipped": skipped,
    }


async def list_local_proxies() -> List[Dict[str, Any]]:
    async with _connect() as db:
        return await _fetch_local_proxy_public_rows(db)


async def create_local_proxy(values: Dict[str, Any]) -> Dict[str, Any]:
    host, protocol, parsed_port = split_proxy_endpoint(
        values.get("host") or "",
        values.get("protocol"),
    )
    username = (values.get("username") or "").strip()
    password = values.get("password") or ""
    owned_by_account_id = values.get("owned_by_account_id")
    is_pool_proxy = coerce_is_active(values.get("is_pool_proxy") if "is_pool_proxy" in values else values.get("isPoolProxy"), default=owned_by_account_id in (None, ""))
    now = _utc_now()

    try:
        port = int(values.get("port") or parsed_port)
    except (TypeError, ValueError) as exc:
        raise LocalValidationError("Port must be a whole number between 1 and 65535.") from exc

    if not host:
        raise LocalValidationError("Proxy host/IP is required.")

    if port < 1 or port > 65535:
        raise LocalValidationError("Port must be a whole number between 1 and 65535.")

    async with _connect() as db:
        try:
            proxy_id = await _insert_local_proxy_row(
                db,
                host=host,
                port=port,
                username=username,
                password=password,
                protocol=protocol,
                timezone_id=(values.get("timezone_id") or DEFAULT_TIMEZONE_ID) if values.get("timezone_id") else None,
                country_code=(values.get("country_code") or "").strip() or None,
                country_name=(values.get("country_name") or "").strip() or None,
                region_name=(values.get("region_name") or "").strip() or None,
                city=(values.get("city") or "").strip() or None,
                resolved_ip=(values.get("resolved_ip") or "").strip() or None,
                timezone_source=(values.get("timezone_source") or "").strip() or None,
                timezone_resolved_at=values.get("timezone_resolved_at") or None,
                owned_by_account_id=owned_by_account_id,
                now=now,
                is_pool_proxy=is_pool_proxy,
            )
        except aiosqlite.IntegrityError as exc:
            raise LocalValidationError("That proxy already exists in local storage.") from exc

        await db.commit()
        rows = await _fetch_local_proxy_public_rows(db)
        for row in rows:
            if row["id"] == proxy_id:
                return row
        raise LocalNotFoundError("The new proxy could not be loaded from local storage.")


async def update_local_proxy(proxy_id: int, values: Dict[str, Any]) -> Dict[str, Any]:
    host, protocol, parsed_port = split_proxy_endpoint(
        values.get("host") or "",
        values.get("protocol"),
    )
    username = (values.get("username") or "").strip()
    replacement_password = values.get("password")
    now = _utc_now()

    try:
        port = int(values.get("port") or parsed_port)
    except (TypeError, ValueError) as exc:
        raise LocalValidationError("Port must be a whole number between 1 and 65535.") from exc

    if not host:
        raise LocalValidationError("Proxy host/IP is required.")

    if port < 1 or port > 65535:
        raise LocalValidationError("Port must be a whole number between 1 and 65535.")

    async with _connect() as db:
        existing = await _get_local_proxy_row(db, proxy_id)
        if not existing:
            raise LocalNotFoundError("That local proxy no longer exists.")

        next_password = existing["password"] if replacement_password in (None, "") else replacement_password
        try:
            await db.execute(
                """
                UPDATE local_proxies
                SET host = ?,
                    port = ?,
                    username = ?,
                    password = ?,
                    protocol = ?,
                    timezone_id = ?,
                    country_code = ?,
                    country_name = ?,
                    region_name = ?,
                    city = ?,
                    resolved_ip = ?,
                    timezone_source = ?,
                    timezone_resolved_at = ?,
                    is_pool_proxy = ?,
                    client_user_id = ?,
                    updated_at = ?
                WHERE agent_device_id = ? AND id = ? AND deleted_at IS NULL
                """,
                (
                    host,
                    port,
                    username,
                    next_password,
                    protocol or existing["protocol"] or "http",
                    (values.get("timezone_id") or existing["timezone_id"] or None),
                    (values.get("country_code") or existing["country_code"] or None),
                    (values.get("country_name") or existing["country_name"] or None),
                    (values.get("region_name") or existing["region_name"] or None),
                    (values.get("city") or existing["city"] or None),
                    (values.get("resolved_ip") or existing["resolved_ip"] or None),
                    (values.get("timezone_source") or existing["timezone_source"] or None),
                    (values.get("timezone_resolved_at") or existing["timezone_resolved_at"] or None),
                    int(coerce_is_active(values.get("is_pool_proxy") if "is_pool_proxy" in values else values.get("isPoolProxy"), default=bool(existing["is_pool_proxy"]))),
                    get_current_client_user_id() or None,
                    now,
                    get_current_device_id(),
                    proxy_id,
                ),
            )
        except aiosqlite.IntegrityError as exc:
            raise LocalValidationError("That proxy already exists in local storage.") from exc

        await db.commit()
        rows = await _fetch_local_proxy_public_rows(db)
        for row in rows:
            if row["id"] == proxy_id:
                return row
        raise LocalNotFoundError("That local proxy no longer exists.")


async def delete_local_proxy(proxy_id: int) -> None:
    async with _connect() as db:
        await hard_delete_local_proxy(db, proxy_id)
        await db.commit()


async def import_local_proxies(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    prepared_rows: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    seen_proxy_keys = set()

    for row in rows:
        host, protocol, parsed_port = split_proxy_endpoint(
            row.get("host") or "",
            row.get("protocol"),
        )
        username = (row.get("username") or "").strip()
        password = row.get("password") or ""
        row_number = row.get("row_number") or row.get("rowNumber")

        try:
            port = int(row.get("port") or parsed_port)
        except (TypeError, ValueError):
            port = 0

        if not host:
            skipped.append({"row_number": row_number, "reason": "Missing host/ip."})
            continue

        if port < 1 or port > 65535:
            skipped.append({"row_number": row_number, "reason": f"Invalid port for {host}."})
            continue

        proxy_key = f"{host}:{port}:{username}"
        if proxy_key in seen_proxy_keys:
            skipped.append(
                {
                    "row_number": row_number,
                    "reason": f"Duplicate proxy {format_proxy_label(host, port, username)} in the same file.",
                }
            )
            continue

        seen_proxy_keys.add(proxy_key)
        prepared_rows.append(
            {
                "host": host,
                "port": port,
                "username": username,
                "password": password,
                "protocol": protocol,
                "is_pool_proxy": True,
            }
        )

    if not prepared_rows:
        return {
            "total_rows": len(rows),
            "created_count": 0,
            "updated_count": 0,
            "skipped_count": len(skipped),
            "skipped": skipped,
        }

    async with _connect() as db:
        cursor = await db.execute(
            """
            SELECT id, host, port, username
            FROM local_proxies
            WHERE deleted_at IS NULL
            """
        )
        existing_rows = await cursor.fetchall()
        existing_by_key = {
            f"{row['host']}:{row['port']}:{row['username']}": row["id"] for row in existing_rows
        }

    created_count = 0
    updated_count = 0
    for row in prepared_rows:
        existing_id = existing_by_key.get(f"{row['host']}:{row['port']}:{row['username']}")
        if existing_id:
            updated_count += 1
            await update_local_proxy(existing_id, row)
        else:
            created_count += 1
            await create_local_proxy(row)

    return {
        "total_rows": len(rows),
        "created_count": created_count,
        "updated_count": updated_count,
        "skipped_count": len(skipped),
        "skipped": skipped,
    }


async def add_accounts(accounts: List[Dict[str, str]]) -> None:
    """Legacy worker helper kept for the existing campaign flow."""
    device_id = get_current_device_id()
    async with _connect() as db:
        for acc in accounts:
            username = acc.get("username")
            password = acc.get("password")
            totp = acc.get("totp")
            proxy_id = acc.get("proxy_id")
            try:
                await db.execute(
                    """
                    INSERT INTO accounts (username, password, totp, proxy_id, agent_device_id)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (username, password, totp, proxy_id, device_id),
                )
            except aiosqlite.IntegrityError:
                await db.execute(
                    """
                    UPDATE accounts
                    SET password = ?, totp = ?, proxy_id = ?, agent_device_id = ?
                    WHERE username = ? AND (agent_device_id = ? OR agent_device_id IS NULL)
                    """,
                    (password, totp, proxy_id, device_id, username, device_id),
                )
        await db.commit()


async def add_proxies(proxies: List[Dict[str, str]]) -> None:
    """Legacy worker helper kept for the existing campaign flow."""
    device_id = get_current_device_id()
    async with _connect() as db:
        for proxy in proxies:
            await db.execute(
                """
                INSERT INTO proxies (host, port, username, password, agent_device_id)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    proxy.get("host"),
                    proxy.get("port"),
                    proxy.get("username"),
                    proxy.get("password"),
                    device_id,
                ),
            )
        await db.commit()


async def get_accounts() -> List[Dict[str, str]]:
    """Return legacy worker accounts, including secrets, for campaign execution only."""
    async with _connect() as db:
        cursor = await db.execute(
            """
            SELECT id, username, password, totp, proxy_id
            FROM accounts
            WHERE agent_device_id = ?
            """,
            (get_current_device_id(),),
        )
        rows = await cursor.fetchall()
    return [
        {
            "id": row["id"],
            "username": row["username"],
            "password": row["password"],
            "totp": row["totp"],
            "proxy_id": row["proxy_id"],
        }
        for row in rows
    ]


async def get_proxy(proxy_id: Optional[int]) -> Optional[Dict[str, str]]:
    """Return a legacy worker proxy, including password, for execution only."""
    if proxy_id is None:
        return None
    async with _connect() as db:
        cursor = await db.execute(
            """
            SELECT id, host, port, username, password
            FROM proxies
            WHERE agent_device_id = ? AND id = ?
            """,
            _current_device_params(proxy_id),
        )
        row = await cursor.fetchone()
    if not row:
        return None
    return {
        "id": row["id"],
        "host": row["host"],
        "port": row["port"],
        "username": row["username"],
        "password": row["password"],
    }


LOCAL_LEAD_STATUSES = {"libre", "contactado", "rechazado"}


def sanitize_local_lead_status(value: Any = "libre") -> str:
    status = _stringify(value).lower()
    if status == "free":
        return "libre"
    if status == "contacted":
        return "contactado"
    if status == "rejected":
        return "rechazado"
    return status if status in LOCAL_LEAD_STATUSES else "libre"


def _map_local_lead_row(row: aiosqlite.Row) -> Dict[str, Any]:
    normalized_username = normalize_username(row["normalized_username"] or row["username"])
    return {
        "id": int(row["id"]),
        "username": normalized_username,
        "normalized_username": normalized_username,
        "status": sanitize_local_lead_status(row["status"]),
        "source": row["source"] or "manual",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"] or row["created_at"],
    }


def _map_message_variant_row(row: aiosqlite.Row) -> Dict[str, Any]:
    title = _stringify(row["title"]) or f"Mensaje {row['id']}"
    return {
        "id": int(row["id"]),
        "title": title,
        "body": _stringify(row["template"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"] or row["created_at"],
    }


async def list_local_leads() -> List[Dict[str, Any]]:
    async with _connect() as db:
        cursor = await db.execute(
            """
            SELECT id, username, normalized_username, status, source, created_at, updated_at
            FROM leads
            WHERE agent_device_id = ?
              AND client_user_id = ?
            ORDER BY updated_at DESC, id DESC
            """,
            (get_current_device_id(), get_current_client_user_id()),
        )
        rows = await cursor.fetchall()
    return [_map_local_lead_row(row) for row in rows]


async def save_local_lead(values: Dict[str, Any]) -> Dict[str, Any]:
    lead_id = _stringify(values.get("id"))
    normalized_username = normalize_username(values.get("username") or values.get("normalized_username") or "")
    if not normalized_username:
        raise LocalValidationError("Lead username is required.")
    status = sanitize_local_lead_status(values.get("status"))
    source = _stringify(values.get("source")) or "manual"
    now = _utc_now()

    device_id = get_current_device_id()
    client_user_id = get_current_client_user_id()
    async with _connect() as db:
        if lead_id:
            cursor = await db.execute(
                "SELECT id FROM leads WHERE agent_device_id = ? AND client_user_id = ? AND id = ?",
                (device_id, client_user_id, lead_id),
            )
            if await cursor.fetchone() is None:
                raise LocalNotFoundError("Lead not found.")
            try:
                await db.execute(
                    """
                    UPDATE leads
                    SET username = ?, normalized_username = ?, status = ?, source = ?, updated_at = ?
                    WHERE agent_device_id = ? AND client_user_id = ? AND id = ?
                    """,
                    (normalized_username, normalized_username, status, source, now, device_id, client_user_id, lead_id),
                )
            except aiosqlite.IntegrityError as error:
                raise LocalConflictError("lead_exists", "That lead already exists.") from error
        else:
            try:
                await db.execute(
                    """
                    INSERT INTO leads (
                        username, normalized_username, status, source,
                        agent_device_id, client_user_id, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (normalized_username, normalized_username, status, source, device_id, client_user_id, now, now),
                )
            except aiosqlite.IntegrityError as error:
                raise LocalConflictError("lead_exists", "That lead already exists.") from error
        await db.commit()
        cursor = await db.execute(
            """
            SELECT id, username, normalized_username, status, source, created_at, updated_at
            FROM leads
            WHERE agent_device_id = ? AND client_user_id = ? AND normalized_username = ?
            """,
            (device_id, client_user_id, normalized_username),
        )
        row = await cursor.fetchone()
    if row is None:
        raise LocalDataError("Failed to load saved lead.")
    return _map_local_lead_row(row)


async def import_local_leads(usernames: List[str], status: str = "libre") -> Dict[str, int]:
    normalized_usernames = []
    seen = set()
    for username in usernames:
        normalized = normalize_username(username)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        normalized_usernames.append(normalized)
    if not normalized_usernames:
        return {"inserted_count": 0, "duplicate_count": 0}

    now = _utc_now()
    device_id = get_current_device_id()
    client_user_id = get_current_client_user_id()
    inserted_count = 0
    duplicate_count = 0
    async with _connect() as db:
        for username in normalized_usernames:
            try:
                await db.execute(
                    """
                    INSERT INTO leads (
                        username, normalized_username, status, source,
                        agent_device_id, client_user_id, created_at, updated_at
                    )
                    VALUES (?, ?, ?, 'bulk import', ?, ?, ?, ?)
                    """,
                    (username, username, sanitize_local_lead_status(status), device_id, client_user_id, now, now),
                )
                inserted_count += 1
            except aiosqlite.IntegrityError:
                duplicate_count += 1
        await db.commit()
    return {"inserted_count": inserted_count, "duplicate_count": duplicate_count}


async def delete_local_leads(ids: Optional[List[Any]] = None, status: str = "all") -> None:
    normalized_ids = [_stringify(value) for value in (ids or []) if _stringify(value)]
    filters = ["agent_device_id = ?", "client_user_id = ?"]
    params: List[Any] = [get_current_device_id(), get_current_client_user_id()]
    if status != "all":
        filters.append("status = ?")
        params.append(sanitize_local_lead_status(status))
    if normalized_ids:
        placeholders = ", ".join("?" for _ in normalized_ids)
        filters.append(f"id IN ({placeholders})")
        params.extend(normalized_ids)
    query = "DELETE FROM leads WHERE " + " AND ".join(filters)
    async with _connect() as db:
        await db.execute(query, params)
        await db.commit()


async def list_free_local_leads() -> List[Dict[str, Any]]:
    async with _connect() as db:
        cursor = await db.execute(
            """
            SELECT id, username, normalized_username, status, source, created_at, updated_at
            FROM leads
            WHERE agent_device_id = ?
              AND client_user_id = ?
              AND status IN ('libre', 'free')
            ORDER BY id ASC
            """,
            (get_current_device_id(), get_current_client_user_id()),
        )
        rows = await cursor.fetchall()
    return [_map_local_lead_row(row) for row in rows]


async def mark_local_lead_rejected(lead_id: Any) -> Optional[Dict[str, Any]]:
    now = _utc_now()
    device_id = get_current_device_id()
    client_user_id = get_current_client_user_id()
    async with _connect() as db:
        await db.execute(
            """
            UPDATE leads
            SET status = 'rechazado', updated_at = ?
            WHERE agent_device_id = ? AND client_user_id = ? AND id = ?
            """,
            (now, device_id, client_user_id, _stringify(lead_id)),
        )
        await db.commit()
        cursor = await db.execute(
            """
            SELECT id, username, normalized_username, status, source, created_at, updated_at
            FROM leads
            WHERE agent_device_id = ? AND client_user_id = ? AND id = ?
            """,
            (device_id, client_user_id, _stringify(lead_id)),
        )
        row = await cursor.fetchone()
    return _map_local_lead_row(row) if row is not None else None


async def list_local_message_variants() -> List[Dict[str, Any]]:
    async with _connect() as db:
        cursor = await db.execute(
            """
            SELECT id, title, template, created_at, updated_at
            FROM messages
            WHERE agent_device_id = ?
              AND client_user_id = ?
            ORDER BY updated_at DESC, id DESC
            """,
            (get_current_device_id(), get_current_client_user_id()),
        )
        rows = await cursor.fetchall()
    return [_map_message_variant_row(row) for row in rows]


async def save_local_message_variant(values: Dict[str, Any]) -> Dict[str, Any]:
    message_id = _stringify(values.get("id"))
    title = _stringify(values.get("title")) or "Mensaje"
    body = _stringify(values.get("body") or values.get("template"))
    if not body:
        raise LocalValidationError("Message body is required.")
    now = _utc_now()
    device_id = get_current_device_id()
    client_user_id = get_current_client_user_id()

    async with _connect() as db:
        if message_id:
            cursor = await db.execute(
                "SELECT id FROM messages WHERE agent_device_id = ? AND client_user_id = ? AND id = ?",
                (device_id, client_user_id, message_id),
            )
            if await cursor.fetchone() is None:
                raise LocalNotFoundError("Message variant not found.")
            await db.execute(
                """
                UPDATE messages
                SET title = ?, template = ?, updated_at = ?
                WHERE agent_device_id = ? AND client_user_id = ? AND id = ?
                """,
                (title, body, now, device_id, client_user_id, message_id),
            )
            row_id = message_id
        else:
            cursor = await db.execute(
                """
                INSERT INTO messages (title, template, agent_device_id, client_user_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (title, body, device_id, client_user_id, now, now),
            )
            row_id = cursor.lastrowid
        await db.commit()
        cursor = await db.execute(
            """
            SELECT id, title, template, created_at, updated_at
            FROM messages
            WHERE agent_device_id = ? AND client_user_id = ? AND id = ?
            """,
            (device_id, client_user_id, row_id),
        )
        row = await cursor.fetchone()
    if row is None:
        raise LocalDataError("Failed to load saved message variant.")
    return _map_message_variant_row(row)


async def delete_local_message_variant(message_id: Any) -> None:
    async with _connect() as db:
        await db.execute(
            "DELETE FROM messages WHERE agent_device_id = ? AND client_user_id = ? AND id = ?",
            _current_device_params(get_current_client_user_id(), _stringify(message_id)),
        )
        await db.commit()


async def get_local_workspace_settings() -> Dict[str, Any]:
    async with _connect() as db:
        cursor = await db.execute(
            """
            SELECT *
            FROM workspace_settings
            WHERE agent_device_id = ? AND client_user_id = ?
            ORDER BY updated_at DESC, created_at DESC, id DESC
            LIMIT 1
            """,
            (get_current_device_id(), get_current_client_user_id()),
        )
        row = await cursor.fetchone()
    if row is None:
        return {
            "exists": False,
            "messages_per_account": 25,
            "min_delay_seconds": 45,
            "max_delay_seconds": 120,
            "max_failures": 3,
            "simultaneous_workers": 2,
            "accounts_per_worker": 3,
            "created_at": None,
            "updated_at": None,
        }
    return {
        "exists": True,
        "messages_per_account": int(row["messages_per_account"] or 25),
        "min_delay_seconds": int(row["min_delay_seconds"] or 45),
        "max_delay_seconds": int(row["max_delay_seconds"] or 120),
        "max_failures": int(row["max_failures"] or 3),
        "simultaneous_workers": int(row["simultaneous_workers"] or 2),
        "accounts_per_worker": int(row["accounts_per_worker"] or 3),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"] or row["created_at"],
    }


async def save_local_workspace_settings(values: Dict[str, Any]) -> Dict[str, Any]:
    def positive_int(*keys: str, default: int) -> int:
        for key in keys:
            if key in values:
                try:
                    return max(1, int(values.get(key)))
                except (TypeError, ValueError):
                    break
        return default

    def nonnegative_int(*keys: str, default: int) -> int:
        for key in keys:
            if key in values:
                try:
                    return max(0, int(values.get(key)))
                except (TypeError, ValueError):
                    break
        return default

    messages_per_account = positive_int("messages_per_account", "messagesPerAccount", default=25)
    min_delay_seconds = nonnegative_int("min_delay_seconds", "minDelaySeconds", default=45)
    max_delay_seconds = nonnegative_int("max_delay_seconds", "maxDelaySeconds", default=120)
    if max_delay_seconds < min_delay_seconds:
        max_delay_seconds = min_delay_seconds
    max_failures = nonnegative_int("max_failures", "maxFailures", default=3)
    simultaneous_workers = positive_int("simultaneous_workers", "simultaneousWorkers", default=2)
    accounts_per_worker = positive_int("accounts_per_worker", "accountsPerWorker", default=3)
    now = _utc_now()
    device_id = get_current_device_id()
    client_user_id = get_current_client_user_id()

    async with _connect() as db:
        cursor = await db.execute(
            """
            SELECT id, created_at
            FROM workspace_settings
            WHERE agent_device_id = ? AND client_user_id = ?
            ORDER BY updated_at DESC, created_at DESC, id DESC
            LIMIT 1
            """,
            (device_id, client_user_id),
        )
        existing = await cursor.fetchone()
        created_at = existing["created_at"] if existing is not None else now
        if existing is not None:
            await db.execute(
                """
                UPDATE workspace_settings
                SET messages_per_account = ?,
                    min_delay_seconds = ?,
                    max_delay_seconds = ?,
                    max_failures = ?,
                    simultaneous_workers = ?,
                    accounts_per_worker = ?,
                    updated_at = ?
                WHERE agent_device_id = ? AND client_user_id = ? AND id = ?
                """,
                (
                    messages_per_account,
                    min_delay_seconds,
                    max_delay_seconds,
                    max_failures,
                    simultaneous_workers,
                    accounts_per_worker,
                    now,
                    device_id,
                    client_user_id,
                    int(existing["id"]),
                ),
            )
        else:
            await db.execute(
                """
                INSERT INTO workspace_settings (
                    messages_per_account, min_delay_seconds, max_delay_seconds,
                    max_failures, simultaneous_workers, accounts_per_worker,
                    agent_device_id, client_user_id, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    messages_per_account,
                    min_delay_seconds,
                    max_delay_seconds,
                    max_failures,
                    simultaneous_workers,
                    accounts_per_worker,
                    device_id,
                    client_user_id,
                    created_at,
                    now,
                ),
            )
        await db.commit()
    return await get_local_workspace_settings()


async def add_leads(usernames: List[str]) -> None:
    await import_local_leads(usernames, "libre")


async def add_messages(templates: List[str]) -> None:
    for template in templates:
        await save_local_message_variant({"title": "Mensaje", "body": template})


async def get_next_lead() -> Optional[Tuple[int, str]]:
    leads = await list_free_local_leads()
    if not leads:
        return None
    lead = leads[0]
    return (int(lead["id"]), lead["username"])


async def list_warmup_leads(limit: int = 250) -> List[Dict[str, Any]]:
    normalized_limit = max(1, min(int(limit or 250), 1000))
    async with _connect() as db:
        cursor = await db.execute(
            """
            SELECT id, username, status
            FROM leads
            WHERE agent_device_id = ?
              AND TRIM(COALESCE(username, '')) <> ''
            ORDER BY RANDOM()
            LIMIT ?
            """,
            (get_current_device_id(), normalized_limit),
        )
        rows = await cursor.fetchall()
    return [
        {
            "id": int(row["id"]),
            "username": normalize_username(row["username"]),
            "status": row["status"] or "",
        }
        for row in rows
        if normalize_username(row["username"])
    ]


async def mark_lead_contacted(lead_id: int) -> None:
    async with _connect() as db:
        await db.execute(
            """
            UPDATE leads
            SET status = 'contactado',
                last_contacted_at = CURRENT_TIMESTAMP,
                updated_at = ?
            WHERE agent_device_id = ? AND id = ?
            """,
            (_utc_now(), get_current_device_id(), lead_id),
        )
        await db.commit()


async def mark_lead_rejected(lead_id: int) -> None:
    await mark_local_lead_rejected(lead_id)


async def round_robin_messages() -> List[str]:
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT template FROM messages WHERE agent_device_id = ? ORDER BY id",
            (get_current_device_id(),),
        )
        rows = await cursor.fetchall()
    return [row["template"] for row in rows]
