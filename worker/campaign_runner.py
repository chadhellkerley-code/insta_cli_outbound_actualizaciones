"""
Orquestador de campanas de DM.

Mantiene el estado de ejecucion y expone que usuarios estan participando en la
campana activa para poder bloquear operaciones incompatibles, como el borrado
de una cuenta que esta en uso.
"""

from __future__ import annotations

import asyncio
import csv
import io
import os
import random
import sqlite3
from collections import deque
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Deque, Dict, List, Optional

from . import database, instagram_idle, metadata_store as metadata
from . import session_manager

DEFAULT_ACCOUNTS_PER_WORKER = 3
DEFAULT_SIMULTANEOUS_WORKERS = 2
ARGENTINA_TIMEZONE = timezone(timedelta(hours=-3))


def _empty_campaign_totals() -> Dict[str, int]:
    return {
        "leads_contacted": 0,
        "leads_pending": 0,
        "leads_failed": 0,
        "messages_sent": 0,
    }


def _build_campaign_state(
    status: str = "idle",
    workers: Optional[List[Dict[str, Any]]] = None,
    totals: Optional[Dict[str, int]] = None,
) -> Dict[str, Any]:
    return {
        "status": status,
        "workers": workers or [],
        "totals": totals or _empty_campaign_totals(),
    }


CAMPAIGN_STATE: Dict[str, Any] = _build_campaign_state()
_STATE_FIELD_UNSET = object()


def get_campaign_state_snapshot() -> Dict[str, Any]:
    return deepcopy(CAMPAIGN_STATE)


def _format_argentina_day_key(now: datetime) -> str:
    return now.astimezone(ARGENTINA_TIMEZONE).date().isoformat()


def _argentina_day_start_utc(now: datetime) -> datetime:
    local_now = now.astimezone(ARGENTINA_TIMEZONE)
    local_midnight = datetime(
        local_now.year,
        local_now.month,
        local_now.day,
        tzinfo=ARGENTINA_TIMEZONE,
    )
    return local_midnight.astimezone(timezone.utc)


def _parse_day_key(value: str, field_name: str) -> datetime.date:
    normalized = str(value or "").strip()
    try:
        return datetime.strptime(normalized, "%Y-%m-%d").date()
    except ValueError as error:
        raise ValueError(f"{field_name} debe tener formato YYYY-MM-DD.") from error


def _normalize_weekdays(weekdays: Optional[Any]) -> List[int]:
    if weekdays is None or weekdays == "":
        return []

    if isinstance(weekdays, str):
        raw_values = [item.strip() for item in weekdays.split(",") if item.strip()]
    else:
        raw_values = list(weekdays)

    normalized: List[int] = []
    for raw_value in raw_values:
        try:
            weekday = int(raw_value)
        except (TypeError, ValueError) as error:
            raise ValueError("weekdays debe contener numeros del 1 al 7.") from error

        if weekday < 1 or weekday > 7:
            raise ValueError("weekdays debe contener numeros del 1 al 7.")
        if weekday not in normalized:
            normalized.append(weekday)

    return normalized


def _parse_event_timestamp(value: str) -> datetime:
    normalized = str(value or "").strip()
    if not normalized:
        return datetime.now(timezone.utc)
    try:
        parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(timezone.utc)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _format_argentina_date_label(value: str) -> str:
    parsed = _parse_event_timestamp(value).astimezone(ARGENTINA_TIMEZONE)
    return parsed.strftime("%d/%m/%Y")


@dataclass
class WorkerAccountState:
    account: Dict[str, Any]
    slot_number: int
    browser_handle: Any = None
    messages_sent: int = 0
    consecutive_failures: int = 0
    current_lead: str = ""
    status: str = "waiting"
    health_score: int = database.DEFAULT_ACCOUNT_HEALTH_SCORE
    cooldown_until: Optional[str] = None
    status_detail: str = ""
    restriction_count: int = 0


@dataclass
class WorkerSlot:
    worker_id: int
    capacity: int = DEFAULT_ACCOUNTS_PER_WORKER
    assigned_accounts: Deque[Dict[str, Any]] = field(default_factory=deque)
    active_accounts: Dict[int, WorkerAccountState] = field(default_factory=dict)


class CampaignRunner:
    def __init__(self) -> None:
        self.is_running: bool = False
        self.tasks: List[asyncio.Task] = []
        self.log_queue: asyncio.Queue[Any] = asyncio.Queue()
        self.templates: List[str] = []
        self.message_idx: int = 0
        self._active_usernames: set[str] = set()
        self._state_lock = asyncio.Lock()
        self._lead_lock = asyncio.Lock()
        self._message_lock = asyncio.Lock()
        self._browser_open_lock = asyncio.Lock()
        self._pending_leads: Deque[Dict[str, Any]] = deque()
        self.delay_min: float = 45.0
        self.delay_max: float = 120.0
        self.messages_per_account: int = 25
        self.max_failures: int = 3
        self.simultaneous_workers: int = DEFAULT_SIMULTANEOUS_WORKERS
        self.accounts_per_worker: int = DEFAULT_ACCOUNTS_PER_WORKER
        self.workspace_owner_id: str = ""
        self._browser_open_started: bool = False
        self._daily_metrics_day_key = _format_argentina_day_key(datetime.now(timezone.utc))
        self._daily_messages_sent = 0
        self._daily_messages_failed = 0
        self._daily_active_seconds = 0.0
        self._daily_active_started_at: Optional[datetime] = None
        self._ensure_daily_metrics_table()
        self._ensure_daily_dm_events_table()
        self._load_daily_metrics_for_day(self._daily_metrics_day_key)
        self._reset_campaign_state(status="idle")

    def _now_timestamp(self) -> str:
        return datetime.now().astimezone().strftime("%H:%M:%S")

    def _normalize_delay_bounds(self, delay_min: Any, delay_max: Any) -> tuple[float, float]:
        try:
            parsed_min = float(delay_min)
        except (TypeError, ValueError):
            parsed_min = 45.0

        try:
            parsed_max = float(delay_max)
        except (TypeError, ValueError):
            parsed_max = 120.0

        if parsed_min < 0:
            parsed_min = 45.0

        if parsed_max < 0:
            parsed_max = 120.0

        if parsed_min > parsed_max:
            parsed_min, parsed_max = parsed_max, parsed_min

        return parsed_min, parsed_max

    def _normalize_simultaneous_workers(self, value: Any) -> int:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            parsed = DEFAULT_SIMULTANEOUS_WORKERS
        return max(1, parsed)

    def _normalize_accounts_per_worker(self, value: Any) -> int:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            parsed = DEFAULT_ACCOUNTS_PER_WORKER
        return max(1, parsed)

    def _now_utc(self) -> datetime:
        return datetime.now(timezone.utc)

    def _current_device_id(self) -> str:
        return database.get_current_device_id()

    def _ensure_daily_metrics_table(self) -> None:
        device_id = self._current_device_id()
        with sqlite3.connect(database.DATABASE_FILE) as db:
            columns = [
                row[1]
                for row in db.execute("PRAGMA table_info(daily_metrics)").fetchall()
            ]
            if not columns:
                db.execute(
                    """
                    CREATE TABLE daily_metrics (
                        agent_device_id TEXT NOT NULL,
                        date TEXT NOT NULL,
                        messages_sent INTEGER NOT NULL DEFAULT 0,
                        messages_failed INTEGER NOT NULL DEFAULT 0,
                        active_seconds INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (agent_device_id, date)
                    )
                    """
                )
            elif "agent_device_id" not in columns:
                db.execute(
                    """
                    CREATE TABLE daily_metrics_migrated (
                        agent_device_id TEXT NOT NULL,
                        date TEXT NOT NULL,
                        messages_sent INTEGER NOT NULL DEFAULT 0,
                        messages_failed INTEGER NOT NULL DEFAULT 0,
                        active_seconds INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (agent_device_id, date)
                    )
                    """
                )
                db.execute(
                    """
                    INSERT INTO daily_metrics_migrated (
                        agent_device_id, date, messages_sent, messages_failed, active_seconds
                    )
                    SELECT ?, date, messages_sent, messages_failed, active_seconds
                    FROM daily_metrics
                    """,
                    (device_id,),
                )
                db.execute("DROP TABLE daily_metrics")
                db.execute("ALTER TABLE daily_metrics_migrated RENAME TO daily_metrics")
            db.commit()

    def _ensure_daily_dm_events_table(self) -> None:
        with sqlite3.connect(database.DATABASE_FILE) as db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS daily_dm_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    day_key TEXT NOT NULL,
                    event_timestamp TEXT NOT NULL,
                    account_id TEXT,
                    account_username TEXT NOT NULL DEFAULT '',
                    lead_username TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    failure_detail TEXT NOT NULL DEFAULT '',
                    failure_class TEXT NOT NULL DEFAULT '',
                    evidence_source TEXT NOT NULL DEFAULT '',
                    current_url TEXT NOT NULL DEFAULT '',
                    strategy TEXT NOT NULL DEFAULT '',
                    client_user_id TEXT NOT NULL DEFAULT '',
                    agent_device_id TEXT NOT NULL DEFAULT ''
                )
                """
            )
            try:
                db.execute(
                    "ALTER TABLE daily_dm_events ADD COLUMN agent_device_id TEXT NOT NULL DEFAULT ''"
                )
            except sqlite3.OperationalError as error:
                if "duplicate column name: agent_device_id" != str(error).strip().lower():
                    raise
            db.execute(
                """
                UPDATE daily_dm_events
                SET agent_device_id = ?
                WHERE agent_device_id IS NULL OR TRIM(agent_device_id) = ''
                """,
                (self._current_device_id(),),
            )
            for column_name in (
                "failure_class",
                "evidence_source",
                "current_url",
                "strategy",
                "client_user_id",
            ):
                try:
                    db.execute(
                        f"""
                        ALTER TABLE daily_dm_events
                        ADD COLUMN {column_name} TEXT NOT NULL DEFAULT ''
                        """
                    )
                except sqlite3.OperationalError as error:
                    if f"duplicate column name: {column_name}" != str(error).strip().lower():
                        raise
            db.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_daily_dm_events_day_key_timestamp
                ON daily_dm_events (day_key, event_timestamp DESC, id DESC)
                """
            )
            db.commit()

    def _load_daily_metrics_for_day(self, day_key: str) -> None:
        with sqlite3.connect(database.DATABASE_FILE) as db:
            row = db.execute(
                """
                SELECT messages_sent, messages_failed, active_seconds
                FROM daily_metrics
                WHERE agent_device_id = ? AND date = ?
                """,
                (self._current_device_id(), day_key),
            ).fetchone()

        if row is None:
            self._daily_messages_sent = 0
            self._daily_messages_failed = 0
            self._daily_active_seconds = 0.0
            return

        self._daily_messages_sent = int(row[0] or 0)
        self._daily_messages_failed = int(row[1] or 0)
        self._daily_active_seconds = float(int(row[2] or 0))

    def _persist_daily_metrics(
        self,
        *,
        day_key: Optional[str] = None,
        messages_sent: Optional[int] = None,
        messages_failed: Optional[int] = None,
        active_seconds: Optional[float] = None,
    ) -> None:
        metrics_day_key = day_key or self._daily_metrics_day_key
        persisted_messages_sent = int(
            self._daily_messages_sent if messages_sent is None else messages_sent
        )
        persisted_messages_failed = int(
            self._daily_messages_failed if messages_failed is None else messages_failed
        )
        persisted_active_seconds = int(
            max(0, self._daily_active_seconds if active_seconds is None else active_seconds)
        )

        device_id = self._current_device_id()
        with sqlite3.connect(database.DATABASE_FILE) as db:
            db.execute(
                """
                INSERT INTO daily_metrics (
                    agent_device_id, date, messages_sent, messages_failed, active_seconds
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(agent_device_id, date) DO UPDATE SET
                    messages_sent = excluded.messages_sent,
                    messages_failed = excluded.messages_failed,
                    active_seconds = excluded.active_seconds
                """,
                (
                    device_id,
                    metrics_day_key,
                    persisted_messages_sent,
                    persisted_messages_failed,
                    persisted_active_seconds,
                ),
            )
            db.commit()

    def _sync_daily_metrics(self, now: Optional[datetime] = None) -> datetime:
        current = now or self._now_utc()
        next_day_key = _format_argentina_day_key(current)

        if next_day_key != self._daily_metrics_day_key:
            previous_day_key = self._daily_metrics_day_key
            previous_day_cutoff = _argentina_day_start_utc(current)
            previous_messages_sent = int(self._daily_messages_sent)
            previous_messages_failed = int(self._daily_messages_failed)
            previous_active_seconds = float(self._daily_active_seconds)
            was_tracking_activity = self._daily_active_started_at is not None

            if self._daily_active_started_at is not None:
                segment_start = self._daily_active_started_at
                if segment_start < previous_day_cutoff:
                    previous_active_seconds += max(
                        0.0, (previous_day_cutoff - segment_start).total_seconds()
                    )
                self._daily_active_started_at = previous_day_cutoff

            self._persist_daily_metrics(
                day_key=previous_day_key,
                messages_sent=previous_messages_sent,
                messages_failed=previous_messages_failed,
                active_seconds=previous_active_seconds,
            )

            self._daily_metrics_day_key = next_day_key
            self._load_daily_metrics_for_day(next_day_key)

            if was_tracking_activity:
                self._daily_active_started_at = previous_day_cutoff

        return current

    def _start_daily_activity_tracking(self, now: Optional[datetime] = None) -> None:
        current = self._sync_daily_metrics(now)
        if self._daily_active_started_at is None:
            self._daily_active_started_at = current

    def _stop_daily_activity_tracking(self, now: Optional[datetime] = None) -> None:
        current = self._sync_daily_metrics(now)

        if self._daily_active_started_at is None:
            return

        segment_start = max(self._daily_active_started_at, _argentina_day_start_utc(current))
        self._daily_active_seconds += max(0.0, (current - segment_start).total_seconds())
        self._daily_active_started_at = None
        self._persist_daily_metrics()

    def _increment_daily_messages_sent(self, amount: int = 1) -> None:
        self._sync_daily_metrics()
        self._daily_messages_sent = max(0, int(self._daily_messages_sent) + int(amount))
        self._persist_daily_metrics()

    def _increment_daily_messages_failed(self, amount: int = 1) -> None:
        self._sync_daily_metrics()
        self._daily_messages_failed = max(0, int(self._daily_messages_failed) + int(amount))
        self._persist_daily_metrics()

    def _record_daily_dm_event(
        self,
        account: Dict[str, Any],
        lead_username: str,
        *,
        status: str,
        failure_detail: str = "",
        failure_class: str = "",
        evidence_source: str = "",
        current_url: str = "",
        strategy: str = "",
    ) -> None:
        normalized_status = str(status or "").strip().lower()
        if normalized_status not in {
            "sent",
            "failed",
            "pending_confirmation",
            "already_pending_confirmation",
            "already_sent",
        }:
            return

        normalized_lead_username = str(lead_username or "").strip()
        if not normalized_lead_username:
            return

        current = self._sync_daily_metrics()
        account_id = str(account.get("id") or "").strip() or None
        account_username = str(
            account.get("instagram_username")
            or account.get("username")
            or account.get("normalized_username")
            or ""
        ).strip()
        client_user_id = str(
            account.get("client_user_id")
            or account.get("owner_id")
            or account.get("ownerId")
            or ""
        ).strip()

        with sqlite3.connect(database.DATABASE_FILE) as db:
            db.execute(
                """
                INSERT INTO daily_dm_events (
                    day_key,
                    event_timestamp,
                    account_id,
                    account_username,
                    lead_username,
                    status,
                    failure_detail,
                    failure_class,
                    evidence_source,
                    current_url,
                    strategy,
                    client_user_id,
                    agent_device_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self._daily_metrics_day_key,
                    current.isoformat(),
                    account_id,
                    account_username,
                    normalized_lead_username,
                    normalized_status,
                    str(failure_detail or "").strip(),
                    str(failure_class or "").strip(),
                    str(evidence_source or "").strip(),
                    str(current_url or "").strip(),
                    str(strategy or "").strip(),
                    client_user_id,
                    self._current_device_id(),
                ),
            )
            db.commit()

    def get_daily_metrics_snapshot(self) -> Dict[str, Any]:
        current = self._sync_daily_metrics()
        active_seconds = float(self._daily_active_seconds)

        if self._daily_active_started_at is not None:
            segment_start = max(self._daily_active_started_at, _argentina_day_start_utc(current))
            active_seconds += max(0.0, (current - segment_start).total_seconds())

        return {
            "dayKey": self._daily_metrics_day_key,
            "messagesSentToday": int(self._daily_messages_sent),
            "messagesFailedToday": int(self._daily_messages_failed),
            "activeSecondsToday": int(active_seconds),
        }

    def get_daily_dm_activity_snapshot(self) -> Dict[str, Any]:
        snapshot = self.get_daily_metrics_snapshot()

        with sqlite3.connect(database.DATABASE_FILE) as db:
            rows = db.execute(
                """
                SELECT
                    id,
                    event_timestamp,
                    account_id,
                    account_username,
                    lead_username,
                    status,
                    failure_detail,
                    client_user_id
                FROM daily_dm_events
                WHERE agent_device_id = ? AND day_key = ?
                ORDER BY event_timestamp DESC, id DESC
                """,
                (self._current_device_id(), snapshot["dayKey"]),
            ).fetchall()

        return {
            **snapshot,
            "events": [
                {
                    "id": int(row[0]),
                    "timestamp": row[1] or "",
                    "accountId": str(row[2] or ""),
                    "accountUsername": row[3] or "",
                    "leadUsername": row[4] or "",
                    "status": row[5] or "failed",
                    "failureDetail": row[6] or "",
                    "clientUserId": row[7] or "",
                }
                for row in rows
            ],
        }

    def get_dm_events_range(
        self,
        from_date: str,
        to_date: str,
        weekdays: Optional[Any] = None,
    ) -> Dict[str, Any]:
        start_date = _parse_day_key(from_date, "from")
        end_date = _parse_day_key(to_date, "to")
        if start_date > end_date:
            raise ValueError("from no puede ser posterior a to.")

        normalized_weekdays = _normalize_weekdays(weekdays)
        allowed_weekdays = set(normalized_weekdays)

        with sqlite3.connect(database.DATABASE_FILE) as db:
            rows = db.execute(
                """
                SELECT
                    id,
                    day_key,
                    event_timestamp,
                    account_id,
                    account_username,
                    lead_username,
                    status,
                    failure_detail,
                    client_user_id
                FROM daily_dm_events
                WHERE agent_device_id = ?
                  AND day_key >= ? AND day_key <= ?
                ORDER BY day_key DESC, event_timestamp DESC, id DESC
                """,
                (self._current_device_id(), start_date.isoformat(), end_date.isoformat()),
            ).fetchall()

        events: List[Dict[str, Any]] = []
        messages_sent = 0
        messages_failed = 0

        for row in rows:
            day_key = str(row[1] or "")
            try:
                event_day = _parse_day_key(day_key, "day_key")
            except ValueError:
                continue

            if allowed_weekdays and event_day.isoweekday() not in allowed_weekdays:
                continue

            status = str(row[6] or "failed")
            normalized_status = status.strip().lower()
            if normalized_status in {"sent", "already_sent"}:
                messages_sent += 1
            elif normalized_status == "failed":
                messages_failed += 1

            events.append(
                {
                    "id": int(row[0]),
                    "dayKey": day_key,
                    "timestamp": row[2] or "",
                    "accountId": str(row[3] or ""),
                    "accountUsername": row[4] or "",
                    "leadUsername": row[5] or "",
                    "status": status,
                    "failureDetail": row[7] or "",
                    "clientUserId": row[8] or "",
                }
            )

        return {
            "from": start_date.isoformat(),
            "to": end_date.isoformat(),
            "weekdays": normalized_weekdays,
            "messagesSent": messages_sent,
            "messagesFailed": messages_failed,
            "events": events,
        }

    def export_dm_events_csv(
        self,
        from_date: str,
        to_date: str,
        weekdays: Optional[Any] = None,
    ) -> str:
        snapshot = self.get_dm_events_range(from_date, to_date, weekdays)
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(["username", "fecha", "cuenta_origen"])

        for event in snapshot["events"]:
            if str(event.get("status") or "").strip().lower() != "sent":
                continue
            writer.writerow(
                [
                    str(event.get("leadUsername") or "").strip(),
                    _format_argentina_date_label(str(event.get("timestamp") or "")),
                    str(event.get("accountUsername") or "").strip(),
                ]
            )

        return buffer.getvalue()

    def cleanup_old_dm_events(self, retention_days: int = 30) -> Dict[str, Any]:
        try:
            normalized_retention_days = int(retention_days)
        except (TypeError, ValueError):
            normalized_retention_days = 30
        normalized_retention_days = max(1, normalized_retention_days)

        cutoff_date = (
            datetime.now(timezone.utc).astimezone(ARGENTINA_TIMEZONE).date()
            - timedelta(days=normalized_retention_days)
        )
        cutoff_day_key = cutoff_date.isoformat()

        with sqlite3.connect(database.DATABASE_FILE) as db:
            device_id = self._current_device_id()
            events_cursor = db.execute(
                """
                DELETE FROM daily_dm_events
                WHERE agent_device_id = ? AND day_key < ?
                """,
                (device_id, cutoff_day_key),
            )
            metrics_cursor = db.execute(
                """
                DELETE FROM daily_metrics
                WHERE agent_device_id = ? AND date < ?
                """,
                (device_id, cutoff_day_key),
            )
            db.commit()

        return {
            "ok": True,
            "retentionDays": normalized_retention_days,
            "cutoffDayKey": cutoff_day_key,
            "deletedDmEvents": int(events_cursor.rowcount or 0),
            "deletedDailyMetrics": int(metrics_cursor.rowcount or 0),
        }

    def _extract_requested_usernames(self, accounts: List[Dict[str, Any]]) -> List[str]:
        usernames: List[str] = []
        seen: set[str] = set()
        for account in accounts:
            username = database.normalize_username(
                account.get("instagram_username")
                or account.get("normalized_username")
                or account.get("username")
                or ""
            )
            if username and username not in seen:
                seen.add(username)
                usernames.append(username)
        return usernames

    def _resolve_workspace_owner_id(self, accounts: List[Dict[str, Any]]) -> str:
        candidate_keys = (
            "owner_id",
            "ownerId",
            "workspace_owner_id",
            "workspaceOwnerId",
        )

        for account in accounts:
            if not isinstance(account, dict):
                continue
            for key in candidate_keys:
                value = str(account.get(key) or "").strip()
                if value:
                    return value

        env_candidates = (
            "WORKSPACE_OWNER_ID",
            "CAMPAIGN_OWNER_ID",
        )
        for env_name in env_candidates:
            value = (os.getenv(env_name) or "").strip()
            if value:
                return value

        return ""

    def _account_handle(self, account: Dict[str, Any]) -> str:
        raw_username = (
            account.get("instagram_username")
            or account.get("username")
            or account.get("normalized_username")
            or "cuenta"
        )
        return f"@{raw_username}"

    def _account_has_proxy(self, account: Dict[str, Any]) -> bool:
        return bool(account.get("assigned_proxy_id") or account.get("proxy"))

    def _format_cooldown_remaining(self, cooldown_remaining_seconds: Any) -> str:
        seconds = max(0, int(cooldown_remaining_seconds or 0))
        if seconds >= 3600:
            return f"{seconds / 3600:.1f}h"
        if seconds >= 60:
            return f"{seconds / 60:.0f}m"
        return f"{seconds}s"

    def _sync_state_health(self, state: WorkerAccountState, account_row: Dict[str, Any]) -> None:
        state.account = {**state.account, **account_row}
        state.health_score = database.clamp_account_health_score(
            account_row.get("health_score", state.health_score)
        )
        state.cooldown_until = account_row.get("cooldown_until")
        state.restriction_count = max(0, int(account_row.get("restriction_count") or 0))
        state.status_detail = str(
            account_row.get("cooldown_reason")
            or state.status_detail
            or account_row.get("status_detail")
            or ""
        ).strip()

    def _build_failure_context(
        self,
        result: Optional[Dict[str, Any]],
        *,
        lead_username: str = "",
        strategy: str = "",
    ) -> Dict[str, str]:
        payload = result or {}
        return {
            "failure_class": str(
                payload.get("failure_class") or payload.get("outcome_type") or ""
            ).strip(),
            "evidence_source": str(payload.get("evidence_source") or "").strip(),
            "current_url": str(payload.get("current_url") or "").strip(),
            "lead_username": str(lead_username or "").strip(),
            "strategy": str(strategy or payload.get("strategy") or "").strip(),
        }

    async def _record_account_success_health(
        self,
        state: WorkerAccountState,
        *,
        status_detail: str,
        strategy: str,
        current_url: str = "",
        lead_username: str = "",
    ) -> None:
        account_id = state.account.get("id")
        if not account_id:
            return
        try:
            updated_account = await metadata.record_account_dm_success(
                account_id,
                status_detail=status_detail,
                strategy=strategy,
                current_url=current_url,
                lead_username=lead_username,
            )
        except Exception as error:
            await self.log(
                {
                    "type": "error",
                    "account": self._account_handle(state.account),
                    "message": f"no se pudo actualizar health score tras DM exitoso: {error}",
                }
            )
            return
        self._sync_state_health(state, updated_account)

    async def _record_account_failure_health(
        self,
        state: WorkerAccountState,
        *,
        failure_type: str,
        status_detail: str,
        strategy: str,
        failure_class: str = "",
        evidence_source: str = "",
        current_url: str = "",
        lead_username: str = "",
    ) -> None:
        account_id = state.account.get("id")
        if not account_id:
            return
        try:
            updated_account = await metadata.record_account_dm_failure(
                account_id,
                failure_type=failure_type,
                status_detail=status_detail,
                strategy=strategy,
                failure_class=failure_class,
                evidence_source=evidence_source,
                current_url=current_url,
                lead_username=lead_username,
            )
        except Exception as error:
            await self.log(
                {
                    "type": "error",
                    "account": self._account_handle(state.account),
                    "message": f"no se pudo actualizar health score tras fallo de DM: {error}",
                }
            )
            return
        self._sync_state_health(state, updated_account)

    async def _record_ambiguous_dm_strike(
        self,
        state: WorkerAccountState,
        *,
        strike_type: str,
        status_detail: str,
        strategy: str,
        failure_class: str = "",
        evidence_source: str = "",
        current_url: str = "",
        lead_username: str = "",
    ) -> Dict[str, Any]:
        account_id = state.account.get("id")
        if not account_id:
            return {
                "ambiguous_strike_count": 0,
                "ambiguous_strike_threshold": database.ACCOUNT_AMBIGUOUS_DM_STRIKE_THRESHOLD,
                "ambiguous_strike_window_minutes": database.ACCOUNT_AMBIGUOUS_DM_STRIKE_WINDOW_MINUTES,
                "ambiguous_strike_threshold_reached": False,
            }

        updated_account = await metadata.record_account_dm_ambiguous_strike(
            account_id,
            strike_type=strike_type,
            status_detail=status_detail,
            strategy=strategy,
            failure_class=failure_class,
            evidence_source=evidence_source,
            current_url=current_url,
            lead_username=lead_username,
        )
        self._sync_state_health(state, updated_account)
        return updated_account

    async def _apply_account_cooldown(
        self,
        state: WorkerAccountState,
        *,
        kind: str,
        status_detail: str,
        strategy: str,
        worker_id: int,
        slot_number: int,
        failure_class: str = "",
        evidence_source: str = "",
        current_url: str = "",
        lead_username: str = "",
    ) -> None:
        account_id = state.account.get("id")
        if not account_id:
            state.status = "cooldown"
            state.status_detail = status_detail
            return

        try:
            if kind == "soft_restriction":
                updated_account = await metadata.mark_account_restricted(
                    account_id,
                    restriction_type="dm_thread_softban",
                    status_detail=status_detail,
                    strategy=strategy,
                    failure_class=failure_class or "soft_restriction",
                    evidence_source=evidence_source,
                    current_url=current_url,
                    lead_username=lead_username,
                )
                cooldown_hours = int(updated_account.get("applied_cooldown_hours") or 0)
                cooldown_label = f"{cooldown_hours}h" if cooldown_hours else "cooldown largo"
                log_message = (
                    f"worker {worker_id} slot {slot_number} detecto restriccion silenciosa; "
                    f"cooldown {cooldown_label}"
                )
            else:
                challenge_type = str(kind or "challenge").strip() or "challenge"
                updated_account = await metadata.mark_account_challenged(
                    account_id,
                    challenge_type=challenge_type,
                    status_detail=status_detail,
                    strategy=strategy,
                    failure_class=failure_class or challenge_type,
                    evidence_source=evidence_source,
                    current_url=current_url,
                    lead_username=lead_username,
                )
                cooldown_label = self._format_cooldown_remaining(
                    updated_account.get("cooldown_remaining_seconds")
                )
                log_message = (
                    f"worker {worker_id} slot {slot_number} detecto {challenge_type}; "
                    f"cooldown {cooldown_label}"
                )
        except Exception as error:
            await self.log(
                {
                    "type": "error",
                    "account": self._account_handle(state.account),
                    "message": f"no se pudo aplicar cooldown a la cuenta: {error}",
                }
            )
            state.status = "failed"
            state.status_detail = status_detail
            return

        try:
            execution_state = await metadata.set_local_account_execution_state(
                account_id,
                login_status=None if kind == "soft_restriction" else "challenge",
                status_detail=status_detail,
                touch_login_result=kind != "soft_restriction",
                event_type="dm_cooldown_applied"
                if kind == "soft_restriction"
                else "dm_challenge_detected",
            )
            self._sync_state_health(state, execution_state)
        except Exception as error:
            await self.log(
                {
                    "type": "error",
                    "account": self._account_handle(state.account),
                    "message": f"no se pudo sincronizar el estado operativo de la cuenta: {error}",
                }
            )

        self._sync_state_health(state, updated_account)
        state.consecutive_failures = 0
        state.current_lead = ""
        state.status = "cooldown"
        state.status_detail = status_detail
        await self.log(
            {
                "type": "info",
                "account": self._account_handle(state.account),
                "message": (
                    f"{log_message}; healthScore={state.health_score}, "
                    f"restrictionCount={state.restriction_count}"
                ),
            }
        )

    async def _resolve_runtime_accounts(
        self, requested_accounts: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        requested_usernames = self._extract_requested_usernames(requested_accounts)
        local_accounts = await metadata.list_local_accounts()

        selected_public_rows: List[Dict[str, Any]] = []
        if requested_usernames:
            accounts_by_username = {
                database.normalize_username(account.get("instagram_username") or ""): account
                for account in local_accounts
            }
            for username in requested_usernames:
                account = accounts_by_username.get(username)
                if account is not None:
                    selected_public_rows.append(account)
                else:
                    await self.log(
                        {
                            "type": "error",
                            "account": f"@{username}",
                            "message": (
                                "la cuenta solicitada no aparece en el inventario local "
                                "guardado en SQLite"
                            ),
                        }
                    )
        else:
            selected_public_rows = local_accounts

        if not local_accounts:
            await self.log(
                {
                    "type": "error",
                    "account": "Sistema",
                    "message": (
                        "metadata.list_local_accounts() no devolvio cuentas con perfiles locales; "
                        "la campana no puede iniciarse"
                    ),
                }
            )
        elif not selected_public_rows:
            await self.log(
                {
                    "type": "error",
                    "account": "Sistema",
                    "message": (
                        "ninguna cuenta coincide con la seleccion solicitada para la campana"
                    ),
                }
            )

        runtime_accounts: List[Dict[str, Any]] = []
        for account in selected_public_rows:
            if not database.coerce_is_active(account.get("is_active"), default=True):
                await self.log(
                    {
                        "type": "info",
                        "account": self._account_handle(account),
                        "message": "la cuenta esta desactivada y no participara en la campana",
                    }
                )
                continue
            if account.get("profile_status") == "missing" or account.get("profile_exists") is False:
                await self.log(
                    {
                        "type": "error",
                        "account": self._account_handle(account),
                        "message": "el perfil Chrome local no existe; la cuenta no participara en la campana",
                    }
                )
                continue

            try:
                runtime_account = await metadata.get_local_account_runtime(account["id"])
            except Exception as error:
                await self.log(
                    {
                        "type": "error",
                        "account": self._account_handle(account),
                        "message": f"no se pudo resolver el runtime local: {error}",
                    }
                )
                continue

            if runtime_account.get("login_status") != "connected":
                await self.log(
                    {
                        "type": "info",
                        "account": self._account_handle(runtime_account),
                        "message": (
                            "el estado guardado figura como no conectado; "
                            "la sesion real se validara al abrir Chrome"
                        ),
                    }
                )
            if runtime_account.get("in_cooldown"):
                await self.log(
                    {
                        "type": "info",
                        "account": self._account_handle(runtime_account),
                        "message": (
                            "la cuenta esta en cooldown y no participara en esta corrida "
                            f"({runtime_account.get('cooldown_reason') or 'sin motivo'}; "
                            f"restan {self._format_cooldown_remaining(runtime_account.get('cooldown_remaining_seconds'))})"
                        ),
                    }
                )
                continue
            runtime_accounts.append(runtime_account)

        runtime_accounts.sort(
            key=lambda account: (
                -database.clamp_account_health_score(account.get("health_score")),
                int(account.get("restriction_count") or 0),
                self._account_handle(account),
            )
        )
        return runtime_accounts

    async def _load_workspace_settings(self, owner_id: str) -> bool:
        void_owner_id = owner_id
        del void_owner_id
        settings = await database.get_local_workspace_settings()
        self.messages_per_account = max(1, int(settings.get("messages_per_account") or 25))
        self.max_failures = max(0, int(settings.get("max_failures") or 3))
        self.delay_min, self.delay_max = self._normalize_delay_bounds(
            settings.get("min_delay_seconds"),
            settings.get("max_delay_seconds"),
        )
        self.simultaneous_workers = self._normalize_simultaneous_workers(
            settings.get("simultaneous_workers")
        )
        self.accounts_per_worker = self._normalize_accounts_per_worker(
            settings.get("accounts_per_worker")
        )
        return bool(settings.get("exists"))

    async def _load_templates(self, owner_id: str) -> None:
        void_owner_id = owner_id
        del void_owner_id
        variants = await database.list_local_message_variants()
        self.templates = [
            str(variant.get("body") or "").strip()
            for variant in variants
            if str(variant.get("body") or "").strip()
        ]

    async def _load_pending_leads(self, owner_id: str) -> None:
        void_owner_id = owner_id
        del void_owner_id
        leads = await database.list_free_local_leads()
        self._pending_leads = deque(leads)
        self._set_pending_leads_total()

    async def _pop_next_lead(self) -> Optional[Dict[str, Any]]:
        async with self._lead_lock:
            if not self._pending_leads:
                self._set_pending_leads_total()
                return None
            next_lead = self._pending_leads.popleft()
            self._set_pending_leads_total()
            return next_lead

    async def _mark_lead_rejected(
        self,
        lead: Dict[str, Any],
        *,
        reason: str = "",
    ) -> bool:
        lead_id = str(lead.get("id") or "").strip()
        lead_username = str(lead.get("username") or lead.get("normalized_username") or "").strip()
        if not lead_id:
            await self.log(
                {
                    "type": "error",
                    "account": "Sistema",
                    "message": (
                        f'no se pudo marcar "{lead_username or "lead"}" como rechazado: falta lead.id'
                    ),
                }
            )
            return False

        try:
            await database.mark_local_lead_rejected(lead_id)
        except Exception as error:
            await self.log(
                {
                    "type": "error",
                    "account": "Sistema",
                    "message": (
                        f'no se pudo marcar "{lead_username or lead_id}" como rechazado: {error}'
                    ),
                }
            )
            return False

        await self.log(
            {
                "type": "info",
                "account": "Sistema",
                "message": (
                    f'lead "{lead_username or lead_id}" marcado como rechazado'
                    + (f": {reason}" if reason else "")
                ),
            }
        )
        return True

    def _compute_slot_failure_backoff_seconds(self, failure_count: int) -> float:
        if failure_count <= 0:
            return 0.0
        return float(min(300, 15 * (2 ** max(0, failure_count - 1))))

    async def _consume_inter_message_delay(
        self,
        state: WorkerAccountState,
        *,
        account_handle: str,
        delay_seconds: float,
    ) -> None:
        if delay_seconds <= 0:
            return

        browser_handle = state.browser_handle
        page = getattr(browser_handle, "page", None)
        if page is None:
            await asyncio.sleep(delay_seconds)
            return

        try:
            browse_result = await instagram_idle.browse_during_delay(
                page,
                delay_seconds,
                dismiss_prompts=session_manager._dismiss_instagram_prompts,
            )
        except Exception as error:
            await self.log(
                {
                    "type": "error",
                    "account": account_handle,
                    "message": f"no se pudo consumir el delay navegando Instagram: {error}",
                }
            )
            await asyncio.sleep(delay_seconds)
            return

        if not browse_result.get("ok"):
            await self.log(
                {
                    "type": "info",
                    "account": account_handle,
                    "message": str(
                        browse_result.get("status_detail")
                        or "el delay se consumio sin navegacion activa"
                    ),
                }
            )

    async def _apply_post_dm_delay(
        self,
        worker_slot: WorkerSlot,
        slot_number: int,
        account: Dict[str, Any],
        state: WorkerAccountState,
        *,
        account_handle: str,
        failure_backoff_seconds: float = 0.0,
    ) -> None:
        if not self.is_running:
            return

        delay = random.uniform(self.delay_min, self.delay_max)
        if failure_backoff_seconds > 0:
            delay = max(delay, failure_backoff_seconds)

        state.status = "waiting"
        self._update_worker_account_state(
            worker_slot.worker_id,
            slot_number,
            account,
            status=state.status,
            messages_sent=state.messages_sent,
            current_lead=state.current_lead,
            consecutive_failures=state.consecutive_failures,
            health_score=state.health_score,
            cooldown_until=state.cooldown_until,
            status_detail=state.status_detail,
            restriction_count=state.restriction_count,
        )
        await self.log(
            {
                "type": "waiting",
                "account": account_handle,
                "message": f"esperando {delay:.1f}s antes del proximo envio",
            }
        )
        await self._consume_inter_message_delay(
            state,
            account_handle=account_handle,
            delay_seconds=delay,
        )

    async def _next_message_for_lead(self, lead_username: str) -> str:
        async with self._message_lock:
            template = self.templates[self.message_idx % len(self.templates)]
            self.message_idx += 1
        return template.replace("{{username}}", lead_username).replace("{username}", lead_username)

    def _build_log_entry(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "timestamp": entry.get("timestamp") or self._now_timestamp(),
            "type": entry.get("type") or "info",
            "account": entry.get("account") or "Sistema",
            "message": entry.get("message") or "",
        }

    async def log(self, message: str | Dict[str, Any]) -> None:
        if isinstance(message, dict):
            await self.log_queue.put(self._build_log_entry(message))
            return

        await self.log_queue.put(message)

    async def drain_logs(self) -> List[Any]:
        logs: List[Any] = []
        while not self.log_queue.empty():
            try:
                logs.append(self.log_queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        return logs

    def _reset_campaign_state(
        self,
        status: str = "idle",
        worker_slots: Optional[List[WorkerSlot]] = None,
        totals: Optional[Dict[str, int]] = None,
    ) -> None:
        workers = []
        for worker_slot in worker_slots or []:
            workers.append(
                {
                    "worker_id": worker_slot.worker_id,
                    "accounts": [],
                }
            )

        CAMPAIGN_STATE.clear()
        CAMPAIGN_STATE.update(
            _build_campaign_state(
                status=status,
                workers=workers,
                totals=totals
                or {
                    "leads_contacted": 0,
                    "leads_pending": len(self._pending_leads),
                    "leads_failed": 0,
                    "messages_sent": 0,
                },
            )
        )

    def _set_campaign_status(self, status: str) -> None:
        CAMPAIGN_STATE["status"] = status

    def _get_worker_state(self, worker_id: int) -> Dict[str, Any]:
        workers = CAMPAIGN_STATE.setdefault("workers", [])
        for worker in workers:
            if int(worker.get("worker_id") or 0) == worker_id:
                return worker

        worker = {"worker_id": worker_id, "accounts": []}
        workers.append(worker)
        workers.sort(key=lambda item: int(item.get("worker_id") or 0))
        return worker

    def _get_worker_account_entry(
        self,
        worker_id: int,
        slot_number: int,
        account: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        worker_state = self._get_worker_state(worker_id)
        for item in worker_state["accounts"]:
            if int(item.get("slot") or 0) == slot_number:
                return item

        username = ""
        if account is not None:
            username = str(
                account.get("instagram_username")
                or account.get("username")
                or account.get("normalized_username")
                or ""
            ).strip()

        entry = {
            "username": username,
            "slot": slot_number,
            "status": "waiting",
            "messages_sent": 0,
            "messages_total": self.messages_per_account,
            "current_lead": "",
            "consecutive_failures": 0,
            "health_score": database.DEFAULT_ACCOUNT_HEALTH_SCORE,
            "cooldown_until": None,
            "status_detail": "",
            "restriction_count": 0,
        }
        worker_state["accounts"].append(entry)
        worker_state["accounts"].sort(key=lambda item: int(item.get("slot") or 0))
        return entry

    def _update_worker_account_state(
        self,
        worker_id: int,
        slot_number: int,
        account: Dict[str, Any],
        *,
        status: Optional[str] = None,
        messages_sent: Optional[int] = None,
        current_lead: Optional[str] = None,
        consecutive_failures: Optional[int] = None,
        health_score: Optional[int] = None,
        cooldown_until: Any = _STATE_FIELD_UNSET,
        status_detail: Optional[str] = None,
        restriction_count: Optional[int] = None,
    ) -> None:
        entry = self._get_worker_account_entry(worker_id, slot_number, account)
        username = str(
            account.get("instagram_username")
            or account.get("username")
            or account.get("normalized_username")
            or entry.get("username")
            or ""
        ).strip()
        entry["username"] = username
        entry["messages_total"] = self.messages_per_account

        if status is not None:
            entry["status"] = status
        if messages_sent is not None:
            entry["messages_sent"] = max(0, int(messages_sent))
        if current_lead is not None:
            entry["current_lead"] = str(current_lead or "").strip()
        if consecutive_failures is not None:
            entry["consecutive_failures"] = max(0, int(consecutive_failures))
        if health_score is not None:
            entry["health_score"] = database.clamp_account_health_score(health_score)
        if cooldown_until is not _STATE_FIELD_UNSET:
            entry["cooldown_until"] = cooldown_until
        if status_detail is not None:
            entry["status_detail"] = str(status_detail or "").strip()
        if restriction_count is not None:
            entry["restriction_count"] = max(0, int(restriction_count))

    def _set_pending_leads_total(self) -> None:
        CAMPAIGN_STATE.setdefault("totals", _empty_campaign_totals())["leads_pending"] = len(
            self._pending_leads
        )

    def _increment_campaign_total(self, key: str, amount: int = 1) -> None:
        totals = CAMPAIGN_STATE.setdefault("totals", _empty_campaign_totals())
        totals[key] = max(0, int(totals.get(key) or 0) + amount)

    def assign_accounts_to_workers(self, accounts: List[Dict[str, Any]]) -> List[WorkerSlot]:
        workers = [
            WorkerSlot(worker_id=index + 1, capacity=self.accounts_per_worker)
            for index in range(self.simultaneous_workers)
        ]

        if not workers:
            return workers

        accounts_with_proxy = [account for account in accounts if self._account_has_proxy(account)]
        accounts_without_proxy = [
            account for account in accounts if not self._account_has_proxy(account)
        ]
        ordered_accounts: Deque[Dict[str, Any]] = deque(
            accounts_with_proxy + accounts_without_proxy
        )

        while ordered_accounts:
            for worker in workers:
                assigned_in_this_pass = 0
                while ordered_accounts and assigned_in_this_pass < worker.capacity:
                    worker.assigned_accounts.append(ordered_accounts.popleft())
                    assigned_in_this_pass += 1
                if not ordered_accounts:
                    break

        return workers

    async def _open_browser_for_account(
        self, worker_slot: WorkerSlot, slot_number: int, account: Dict[str, Any]
    ) -> Dict[str, Any]:
        account_handle = self._account_handle(account)

        async def report_open_progress(detail: str) -> None:
            await self.log(
                {
                    "type": "info",
                    "account": account_handle,
                    "message": (
                        f"worker {worker_slot.worker_id} slot {slot_number} "
                        f"abrir browser: {detail}"
                    ),
                }
            )

        launch_result: Dict[str, Any]
        async with self._browser_open_lock:
            if self._browser_open_started:
                open_delay = random.uniform(0.4, 1.5)
                await self.log(
                    {
                        "type": "waiting",
                        "account": account_handle,
                        "message": (
                            f"worker {worker_slot.worker_id} slot {slot_number} "
                            f"esperando {open_delay:.1f}s antes de abrir browser"
                        ),
                    }
                )
                await asyncio.sleep(open_delay)

            self._browser_open_started = True

            await self.log(
                {
                    "type": "info",
                    "account": account_handle,
                    "message": f"worker {worker_slot.worker_id} slot {slot_number} abriendo browser",
                }
            )

            try:
                launch_result = await session_manager.launch_local_account_browser(
                    account,
                    progress=report_open_progress,
                )
            except asyncio.CancelledError:
                raise
            except Exception as error:
                return {
                    "ok": False,
                    "status": "disconnected",
                    "error_code": "local_browser_error",
                    "preserve_login_status": True,
                    "status_detail": f"local browser error: {error}",
                }

        if not launch_result.get("ok"):
            return launch_result

        try:
            return await session_manager.validate_open_account_session(
                account,
                launch_result["handle"],
                progress=report_open_progress,
                close_on_failure=bool(launch_result.get("created_handle")),
                profile_path=str(launch_result.get("profile_path") or ""),
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            handle = launch_result.get("handle")
            if launch_result.get("created_handle") and handle is not None:
                try:
                    await session_manager.close_open_browser(handle)
                except Exception:
                    pass
            return {
                "ok": False,
                "status": "disconnected",
                "error_code": "local_browser_error",
                "preserve_login_status": True,
                "status_detail": f"local browser error: {error}",
            }

    async def _close_browser_for_state(self, state: WorkerAccountState) -> None:
        if state.browser_handle is None:
            return

        try:
            await session_manager.close_open_browser(state.browser_handle)
        finally:
            state.browser_handle = None

    async def _sync_campaign_open_result(
        self,
        account: Dict[str, Any],
        open_result: Dict[str, Any],
    ) -> None:
        account_id = account.get("id")
        if not account_id:
            return

        login_status = None
        if not session_manager.should_preserve_login_status(open_result):
            login_status = str(open_result.get("status") or "disconnected").strip() or "disconnected"
        status_detail = str(open_result.get("status_detail") or "").strip()
        event_type = (
            "campaign_browser_open_verified"
            if open_result.get("ok")
            else "campaign_browser_open_failed"
        )
        try:
            await metadata.set_local_account_execution_state(
                account_id,
                login_status=login_status,
                status_detail=status_detail,
                login_job_state="idle",
                touch_login_result=not session_manager.should_preserve_login_status(open_result),
                event_type=event_type,
            )
        except Exception as error:
            await self.log(
                {
                    "type": "error",
                    "account": self._account_handle(account),
                    "message": f"no se pudo sincronizar el estado de sesion tras abrir Chrome: {error}",
                }
            )

    async def _run_account_in_slot(
        self, worker_slot: WorkerSlot, slot_number: int, account: Dict[str, Any]
    ) -> None:
        account_handle = self._account_handle(account)
        state = WorkerAccountState(
            account=account,
            slot_number=slot_number,
            health_score=database.clamp_account_health_score(account.get("health_score")),
            cooldown_until=account.get("cooldown_until"),
            status_detail=str(account.get("cooldown_reason") or account.get("status_detail") or "").strip(),
            restriction_count=max(0, int(account.get("restriction_count") or 0)),
        )
        worker_slot.active_accounts[slot_number] = state
        self._update_worker_account_state(
            worker_slot.worker_id,
            slot_number,
            account,
            status=state.status,
            messages_sent=state.messages_sent,
            current_lead=state.current_lead,
            consecutive_failures=state.consecutive_failures,
            health_score=state.health_score,
            cooldown_until=state.cooldown_until,
            status_detail=state.status_detail,
            restriction_count=state.restriction_count,
        )

        await self.log(
            {
                "type": "info",
                "account": account_handle,
                "message": f"worker {worker_slot.worker_id} slot {slot_number} asignado",
            }
        )

        try:
            open_result = await self._open_browser_for_account(worker_slot, slot_number, account)
            await self._sync_campaign_open_result(account, open_result)
            if not open_result.get("ok"):
                open_detail = str(open_result.get("status_detail") or "").strip()
                if open_result.get("status") in {"challenge", "blocked"}:
                    challenge_type = str(open_result.get("error_code") or "challenge").strip() or "challenge"
                    await self._apply_account_cooldown(
                        state,
                        kind=challenge_type,
                        status_detail=open_detail or "challenge detected while opening the browser",
                        strategy="",
                        worker_id=worker_slot.worker_id,
                        slot_number=slot_number,
                        failure_class="session_challenge",
                        evidence_source="open_account_result",
                        current_url=str(open_result.get("current_url") or "").strip(),
                    )
                else:
                    state.status = "failed"
                    state.status_detail = open_detail
                self._update_worker_account_state(
                    worker_slot.worker_id,
                    slot_number,
                    account,
                    status=state.status,
                    current_lead="",
                    health_score=state.health_score,
                    cooldown_until=state.cooldown_until,
                    status_detail=state.status_detail,
                    restriction_count=state.restriction_count,
                )
                await self.log(
                    {
                        "type": "error",
                        "account": account_handle,
                        "message": (
                            f"worker {worker_slot.worker_id} slot {slot_number} "
                            f"no pudo abrir browser: {open_detail or 'error desconocido'}"
                        ),
                    }
                )
                return

            state.browser_handle = open_result.get("handle")
            state.status = "waiting"
            self._update_worker_account_state(
                worker_slot.worker_id,
                slot_number,
                account,
                status=state.status,
                current_lead="",
                health_score=state.health_score,
                cooldown_until=state.cooldown_until,
                status_detail=state.status_detail,
                restriction_count=state.restriction_count,
            )

            await self.log(
                {
                    "type": "info",
                    "account": account_handle,
                    "message": f"worker {worker_slot.worker_id} slot {slot_number} browser listo",
                }
            )

            while self.is_running:
                if state.messages_sent >= self.messages_per_account:
                    state.status = "done"
                    self._update_worker_account_state(
                        worker_slot.worker_id,
                        slot_number,
                        account,
                        status=state.status,
                        messages_sent=state.messages_sent,
                        current_lead="",
                        health_score=state.health_score,
                        cooldown_until=state.cooldown_until,
                        status_detail=state.status_detail,
                        restriction_count=state.restriction_count,
                    )
                    await self.log(
                        {
                            "type": "info",
                            "account": account_handle,
                            "message": (
                                f"limite alcanzado: {state.messages_sent}/"
                                f"{self.messages_per_account} mensajes"
                            ),
                        }
                    )
                    break

                lead = await self._pop_next_lead()
                if not lead:
                    state.status = "done"
                    self._update_worker_account_state(
                        worker_slot.worker_id,
                        slot_number,
                        account,
                        status=state.status,
                        messages_sent=state.messages_sent,
                        current_lead="",
                        health_score=state.health_score,
                        cooldown_until=state.cooldown_until,
                        status_detail=state.status_detail,
                        restriction_count=state.restriction_count,
                    )
                    await self.log(
                        {
                            "type": "info",
                            "account": account_handle,
                            "message": "sin leads disponibles para continuar",
                        }
                    )
                    break

                lead_username = str(
                    lead.get("username") or lead.get("normalized_username") or ""
                ).strip()
                if not lead_username:
                    self._increment_campaign_total("leads_failed")
                    self._increment_daily_messages_failed()
                    await self.log(
                        {
                            "type": "error",
                            "account": account_handle,
                            "message": "se omitio un lead invalido recibido desde SQLite local",
                        }
                    )
                    continue

                message = await self._next_message_for_lead(lead_username)
                state.status = "sending"
                state.current_lead = lead_username
                self._update_worker_account_state(
                    worker_slot.worker_id,
                    slot_number,
                    account,
                    status=state.status,
                    messages_sent=state.messages_sent,
                    current_lead=state.current_lead,
                    consecutive_failures=state.consecutive_failures,
                    health_score=state.health_score,
                    cooldown_until=state.cooldown_until,
                    status_detail=state.status_detail,
                    restriction_count=state.restriction_count,
                )

                await self.log(
                    {
                        "type": "pending",
                        "account": account_handle,
                        "message": (
                            f'worker {worker_slot.worker_id} slot {slot_number} '
                            f'preparando DM para "{lead_username}"'
                        ),
                    }
                )

                failure_backoff_seconds = 0.0
                dm_result = await session_manager.send_dm(
                    account,
                    lead,
                    message,
                    existing_handle=state.browser_handle,
                    campaign_id=self.workspace_owner_id,
                )
                dm_ok = bool(dm_result.get("ok"))
                dm_outcome_type = str(dm_result.get("outcome_type") or "delivery_failure").strip()
                dm_strategy = str(dm_result.get("strategy") or "").strip()
                dm_consume_quota = bool(dm_result.get("consume_quota"))
                dm_status_detail = str(
                    dm_result.get("status_detail")
                    or dm_result.get("error_code")
                    or "error desconocido"
                ).strip()
                failure_context = self._build_failure_context(
                    dm_result,
                    lead_username=lead_username,
                    strategy=dm_strategy,
                )

                if dm_ok:
                    state.messages_sent += 1
                    state.consecutive_failures = 0
                    state.current_lead = ""
                    state.status_detail = str(dm_result.get("status_detail") or "").strip()
                    await self._record_account_success_health(
                        state,
                        status_detail=state.status_detail or "dm delivered",
                        strategy=dm_strategy,
                        current_url=failure_context["current_url"],
                        lead_username=lead_username,
                    )
                    self._increment_campaign_total("leads_contacted")
                    self._increment_campaign_total("messages_sent")
                    self._increment_daily_messages_sent()
                    self._record_daily_dm_event(
                        account,
                        lead_username,
                        status="sent",
                        current_url=failure_context["current_url"],
                        strategy=dm_strategy,
                    )
                    await self.log(
                        {
                            "type": "sent",
                            "account": account_handle,
                            "message": (
                                f'DM enviado a "{lead_username}" '
                                f"({state.messages_sent}/{self.messages_per_account}) "
                                f"via={dm_strategy or 'unknown'} "
                                f"healthScore={state.health_score}"
                            ),
                        }
                    )

                    if state.messages_sent >= self.messages_per_account:
                        await self._apply_post_dm_delay(
                            worker_slot,
                            slot_number,
                            account,
                            state,
                            account_handle=account_handle,
                            failure_backoff_seconds=failure_backoff_seconds,
                        )
                        state.status = "done"
                        self._update_worker_account_state(
                            worker_slot.worker_id,
                            slot_number,
                            account,
                            status=state.status,
                            messages_sent=state.messages_sent,
                            current_lead=state.current_lead,
                            consecutive_failures=state.consecutive_failures,
                            health_score=state.health_score,
                            cooldown_until=state.cooldown_until,
                            status_detail=state.status_detail,
                            restriction_count=state.restriction_count,
                        )
                        await self.log(
                            {
                                "type": "info",
                                "account": account_handle,
                                "message": "cuenta finalizada por limite de mensajes",
                            }
                        )
                        break
                    state.status = "waiting"
                    self._update_worker_account_state(
                        worker_slot.worker_id,
                        slot_number,
                        account,
                        status=state.status,
                        messages_sent=state.messages_sent,
                        current_lead=state.current_lead,
                        consecutive_failures=state.consecutive_failures,
                        health_score=state.health_score,
                        cooldown_until=state.cooldown_until,
                        status_detail=state.status_detail,
                        restriction_count=state.restriction_count,
                    )
                else:
                    state.current_lead = ""
                    state.status_detail = dm_status_detail

                    if dm_outcome_type == "pending_confirmation":
                        state.consecutive_failures = 0
                        if dm_consume_quota:
                            state.messages_sent += 1
                            self._increment_campaign_total("messages_sent")
                        state.status = "pending_confirmation"
                        self._update_worker_account_state(
                            worker_slot.worker_id,
                            slot_number,
                            account,
                            status=state.status,
                            messages_sent=state.messages_sent,
                            current_lead=state.current_lead,
                            consecutive_failures=state.consecutive_failures,
                            health_score=state.health_score,
                            cooldown_until=state.cooldown_until,
                            status_detail=state.status_detail,
                            restriction_count=state.restriction_count,
                        )
                        self._record_daily_dm_event(
                            account,
                            lead_username,
                            status="pending_confirmation",
                            failure_detail=dm_status_detail,
                            failure_class=failure_context["failure_class"] or "pending_confirmation",
                            evidence_source=failure_context["evidence_source"] or "post_send_verification",
                            current_url=failure_context["current_url"],
                            strategy=dm_strategy,
                        )
                        await self.log(
                            {
                                "type": "pending",
                                "account": account_handle,
                                "message": (
                                    f'DM disparado para "{lead_username}" sin confirmacion fuerte '
                                    f"via={dm_strategy or 'unknown'}: {dm_status_detail}"
                                ),
                            }
                        )
                        if state.messages_sent >= self.messages_per_account:
                            await self._apply_post_dm_delay(
                                worker_slot,
                                slot_number,
                                account,
                                state,
                                account_handle=account_handle,
                                failure_backoff_seconds=failure_backoff_seconds,
                            )
                            state.status = "done"
                            self._update_worker_account_state(
                                worker_slot.worker_id,
                                slot_number,
                                account,
                                status=state.status,
                                messages_sent=state.messages_sent,
                                current_lead=state.current_lead,
                                consecutive_failures=state.consecutive_failures,
                                health_score=state.health_score,
                                cooldown_until=state.cooldown_until,
                                status_detail=state.status_detail,
                                restriction_count=state.restriction_count,
                            )
                            await self.log(
                                {
                                    "type": "info",
                                    "account": account_handle,
                                    "message": "cuenta finalizada por limite de mensajes",
                                }
                            )
                            break
                        state.status = "waiting"
                        self._update_worker_account_state(
                            worker_slot.worker_id,
                            slot_number,
                            account,
                            status=state.status,
                            messages_sent=state.messages_sent,
                            current_lead=state.current_lead,
                            consecutive_failures=state.consecutive_failures,
                            health_score=state.health_score,
                            cooldown_until=state.cooldown_until,
                            status_detail=state.status_detail,
                            restriction_count=state.restriction_count,
                        )
                        await self._apply_post_dm_delay(
                            worker_slot,
                            slot_number,
                            account,
                            state,
                            account_handle=account_handle,
                            failure_backoff_seconds=failure_backoff_seconds,
                        )
                        continue

                    if dm_outcome_type in {"already_pending_confirmation", "already_sent"}:
                        state.consecutive_failures = 0
                        state.status = "pending_confirmation" if dm_outcome_type == "already_pending_confirmation" else "waiting"
                        self._update_worker_account_state(
                            worker_slot.worker_id,
                            slot_number,
                            account,
                            status=state.status,
                            messages_sent=state.messages_sent,
                            current_lead=state.current_lead,
                            consecutive_failures=state.consecutive_failures,
                            health_score=state.health_score,
                            cooldown_until=state.cooldown_until,
                            status_detail=state.status_detail,
                            restriction_count=state.restriction_count,
                        )
                        self._record_daily_dm_event(
                            account,
                            lead_username,
                            status=dm_outcome_type,
                            failure_detail=dm_status_detail,
                            failure_class=failure_context["failure_class"] or "delivery_guard",
                            evidence_source=failure_context["evidence_source"] or "local_attempt_guard",
                            current_url=failure_context["current_url"],
                            strategy=dm_strategy,
                        )
                        await self.log(
                            {
                                "type": "info",
                                "account": account_handle,
                                "message": (
                                    f'se omitio el reenvio a "{lead_username}" '
                                    f"porque ya existe un intento local en estado {dm_outcome_type}: {dm_status_detail}"
                                ),
                            }
                        )
                        state.status = "waiting"
                        self._update_worker_account_state(
                            worker_slot.worker_id,
                            slot_number,
                            account,
                            status=state.status,
                            messages_sent=state.messages_sent,
                            current_lead=state.current_lead,
                            consecutive_failures=state.consecutive_failures,
                            health_score=state.health_score,
                            cooldown_until=state.cooldown_until,
                            status_detail=state.status_detail,
                            restriction_count=state.restriction_count,
                        )
                        continue

                    self._increment_campaign_total("leads_failed")
                    self._increment_daily_messages_failed()
                    await self._mark_lead_rejected(lead, reason=dm_status_detail)

                    if dm_outcome_type == "ambiguous_failure" and state.browser_handle is not None:
                        try:
                            probe_result = await session_manager.probe_open_session_health(
                                account,
                                state.browser_handle,
                            )
                        except Exception as error:
                            await self.log(
                                {
                                    "type": "error",
                                    "account": account_handle,
                                    "message": f"no se pudo ejecutar la mini prueba de salud: {error}",
                                }
                            )
                        else:
                            probe_detail = str(probe_result.get("status_detail") or "").strip()
                            probe_context = self._build_failure_context(
                                probe_result,
                                lead_username=lead_username,
                                strategy=dm_strategy,
                            )
                            if probe_result.get("session_status") == "challenge":
                                dm_outcome_type = "challenge"
                                dm_status_detail = (
                                    f"{dm_status_detail}; {probe_detail}" if probe_detail else dm_status_detail
                                )
                                dm_result = {**dm_result, "error_code": "challenge"}
                                failure_context = probe_context
                            elif probe_result.get("session_status") == "disconnected":
                                dm_outcome_type = "disconnected"
                                dm_status_detail = (
                                    f"{dm_status_detail}; {probe_detail}" if probe_detail else dm_status_detail
                                )
                                dm_result = {**dm_result, "error_code": "account_disconnected"}
                                failure_context = probe_context
                            elif probe_result.get("ok"):
                                await self.log(
                                    {
                                        "type": "info",
                                        "account": account_handle,
                                        "message": (
                                            "mini prueba de salud ok tras fallo ambiguo: "
                                            "feed/perfil/inbox siguen navegables"
                                        ),
                                    }
                                )

                    if dm_outcome_type == "challenge":
                        self._record_daily_dm_event(
                            account,
                            lead_username,
                            status="failed",
                            failure_detail=dm_status_detail,
                            failure_class=failure_context["failure_class"],
                            evidence_source=failure_context["evidence_source"],
                            current_url=failure_context["current_url"],
                            strategy=dm_strategy,
                        )
                        await self._apply_account_cooldown(
                            state,
                            kind=str(dm_result.get("error_code") or "challenge").strip() or "challenge",
                            status_detail=dm_status_detail,
                            strategy=dm_strategy,
                            worker_id=worker_slot.worker_id,
                            slot_number=slot_number,
                            failure_class=failure_context["failure_class"],
                            evidence_source=failure_context["evidence_source"],
                            current_url=failure_context["current_url"],
                            lead_username=lead_username,
                        )
                        self._update_worker_account_state(
                            worker_slot.worker_id,
                            slot_number,
                            account,
                            status=state.status,
                            messages_sent=state.messages_sent,
                            current_lead=state.current_lead,
                            consecutive_failures=state.consecutive_failures,
                            health_score=state.health_score,
                            cooldown_until=state.cooldown_until,
                            status_detail=state.status_detail,
                            restriction_count=state.restriction_count,
                        )
                        break

                    if dm_outcome_type == "disconnected":
                        state.consecutive_failures += 1
                        await self._record_account_failure_health(
                            state,
                            failure_type=dm_result.get("error_code") or "account_disconnected",
                            status_detail=dm_status_detail,
                            strategy=dm_strategy,
                            failure_class=failure_context["failure_class"],
                            evidence_source=failure_context["evidence_source"],
                            current_url=failure_context["current_url"],
                            lead_username=lead_username,
                        )
                        try:
                            await metadata.set_local_account_execution_state(
                                account.get("id"),
                                login_status="disconnected",
                                status_detail=dm_status_detail or "account is not connected",
                                touch_login_result=True,
                                event_type="dm_disconnected",
                            )
                        except Exception as error:
                            await self.log(
                                {
                                    "type": "error",
                                    "account": account_handle,
                                    "message": f"no se pudo sincronizar la cuenta desconectada: {error}",
                                }
                            )
                        self._record_daily_dm_event(
                            account,
                            lead_username,
                            status="failed",
                            failure_detail=dm_status_detail,
                            failure_class=failure_context["failure_class"],
                            evidence_source=failure_context["evidence_source"],
                            current_url=failure_context["current_url"],
                            strategy=dm_strategy,
                        )
                        state.status = "failed"
                        self._update_worker_account_state(
                            worker_slot.worker_id,
                            slot_number,
                            account,
                            status=state.status,
                            messages_sent=state.messages_sent,
                            current_lead=state.current_lead,
                            consecutive_failures=state.consecutive_failures,
                            health_score=state.health_score,
                            cooldown_until=state.cooldown_until,
                            status_detail=state.status_detail,
                            restriction_count=state.restriction_count,
                        )
                        await self.log(
                            {
                                "type": "error",
                                "account": account_handle,
                                "message": (
                                    f'cuenta desconectada mientras enviaba DM a "{lead_username}": '
                                    f"{dm_status_detail}"
                                ),
                            }
                        )
                        break

                    state.consecutive_failures += 1
                    await self._record_account_failure_health(
                        state,
                        failure_type=dm_result.get("error_code") or dm_outcome_type or "delivery_failure",
                        status_detail=dm_status_detail,
                        strategy=dm_strategy,
                        failure_class=failure_context["failure_class"],
                        evidence_source=failure_context["evidence_source"],
                        current_url=failure_context["current_url"],
                        lead_username=lead_username,
                    )
                    self._record_daily_dm_event(
                        account,
                        lead_username,
                        status="failed",
                        failure_detail=dm_status_detail,
                        failure_class=failure_context["failure_class"],
                        evidence_source=failure_context["evidence_source"],
                        current_url=failure_context["current_url"],
                        strategy=dm_strategy,
                    )

                    if dm_outcome_type == "ambiguous_failure":
                        try:
                            strike_snapshot = await self._record_ambiguous_dm_strike(
                                state,
                                strike_type=str(dm_result.get("error_code") or "dm_thread_technical_error").strip()
                                or "dm_thread_technical_error",
                                status_detail=dm_status_detail,
                                strategy=dm_strategy,
                                failure_class=failure_context["failure_class"],
                                evidence_source=failure_context["evidence_source"],
                                current_url=failure_context["current_url"],
                                lead_username=lead_username,
                            )
                        except Exception as error:
                            await self.log(
                                {
                                    "type": "error",
                                    "account": account_handle,
                                    "message": f"no se pudo registrar el strike ambiguo de la cuenta: {error}",
                                }
                            )
                            strike_snapshot = {
                                "ambiguous_strike_count": 0,
                                "ambiguous_strike_threshold": database.ACCOUNT_AMBIGUOUS_DM_STRIKE_THRESHOLD,
                                "ambiguous_strike_window_minutes": database.ACCOUNT_AMBIGUOUS_DM_STRIKE_WINDOW_MINUTES,
                                "ambiguous_strike_threshold_reached": False,
                            }
                        strike_count = max(0, int(strike_snapshot.get("ambiguous_strike_count") or 0))
                        strike_threshold = max(
                            1,
                            int(
                                strike_snapshot.get("ambiguous_strike_threshold")
                                or database.ACCOUNT_AMBIGUOUS_DM_STRIKE_THRESHOLD
                            ),
                        )
                        strike_window_minutes = max(
                            1,
                            int(
                                strike_snapshot.get("ambiguous_strike_window_minutes")
                                or database.ACCOUNT_AMBIGUOUS_DM_STRIKE_WINDOW_MINUTES
                            ),
                        )
                        if strike_snapshot.get("ambiguous_strike_threshold_reached"):
                            cooldown_detail = (
                                f"{dm_status_detail} "
                                f"(strikes ambiguos {strike_count}/{strike_threshold} en {strike_window_minutes}m)"
                            )
                            await self._apply_account_cooldown(
                                state,
                                kind="soft_restriction",
                                status_detail=cooldown_detail,
                                strategy=dm_strategy,
                                worker_id=worker_slot.worker_id,
                                slot_number=slot_number,
                                failure_class=failure_context["failure_class"] or "soft_restriction",
                                evidence_source=failure_context["evidence_source"],
                                current_url=failure_context["current_url"],
                                lead_username=lead_username,
                            )
                            self._update_worker_account_state(
                                worker_slot.worker_id,
                                slot_number,
                                account,
                                status=state.status,
                                messages_sent=state.messages_sent,
                                current_lead=state.current_lead,
                                consecutive_failures=state.consecutive_failures,
                                health_score=state.health_score,
                                cooldown_until=state.cooldown_until,
                                status_detail=state.status_detail,
                                restriction_count=state.restriction_count,
                            )
                            break

                        failure_backoff_seconds = self._compute_slot_failure_backoff_seconds(
                            state.consecutive_failures
                        )
                        state.status = "waiting"
                        state.status_detail = (
                            f"{dm_status_detail} "
                            f"(strike ambiguo {strike_count}/{strike_threshold} en {strike_window_minutes}m)"
                        )
                        self._update_worker_account_state(
                            worker_slot.worker_id,
                            slot_number,
                            account,
                            status=state.status,
                            messages_sent=state.messages_sent,
                            current_lead=state.current_lead,
                            consecutive_failures=state.consecutive_failures,
                            health_score=state.health_score,
                            cooldown_until=state.cooldown_until,
                            status_detail=state.status_detail,
                            restriction_count=state.restriction_count,
                        )
                        await self.log(
                            {
                                "type": "error",
                                "account": account_handle,
                                "message": (
                                    f'error ambiguo al enviar DM a "{lead_username}" '
                                    f"({strike_count}/{strike_threshold} strikes): {dm_status_detail}"
                                ),
                            }
                        )
                    elif dm_outcome_type == "navigation_failure":
                        failure_backoff_seconds = self._compute_slot_failure_backoff_seconds(
                            state.consecutive_failures
                        )
                        await self.log(
                            {
                                "type": "error",
                                "account": account_handle,
                                "message": (
                                    f'fallo transitorio al enviar DM a "{lead_username}" '
                                    f"({state.consecutive_failures} fallos consecutivos): {dm_status_detail}"
                                ),
                            }
                        )
                    else:
                        await self.log(
                            {
                                "type": "error",
                                "account": account_handle,
                                "message": (
                                    f'error al enviar DM a "{lead_username}" '
                                    f"({state.consecutive_failures} fallos consecutivos): {dm_status_detail}"
                                ),
                            }
                        )

                    if state.consecutive_failures >= self.max_failures:
                        state.status = "failed"
                        self._update_worker_account_state(
                            worker_slot.worker_id,
                            slot_number,
                            account,
                            status=state.status,
                            messages_sent=state.messages_sent,
                            current_lead=state.current_lead,
                            consecutive_failures=state.consecutive_failures,
                            health_score=state.health_score,
                            cooldown_until=state.cooldown_until,
                            status_detail=state.status_detail,
                            restriction_count=state.restriction_count,
                        )
                        await self.log(
                            {
                                "type": "error",
                                "account": account_handle,
                                "message": (
                                    f"maxFailures alcanzado ({self.max_failures}); "
                                    "browser cerrado y cuenta marcada como fallida"
                                ),
                            }
                        )
                        break
                    state.status = "waiting"
                    self._update_worker_account_state(
                        worker_slot.worker_id,
                        slot_number,
                        account,
                        status=state.status,
                        messages_sent=state.messages_sent,
                        current_lead=state.current_lead,
                        consecutive_failures=state.consecutive_failures,
                        health_score=state.health_score,
                        cooldown_until=state.cooldown_until,
                        status_detail=state.status_detail,
                        restriction_count=state.restriction_count,
                    )

                if not self.is_running:
                    break

                await self._apply_post_dm_delay(
                    worker_slot,
                    slot_number,
                    account,
                    state,
                    account_handle=account_handle,
                    failure_backoff_seconds=failure_backoff_seconds,
                )
        except asyncio.CancelledError:
            await self.log(
                {
                    "type": "info",
                    "account": account_handle,
                    "message": "worker cancelado por la detencion de la campana",
                }
            )
            raise
        finally:
            if state.status not in {"failed", "done", "cooldown"}:
                state.status = "waiting" if self.is_running else "done"
            state.current_lead = ""
            self._update_worker_account_state(
                worker_slot.worker_id,
                slot_number,
                account,
                status=state.status,
                messages_sent=state.messages_sent,
                current_lead=state.current_lead,
                consecutive_failures=state.consecutive_failures,
                health_score=state.health_score,
                cooldown_until=state.cooldown_until,
                status_detail=state.status_detail,
                restriction_count=state.restriction_count,
            )
            await self._close_browser_for_state(state)
            worker_slot.active_accounts.pop(slot_number, None)

            await self.log(
                {
                    "type": "info",
                    "account": account_handle,
                    "message": (
                        f"worker {worker_slot.worker_id} slot {slot_number} liberado"
                    ),
                }
            )

    async def run_worker(self, worker_slot: WorkerSlot) -> None:
        active_tasks: Dict[asyncio.Task, int] = {}
        available_slots: Deque[int] = deque(range(1, worker_slot.capacity + 1))

        if not worker_slot.assigned_accounts:
            await self.log(
                {
                    "type": "info",
                    "account": "Sistema",
                    "message": f"worker {worker_slot.worker_id} sin cuentas asignadas; queda idle",
                }
            )
            await self._finalize_campaign_if_complete()
            return

        assigned_usernames = ", ".join(
            self._account_handle(account) for account in worker_slot.assigned_accounts
        )
        await self.log(
            {
                "type": "info",
                "account": "Sistema",
                "message": (
                    f"worker {worker_slot.worker_id} inicializado con "
                    f"{len(worker_slot.assigned_accounts)} cuentas: {assigned_usernames}"
                ),
            }
        )

        try:
            while self.is_running:
                while self.is_running and available_slots and worker_slot.assigned_accounts:
                    slot_number = available_slots.popleft()
                    account = worker_slot.assigned_accounts.popleft()
                    task = asyncio.create_task(
                        self._run_account_in_slot(worker_slot, slot_number, account)
                    )
                    active_tasks[task] = slot_number

                if not active_tasks:
                    await self.log(
                        {
                            "type": "info",
                            "account": "Sistema",
                            "message": (
                                f"worker {worker_slot.worker_id} sin cuentas pendientes; queda idle"
                            ),
                        }
                    )
                    break

                done, _ = await asyncio.wait(
                    active_tasks.keys(),
                    return_when=asyncio.FIRST_COMPLETED,
                )

                for task in done:
                    slot_number = active_tasks.pop(task)
                    available_slots.append(slot_number)
                    available_slots = deque(sorted(available_slots))
                    try:
                        await task
                    except asyncio.CancelledError:
                        raise
                    except Exception as error:
                        await self.log(
                            {
                                "type": "error",
                                "account": "Sistema",
                                "message": (
                                    f"worker {worker_slot.worker_id} slot {slot_number} "
                                    f"termino con error: {error}"
                                ),
                            }
                        )
        except asyncio.CancelledError:
            for task in active_tasks:
                task.cancel()
            if active_tasks:
                await asyncio.gather(*active_tasks.keys(), return_exceptions=True)
            raise
        finally:
            pending_active_tasks = list(active_tasks.keys())
            for task in pending_active_tasks:
                task.cancel()
            if pending_active_tasks:
                await asyncio.gather(*pending_active_tasks, return_exceptions=True)

            worker_slot.active_accounts.clear()

            if self.is_running:
                await self.log(
                    {
                        "type": "info",
                        "account": "Sistema",
                        "message": f"worker {worker_slot.worker_id} finalizado",
                    }
                )

            await self._finalize_campaign_if_complete()

    async def _finalize_campaign_if_complete(self) -> None:
        should_log = False

        async with self._state_lock:
            current_task = asyncio.current_task()
            still_running = any(
                task is not current_task and not task.done() for task in self.tasks
            )
            if still_running or not self.is_running:
                return

            self.is_running = False
            self.tasks.clear()
            self._active_usernames.clear()
            self._pending_leads.clear()
            self._stop_daily_activity_tracking()
            self._set_campaign_status("idle")
            self._set_pending_leads_total()
            should_log = True

        if should_log:
            await self.log(
                {
                    "type": "info",
                    "account": "Sistema",
                    "message": "campana finalizada; no quedan workers activos",
                }
            )

    async def start_campaign(self, accounts: List[Dict[str, Any]]) -> Dict[str, str]:
        if self.is_running:
            await self.log(
                {
                    "type": "info",
                    "account": "Sistema",
                    "message": "ya existe una campana corriendo",
                }
            )
            return {"status": "running"}

        self.workspace_owner_id = self._resolve_workspace_owner_id(accounts)
        if not self.workspace_owner_id:
            await self.log(
                {
                    "type": "error",
                    "account": "Sistema",
                    "message": "no se encontro owner_id del workspace local",
                }
            )
            return {"status": "error", "detail": "Missing workspace owner id"}

        runtime_accounts = await self._resolve_runtime_accounts(accounts)
        if not runtime_accounts:
            await self.log(
                {
                    "type": "error",
                    "account": "Sistema",
                    "message": (
                        "no se pudieron preparar cuentas runtime para la campana; "
                        "revisa los logs previos para la razon exacta por cuenta"
                    ),
                }
            )
            return {"status": "error", "detail": "No runtime accounts available"}

        try:
            settings_exist = await self._load_workspace_settings(self.workspace_owner_id)
            await self._load_templates(self.workspace_owner_id)
            await self._load_pending_leads(self.workspace_owner_id)
        except Exception as error:
            await self.log(
                {
                    "type": "error",
                    "account": "Sistema",
                    "message": str(error),
                }
            )
            return {"status": "error", "detail": str(error)}

        if not self.templates:
            await self.log(
                {
                    "type": "info",
                    "account": "Sistema",
                    "message": "no hay mensajes locales disponibles para iniciar la campana",
                }
            )
            return {"status": "error", "detail": "No message variants"}

        if not self._pending_leads:
            await self.log(
                {
                    "type": "info",
                    "account": "Sistema",
                    "message": "no hay leads libres locales para iniciar la campana",
                }
            )
            return {"status": "error", "detail": "No free leads"}

        worker_slots = self.assign_accounts_to_workers(runtime_accounts)

        self.is_running = True
        self._start_daily_activity_tracking()
        self._browser_open_started = False
        self._active_usernames = {
            database.normalize_username(
                account.get("normalized_username")
                or account.get("instagram_username")
                or account.get("username")
                or ""
            )
            for account in runtime_accounts
        }
        self.message_idx = 0
        self.tasks.clear()
        self._reset_campaign_state(status="running", worker_slots=worker_slots)

        await self.log(
            {
                "type": "info",
                "account": "Sistema",
                "message": (
                    f"campana iniciada con {len(runtime_accounts)} cuentas activas, "
                    f"{self.simultaneous_workers} workers y "
                    f"{self.accounts_per_worker} cuentas maximas por worker"
                ),
            }
        )

        await self.log(
            {
                "type": "info",
                "account": "Sistema",
                "message": (
                    f"datos cargados desde fuentes reales: "
                    f"{len(self._pending_leads)} leads libres, "
                    f"{len(self.templates)} plantillas, "
                    f"delay {self.delay_min:.0f}-{self.delay_max:.0f}s, "
                    f"messagesPerAccount={self.messages_per_account}, "
                    f"maxFailures={self.max_failures}, "
                    f"simultaneousWorkers={self.simultaneous_workers}, "
                    f"accountsPerWorker={self.accounts_per_worker}"
                ),
            }
        )

        if not settings_exist:
            await self.log(
                {
                    "type": "info",
                    "account": "Sistema",
                    "message": "workspace_settings local no existe; se usan defaults locales del runner",
                }
            )

        for worker_slot in worker_slots:
            task = asyncio.create_task(self.run_worker(worker_slot))
            self.tasks.append(task)

        return {"status": "started"}

    async def stop(self) -> Dict[str, str]:
        if not self.is_running:
            self.tasks.clear()
            self._active_usernames.clear()
            self._pending_leads.clear()
            return {"status": "idle"}

        self.is_running = False
        self._stop_daily_activity_tracking()
        self._set_campaign_status("stopped")
        self._set_pending_leads_total()
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()
        self._active_usernames.clear()
        self._pending_leads.clear()
        self._set_pending_leads_total()

        await self.log(
            {
                "type": "info",
                "account": "Sistema",
                "message": "campana frenada por el usuario",
            }
        )

        return {"status": "stopped"}

    def is_account_running(self, username: str) -> bool:
        return database.normalize_username(username) in self._active_usernames
