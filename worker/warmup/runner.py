"""Sequential local warmup runner."""

from __future__ import annotations

import asyncio
import logging
import random
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from uuid import uuid4

from .. import database, metadata_store as metadata, session_manager
from ..account_runtime import LocalAccountRuntime, LocalExecutionError
from ..campaign_runner import CampaignRunner
from .behavior import (
    ACTION_COMMENT,
    ACTION_FINISH,
    ACTION_FOLLOW,
    ACTION_IDLE,
    ACTION_LIKE,
    ACTION_OPEN_PROFILE,
    ACTION_SCROLL_FEED,
    ACTION_VIEW_PROFILE_POSTS,
    ACTION_VIEW_REELS,
    ACTION_VIEW_STORIES,
    ActionExecutor,
    ActionSelector,
    FailureHandler,
    LeadProfileProvider,
    SessionState,
    WarmUpConfig,
    summarize_state,
)


LOGGER = logging.getLogger(__name__)
HOME_URL = "https://www.instagram.com/"
EXPLORE_URL = "https://www.instagram.com/explore/"
REELS_URL = "https://www.instagram.com/reels/"
SURFACE_CHOICES = (
    ("explore", EXPLORE_URL),
    ("reels", REELS_URL),
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _empty_summary() -> Dict[str, int]:
    return {
        "accounts_total": 0,
        "accounts_completed": 0,
        "likes_completed": 0,
        "follows_completed": 0,
        "comments_completed": 0,
        "reels_viewed": 0,
        "feed_scrolls": 0,
        "profiles_visited": 0,
        "stories_viewed": 0,
        "restarts": 0,
        "hard_failures": 0,
        "skipped_accounts": 0,
    }


def _build_initial_state() -> Dict[str, Any]:
    return {
        "status": "idle",
        "run_id": "",
        "started_at": None,
        "finished_at": None,
        "current_account_id": None,
        "current_account_username": "",
        "current_surface": "",
        "config": dict(database.DEFAULT_WARMUP_SETTINGS),
        "summary": _empty_summary(),
        "accounts": [],
        "last_error": "",
    }


class WarmupRunner:
    def __init__(self, account_runtime: LocalAccountRuntime, campaign_runner: CampaignRunner) -> None:
        self._account_runtime = account_runtime
        self._campaign_runner = campaign_runner
        self._state = _build_initial_state()
        self._state_lock = asyncio.Lock()
        self._task: Optional[asyncio.Task] = None
        self._stop_requested = False
        self._active_usernames: set[str] = set()

    @property
    def is_running(self) -> bool:
        task = self._task
        return bool(task and not task.done())

    def is_account_running(self, username: str) -> bool:
        return database.normalize_username(username) in self._active_usernames

    def _account_state_id(self, account: Dict[str, Any]) -> str:
        return str(account.get("local_account_id") or account.get("id") or "").strip()

    def _account_event_id(self, account: Dict[str, Any]) -> Optional[int]:
        raw_id = self._account_state_id(account)
        try:
            return int(raw_id)
        except (TypeError, ValueError):
            return None

    async def shutdown(self) -> None:
        if self.is_running:
            await self.stop()

    async def get_status_snapshot(self) -> Dict[str, Any]:
        config_payload = await database.get_warmup_settings()
        async with self._state_lock:
            snapshot = deepcopy(self._state)
        snapshot["config_exists"] = config_payload["exists"]
        snapshot["saved_config"] = config_payload["settings"]
        return snapshot

    async def start(self) -> Dict[str, str]:
        if self.is_running:
            raise LocalExecutionError("Warmup is already running.", status_code=409)

        if self._campaign_runner.is_running:
            raise LocalExecutionError(
                "Stop the active campaign before starting warmup.",
                status_code=409,
            )

        config_payload = await database.get_warmup_settings()
        if not config_payload["exists"]:
            raise LocalExecutionError(
                "Warmup needs a saved local configuration before it can be activated.",
                status_code=409,
            )

        config = config_payload["settings"]
        public_accounts = await metadata.list_local_cache_accounts(config["account_ids"])
        accounts_by_id = {
            int(account.get("local_account_id") or account["id"]): account for account in public_accounts
        }

        run_id = uuid4().hex
        account_entries: List[Dict[str, Any]] = []
        active_usernames: set[str] = set()
        runnable_count = 0
        skipped_count = 0

        for account_id in config["account_ids"]:
            public_account = accounts_by_id.get(int(account_id))
            username = ""
            if public_account is not None:
                username = str(public_account.get("instagram_username") or "").strip()

            entry = {
                "account_id": str(account_id),
                "username": username,
                "status": "pending",
                "likes_completed": 0,
                "likes_target": int(config["likes_per_account"]),
                "follows_completed": 0,
                "follows_target": int(config["follows_per_account"]),
                "comments_completed": 0,
                "comments_target": int((config.get("behavior_engine") or {}).get("max_comments_per_account") or 0),
                "reels_viewed": 0,
                "feed_scrolls": 0,
                "profiles_visited": 0,
                "stories_viewed": 0,
                "consecutive_failures": 0,
                "started_at": None,
                "finished_at": None,
                "last_error": "",
            }

            if public_account is None:
                entry["status"] = "skipped"
                entry["finished_at"] = _utc_now()
                entry["last_error"] = "La cuenta configurada ya no existe localmente."
                skipped_count += 1
            elif not database.coerce_is_active(public_account.get("is_active"), default=True):
                entry["status"] = "skipped"
                entry["finished_at"] = _utc_now()
                entry["last_error"] = "La cuenta esta desactivada para campana y warmup."
                skipped_count += 1
            elif public_account.get("login_status") != "connected":
                entry["status"] = "skipped"
                entry["finished_at"] = _utc_now()
                entry["last_error"] = "La cuenta ya no figura como conectada."
                skipped_count += 1
            else:
                active_usernames.add(database.normalize_username(username))
                runnable_count += 1

            account_entries.append(entry)

        if not runnable_count:
            raise LocalExecutionError(
                "No connected active accounts are available for the saved warmup configuration.",
                status_code=409,
            )

        self._stop_requested = False
        self._active_usernames = active_usernames
        async with self._state_lock:
            self._state = {
                "status": "running",
                "run_id": run_id,
                "started_at": _utc_now(),
                "finished_at": None,
                "current_account_id": None,
                "current_account_username": "",
                "current_surface": "",
                "config": dict(config),
                "summary": {
                    **_empty_summary(),
                    "accounts_total": len(account_entries),
                    "accounts_completed": skipped_count,
                    "skipped_accounts": skipped_count,
                },
                "accounts": account_entries,
                "last_error": "",
            }

        await self._log_event(
            message=(
                f"Warmup iniciado con {runnable_count} cuenta(s) conectada(s), "
                f"duracion {config['duration_minutes']} min, "
                f"{config['likes_per_account']} like(s) y {config['follows_per_account']} follow(s) por cuenta."
            ),
            event_type="warmup_started",
        )

        self._task = asyncio.create_task(self._run(config, run_id))
        return {"status": "started"}

    async def stop(self) -> Dict[str, str]:
        if not self.is_running:
            return {"status": "idle"}

        self._stop_requested = True
        await self._set_status("stopping")
        await self._log_event(
            message="Warmup detenido por el usuario.",
            event_type="warmup_stop_requested",
            level="warning",
        )

        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

        return {"status": "stopped"}

    async def _run(self, config: Dict[str, Any], run_id: str) -> None:
        try:
            for account_entry in await self._get_state_accounts():
                if account_entry["status"] != "pending":
                    continue
                if self._stop_requested:
                    break
                await self._run_account(account_entry, config, run_id)
        except asyncio.CancelledError:
            pass
        except Exception as error:
            LOGGER.exception("Warmup runner crashed")
            await self._log_event(
                message=f"Warmup finalizado con error: {error}",
                event_type="warmup_failed",
                level="error",
            )
            await self._finish("error", last_error=str(error))
            self._active_usernames.clear()
            self._task = None
            return

        final_status = "stopped" if self._stop_requested else "completed"
        final_message = (
            "Warmup detenido antes de completar todas las cuentas."
            if self._stop_requested
            else "Warmup completado."
        )
        await self._log_event(
            message=final_message,
            event_type="warmup_finished",
            level="info" if final_status == "completed" else "warning",
        )
        await self._finish(final_status)
        self._active_usernames.clear()
        self._task = None

    async def _run_account(
        self,
        account_entry: Dict[str, Any],
        config: Dict[str, Any],
        run_id: str,
    ) -> None:
        account_id = account_entry["account_id"]
        username = account_entry["username"]
        account_lock = self._account_runtime.get_account_lock(account_id)

        await self._update_account_state(
            account_id,
            status="running",
            started_at=_utc_now(),
            last_error="",
            consecutive_failures=0,
        )
        await self._set_current_account(account_id, username, "")
        await self._log_event(
            message=f"Iniciando warmup para @{username}.",
            event_type="account_started",
            account_id=int(account_id),
            account_username=username,
        )

        async with account_lock:
            if self._account_runtime.is_account_busy(account_id):
                await self._skip_account(
                    account_id,
                    username,
                    "La cuenta ya tiene otra operacion local abierta o en cola.",
                    run_id=run_id,
                )
                return

            runtime_account = await metadata.get_local_account_runtime(account_id)
            if runtime_account["login_status"] != "connected":
                await self._skip_account(
                    account_id,
                    username,
                    "La cuenta dejo de estar conectada antes de iniciar el warmup.",
                    run_id=run_id,
                )
                return

            if self._campaign_runner.is_account_running(username):
                await self._skip_account(
                    account_id,
                    username,
                    "La cuenta esta ocupada por una campana activa.",
                    run_id=run_id,
                )
                return

            try:
                result = await self._run_account_session(runtime_account, config, run_id)
            except asyncio.CancelledError:
                await self._update_account_state(
                    account_id,
                    status="stopped",
                    finished_at=_utc_now(),
                )
                await self._increment_summary(accounts_completed=1)
                self._active_usernames.discard(database.normalize_username(username))
                raise
            except Exception as error:
                await self._update_account_state(
                    account_id,
                    status="failed",
                    finished_at=_utc_now(),
                    last_error=str(error),
                )
                await self._increment_summary(accounts_completed=1)
                await self._log_event(
                    message=f"Warmup fallido para @{username}: {error}",
                    event_type="account_failed",
                    account_id=int(account_id),
                    account_username=username,
                    level="error",
                    run_id=run_id,
                )
                self._active_usernames.discard(database.normalize_username(username))
                return

        account_status = "completed" if not self._stop_requested else "stopped"
        if result.get("final_status") == "failed":
            account_status = "failed"

        await self._update_account_state(
            account_id,
            status=account_status,
            finished_at=_utc_now(),
            likes_completed=result["likes_completed"],
            follows_completed=result["follows_completed"],
            comments_completed=result.get("comments_completed", 0),
            reels_viewed=result.get("reels_viewed", 0),
            feed_scrolls=result.get("feed_scrolls", 0),
            profiles_visited=result.get("profiles_visited", 0),
            stories_viewed=result.get("stories_viewed", 0),
            consecutive_failures=result.get("failures", 0) if account_status == "failed" else 0,
        )
        await self._increment_summary(accounts_completed=1)
        await self._log_event(
            message=(
                f"Cuenta @{username} finalizada. Likes: {result['likes_completed']}, "
                f"follows: {result['follows_completed']}, "
                f"comentarios: {result.get('comments_completed', 0)}, "
                f"reels: {result.get('reels_viewed', 0)}, "
                f"perfiles: {result.get('profiles_visited', 0)}, "
                f"fallos: {result.get('failures', 0)}."
            ),
            event_type="account_completed",
            account_id=int(account_id),
            account_username=username,
            level="warning" if account_status == "failed" else "info",
            run_id=run_id,
        )
        self._active_usernames.discard(database.normalize_username(username))
        await self._set_current_account(None, "", "")

    async def _run_account_session(
        self,
        account: Dict[str, Any],
        config: Dict[str, Any],
        run_id: str,
    ) -> Dict[str, int]:
        behavior_config = WarmUpConfig.from_dict(config)
        if behavior_config.behavior.enabled:
            return await self._run_account_session_dynamic(account, config, run_id, behavior_config)
        return await self._run_account_session_classic(account, config, run_id)

    async def _run_account_session_classic(
        self,
        account: Dict[str, Any],
        config: Dict[str, Any],
        run_id: str,
    ) -> Dict[str, int]:
        handle = await self._open_browser(account)
        account_state_id = self._account_state_id(account)
        account_event_id = self._account_event_id(account)
        surface_name, surface_url = random.choice(SURFACE_CHOICES)

        try:
            await self._navigate_to_surface(handle.page, surface_name, surface_url)
            await self._set_current_account(account_state_id, account["instagram_username"], surface_name)
            await self._log_event(
                message=f"Surface inicial: {surface_name}.",
                event_type="surface_changed",
                account_id=account_event_id,
                account_username=account["instagram_username"],
                run_id=run_id,
            )

            duration_seconds = max(1, int(config["duration_minutes"]) * 60)
            like_schedule = self._build_schedule(duration_seconds, int(config["likes_per_account"]))
            follow_schedule = self._build_schedule(duration_seconds, int(config["follows_per_account"]))
            like_index = 0
            follow_index = 0
            likes_completed = 0
            follows_completed = 0
            consecutive_failures = 0

            loop = asyncio.get_running_loop()
            started_at = loop.time()
            finish_at = started_at + duration_seconds
            next_surface_switch_at = started_at + random.uniform(25.0, 55.0)

            while loop.time() < finish_at:
                if self._stop_requested:
                    break

                now = loop.time()
                if now >= next_surface_switch_at:
                    surface_name, surface_url = random.choice(SURFACE_CHOICES)
                    await self._navigate_to_surface(handle.page, surface_name, surface_url)
                    await self._set_current_account(account_state_id, account["instagram_username"], surface_name)
                    await self._log_event(
                        message=f"Surface cambiada a {surface_name}.",
                        event_type="surface_changed",
                        account_id=account_event_id,
                        account_username=account["instagram_username"],
                        run_id=run_id,
                    )
                    next_surface_switch_at = now + random.uniform(25.0, 55.0)

                while like_index < len(like_schedule) and now >= started_at + like_schedule[like_index]:
                    outcome = await self._attempt_like(handle.page)
                    if outcome["status"] == "success":
                        likes_completed += 1
                        consecutive_failures = 0
                        await self._update_account_state(
                            account_state_id,
                            likes_completed=likes_completed,
                            consecutive_failures=0,
                        )
                        await self._increment_summary(likes_completed=1)
                        await self._log_event(
                            message="Like realizado.",
                            event_type="like_completed",
                            account_id=account_event_id,
                            account_username=account["instagram_username"],
                            run_id=run_id,
                        )
                    elif outcome["status"] == "hard_failure":
                        consecutive_failures += 1
                        await self._update_account_state(
                            account_state_id,
                            consecutive_failures=consecutive_failures,
                            last_error=outcome["message"],
                        )
                        await self._increment_summary(hard_failures=1)
                        await self._log_event(
                            message=outcome["message"],
                            event_type="like_failed",
                            account_id=account_event_id,
                            account_username=account["instagram_username"],
                            run_id=run_id,
                            level="warning",
                        )
                        if consecutive_failures >= int(config["failure_threshold"]):
                            handle = await self._restart_browser(
                                handle,
                                account,
                                surface_name,
                                surface_url,
                                run_id,
                                reason=outcome["message"],
                            )
                            consecutive_failures = 0
                            await self._update_account_state(
                                account_state_id,
                                consecutive_failures=0,
                            )
                    like_index += 1

                while follow_index < len(follow_schedule) and now >= started_at + follow_schedule[follow_index]:
                    outcome = await self._attempt_follow(handle.page, surface_url)
                    if outcome["status"] == "success":
                        follows_completed += 1
                        consecutive_failures = 0
                        await self._update_account_state(
                            account_state_id,
                            follows_completed=follows_completed,
                            consecutive_failures=0,
                        )
                        await self._increment_summary(follows_completed=1)
                        await self._log_event(
                            message=outcome["message"],
                            event_type="follow_completed",
                            account_id=account_event_id,
                            account_username=account["instagram_username"],
                            run_id=run_id,
                        )
                    elif outcome["status"] == "hard_failure":
                        consecutive_failures += 1
                        await self._update_account_state(
                            account_state_id,
                            consecutive_failures=consecutive_failures,
                            last_error=outcome["message"],
                        )
                        await self._increment_summary(hard_failures=1)
                        await self._log_event(
                            message=outcome["message"],
                            event_type="follow_failed",
                            account_id=account_event_id,
                            account_username=account["instagram_username"],
                            run_id=run_id,
                            level="warning",
                        )
                        if consecutive_failures >= int(config["failure_threshold"]):
                            handle = await self._restart_browser(
                                handle,
                                account,
                                surface_name,
                                surface_url,
                                run_id,
                                reason=outcome["message"],
                            )
                            consecutive_failures = 0
                            await self._update_account_state(
                                account_state_id,
                                consecutive_failures=0,
                            )
                    follow_index += 1

                await self._scroll_page(handle.page)
                await asyncio.sleep(random.uniform(2.0, 4.0))

            return {
                "likes_completed": likes_completed,
                "follows_completed": follows_completed,
            }
        finally:
            await session_manager.close_open_browser(handle)

    async def _run_account_session_dynamic(
        self,
        account: Dict[str, Any],
        config: Dict[str, Any],
        run_id: str,
        warmup_config: WarmUpConfig,
    ) -> Dict[str, int]:
        handle = await self._open_browser(account)
        account_state_id = self._account_state_id(account)
        account_event_id = self._account_event_id(account)
        surface_name, surface_url = random.choice(SURFACE_CHOICES)
        behavior_config = warmup_config.behavior
        selector = ActionSelector(behavior_config)
        executor = ActionExecutor(self)
        failure_handler = FailureHandler(warmup_config.failure_threshold)
        lead_provider = LeadProfileProvider(
            enabled=behavior_config.use_leads,
            max_profiles=behavior_config.max_profiles_per_account,
        )

        loop = asyncio.get_running_loop()
        started_at = loop.time()
        state = SessionState(
            account_id=account_state_id,
            account_username=account["instagram_username"],
            started_at=started_at,
            finish_at=started_at + warmup_config.duration_seconds,
        )

        try:
            await self._navigate_to_surface(handle.page, surface_name, surface_url)
            await self._set_current_account(account_state_id, account["instagram_username"], surface_name)
            await self._log_event(
                message=(
                    "Behavior Engine activado. "
                    f"Likes max: {behavior_config.max_likes_per_account}, "
                    f"follows max: {behavior_config.max_follows_per_account}, "
                    f"comentarios max: {behavior_config.max_comments_per_account}, "
                    f"perfiles max: {behavior_config.max_profiles_per_account}."
                ),
                event_type="behavior_engine_started",
                account_id=account_event_id,
                account_username=account["instagram_username"],
                run_id=run_id,
            )

            await lead_provider.load()
            if behavior_config.use_leads and not lead_provider.has_profiles:
                await self._log_event(
                    message="No hay leads disponibles para WarmUp; se usaran reels/feed/explore como fallback.",
                    event_type="behavior_leads_unavailable",
                    account_id=account_event_id,
                    account_username=account["instagram_username"],
                    run_id=run_id,
                    level="warning",
                )

            while loop.time() < state.finish_at:
                if self._stop_requested:
                    state.final_status = "stopped"
                    state.final_reason = "detenido por el usuario"
                    break

                await self._log_behavior_limits(account, state, behavior_config, run_id)
                now = loop.time()
                action, selection_reason = selector.select_next_action(state, now)
                if action == ACTION_FINISH:
                    state.final_reason = selection_reason
                    await self._log_event(
                        message=f"Se cierra la sesion de actividad: {selection_reason}.",
                        event_type="behavior_session_finishing",
                        account_id=account_event_id,
                        account_username=account["instagram_username"],
                        run_id=run_id,
                    )
                    break

                state.mark_action(action)
                await self._log_event(
                    message=f"Accion seleccionada: {action} ({selection_reason}).",
                    event_type="behavior_action_selected",
                    account_id=account_event_id,
                    account_username=account["instagram_username"],
                    run_id=run_id,
                )

                before = summarize_state(state, loop.time())
                outcome = await executor.execute(
                    action,
                    page=handle.page,
                    account=account,
                    state=state,
                    config=behavior_config,
                    lead_provider=lead_provider,
                    run_id=run_id,
                )
                after = summarize_state(state, loop.time())
                await self._sync_behavior_progress(account, before, after)

                if outcome["status"] == "success":
                    failure_handler.register_success(state)
                    await self._update_account_state(
                        account_state_id,
                        consecutive_failures=state.failures,
                        last_error="",
                    )
                    await self._log_event(
                        message=outcome["message"],
                        event_type=f"behavior_{action}_completed",
                        account_id=account_event_id,
                        account_username=account["instagram_username"],
                        run_id=run_id,
                    )
                elif outcome["status"] == "soft_skip":
                    await self._log_event(
                        message=f"Accion omitida ({action}): {outcome['message']}",
                        event_type=f"behavior_{action}_skipped",
                        account_id=account_event_id,
                        account_username=account["instagram_username"],
                        run_id=run_id,
                        level="info",
                    )
                else:
                    should_stop = failure_handler.register_failure(state, action)
                    await self._update_account_state(
                        account_state_id,
                        consecutive_failures=state.failures,
                        last_error=outcome["message"],
                    )
                    await self._increment_summary(hard_failures=1)
                    await self._log_event(
                        message=f"Accion fallida ({action}): {outcome['message']}",
                        event_type=f"behavior_{action}_failed",
                        account_id=account_event_id,
                        account_username=account["instagram_username"],
                        run_id=run_id,
                        level="warning",
                    )
                    if should_stop:
                        state.final_status = "failed"
                        state.final_reason = "umbral de fallos alcanzado"
                        await self._log_event(
                            message=(
                                f"Umbral de fallos alcanzado ({warmup_config.failure_threshold}); "
                                "se detiene esta cuenta y se pasa a la siguiente."
                            ),
                            event_type="behavior_failure_threshold_reached",
                            account_id=account_event_id,
                            account_username=account["instagram_username"],
                            run_id=run_id,
                            level="error",
                        )
                        break

                delay = min(behavior_config.random_delay(), max(0.0, state.seconds_remaining(loop.time())))
                if delay > 0:
                    await self._sleep_dynamic(delay)

            summary = summarize_state(state, loop.time())
            await self._log_event(
                message=(
                    f"Resumen @{account['instagram_username']}: tiempo activo {summary['active_seconds']}s, "
                    f"reels {summary['reels_viewed']}, feed {summary['feed_scrolls']}, "
                    f"perfiles {summary['profiles_visited']}, likes {summary['likes_completed']}, "
                    f"follows {summary['follows_completed']}, comentarios {summary['comments_completed']}, "
                    f"historias {summary['stories_viewed']}, fallos {summary['failures']}, "
                    f"estado {summary['final_status']}."
                ),
                event_type="behavior_account_summary",
                account_id=account_event_id,
                account_username=account["instagram_username"],
                run_id=run_id,
                level="warning" if summary["final_status"] == "failed" else "info",
            )
            return summary
        finally:
            await session_manager.close_open_browser(handle)

    async def _log_behavior_limits(
        self,
        account: Dict[str, Any],
        state: SessionState,
        config: Any,
        run_id: str,
    ) -> None:
        limits = (
            ("likes", state.likes_done, config.max_likes_per_account),
            ("follows", state.follows_done, config.max_follows_per_account),
            ("comentarios", state.comments_done, config.max_comments_per_account),
            ("perfiles", len(state.profiles_visited), config.max_profiles_per_account),
        )
        for label, done, limit in limits:
            if limit <= 0 or done < limit or label in state.logged_limits:
                continue
            state.logged_limits.add(label)
            await self._log_event(
                message=f"Limite alcanzado para {label}: {done}/{limit}.",
                event_type="behavior_limit_reached",
                account_id=self._account_event_id(account),
                account_username=account["instagram_username"],
                run_id=run_id,
            )

    async def _sync_behavior_progress(
        self,
        account: Dict[str, Any],
        before: Dict[str, Any],
        after: Dict[str, Any],
    ) -> None:
        deltas = {
            "likes_completed": int(after["likes_completed"]) - int(before["likes_completed"]),
            "follows_completed": int(after["follows_completed"]) - int(before["follows_completed"]),
            "comments_completed": int(after["comments_completed"]) - int(before["comments_completed"]),
            "reels_viewed": int(after["reels_viewed"]) - int(before["reels_viewed"]),
            "feed_scrolls": int(after["feed_scrolls"]) - int(before["feed_scrolls"]),
            "profiles_visited": int(after["profiles_visited"]) - int(before["profiles_visited"]),
            "stories_viewed": int(after["stories_viewed"]) - int(before["stories_viewed"]),
        }
        await self._update_account_state(
            self._account_state_id(account),
            likes_completed=after["likes_completed"],
            follows_completed=after["follows_completed"],
            comments_completed=after["comments_completed"],
            reels_viewed=after["reels_viewed"],
            feed_scrolls=after["feed_scrolls"],
            profiles_visited=after["profiles_visited"],
            stories_viewed=after["stories_viewed"],
        )
        increments = {key: value for key, value in deltas.items() if value > 0}
        if increments:
            await self._increment_summary(**increments)

    async def _open_browser(self, account: Dict[str, Any]) -> session_manager.OpenBrowserHandle:
        open_result = await session_manager.open_local_account_feed(account)
        if not open_result.get("ok") or open_result.get("handle") is None:
            raise LocalExecutionError(
                open_result.get("status_detail") or "Unable to open the account browser for warmup.",
                status_code=409,
            )
        return open_result["handle"]

    async def _restart_browser(
        self,
        handle: session_manager.OpenBrowserHandle,
        account: Dict[str, Any],
        surface_name: str,
        surface_url: str,
        run_id: str,
        *,
        reason: str,
    ) -> session_manager.OpenBrowserHandle:
        await self._increment_summary(restarts=1)
        await self._log_event(
            message=f"Se reinicia el browser para @{account['instagram_username']}: {reason}",
            event_type="browser_restarted",
            account_id=self._account_event_id(account),
            account_username=account["instagram_username"],
            run_id=run_id,
            level="warning",
        )
        await session_manager.close_open_browser(handle)
        next_handle = await self._open_browser(account)
        await self._navigate_to_surface(next_handle.page, surface_name, surface_url)
        await self._set_current_account(self._account_state_id(account), account["instagram_username"], surface_name)
        return next_handle

    def _build_schedule(self, duration_seconds: int, total_actions: int) -> List[float]:
        if total_actions <= 0:
            return []

        slot_size = max(duration_seconds / total_actions, 1.0)
        schedule: List[float] = []
        for index in range(total_actions):
            base = slot_size * index
            jitter = min(max(slot_size * 0.35, 0.5), 8.0)
            scheduled = base + random.uniform(0.5, jitter)
            if schedule and scheduled <= schedule[-1]:
                scheduled = schedule[-1] + 0.4
            schedule.append(min(scheduled, float(duration_seconds)))
        return schedule

    async def _navigate_to_surface(self, page: Any, surface_name: str, surface_url: str) -> None:
        await page.goto(surface_url, wait_until="domcontentloaded", timeout=90000)
        await page.bring_to_front()
        await self._dismiss_common_prompts(page)
        await asyncio.sleep(random.uniform(1.0, 2.0))

    async def _dismiss_common_prompts(self, page: Any) -> None:
        try:
            await page.keyboard.press("Escape")
        except Exception:
            pass

        try:
            await page.evaluate(
                """
                () => {
                  const labels = new Set([
                    'not now',
                    'ahora no',
                    'cancel',
                    'cancelar',
                    'close',
                    'cerrar'
                  ]);
                  const isVisible = (node) => {
                    const rect = node.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                  };
                  for (const node of document.querySelectorAll('button, [role="button"]')) {
                    const text = String(node.innerText || node.getAttribute('aria-label') || '').trim().toLowerCase();
                    if (labels.has(text) && isVisible(node)) {
                      node.click();
                      return true;
                    }
                  }
                  return false;
                }
                """
            )
        except Exception:
            pass

    async def _scroll_page(self, page: Any) -> None:
        try:
            await page.mouse.wheel(0, random.randint(900, 1800))
        except Exception:
            await page.keyboard.press("PageDown")

    async def _open_profile_page(
        self,
        page: Any,
        account: Dict[str, Any],
        username: str,
    ) -> Dict[str, str]:
        normalized_username = database.normalize_username(username)
        if not normalized_username:
            return {"status": "soft_skip", "message": "no hay perfil valido para abrir."}
        try:
            await page.goto(
                f"https://www.instagram.com/{normalized_username}/",
                wait_until="domcontentloaded",
                timeout=90000,
            )
            await self._dismiss_common_prompts(page)
            await self._set_current_account(
                self._account_state_id(account),
                account["instagram_username"],
                f"profile:{normalized_username}",
            )
            return {"status": "success", "message": f"Perfil @{normalized_username} abierto."}
        except Exception as error:
            return {
                "status": "hard_failure",
                "message": f"Error abriendo perfil @{normalized_username}: {error}",
            }

    async def _open_random_visible_post(self, page: Any) -> Dict[str, str]:
        try:
            clicked = await page.evaluate(
                """
                () => {
                  const isVisible = (node) => {
                    const rect = node.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                  };
                  const posts = Array.from(document.querySelectorAll('a[href^="/p/"], a[href^="/reel/"]'))
                    .filter((node) => isVisible(node));
                  if (!posts.length) {
                    return false;
                  }
                  const index = Math.floor(Math.random() * Math.min(posts.length, 9));
                  posts[index].click();
                  return true;
                }
                """
            )
            if not clicked:
                return {"status": "soft_skip", "message": "no se encontraron publicaciones visibles."}
            await self._sleep_dynamic(random.uniform(1.4, 2.6))
            return {"status": "success", "message": "Publicacion abierta."}
        except Exception as error:
            return {"status": "hard_failure", "message": f"Error abriendo publicacion: {error}"}

    async def _sleep_dynamic(self, seconds: float) -> None:
        end_at = asyncio.get_running_loop().time() + max(0.0, seconds)
        while not self._stop_requested and asyncio.get_running_loop().time() < end_at:
            await asyncio.sleep(min(1.0, end_at - asyncio.get_running_loop().time()))

    async def _execute_behavior_view_reels(
        self,
        *,
        page: Any,
        account: Dict[str, Any],
        state: SessionState,
        config: Any,
        **_: Any,
    ) -> Dict[str, str]:
        try:
            await self._navigate_to_surface(page, "reels", REELS_URL)
            await self._set_current_account(self._account_state_id(account), account["instagram_username"], "reels")
            watch_seconds = config.random_reel_watch_seconds()
            end_at = asyncio.get_running_loop().time() + watch_seconds
            while not self._stop_requested and asyncio.get_running_loop().time() < end_at:
                await self._sleep_dynamic(random.uniform(2.5, 5.5))
                await self._scroll_page(page)
            state.reels_viewed += 1
            return {"status": "success", "message": f"Reels vistos durante {int(watch_seconds)}s."}
        except Exception as error:
            return {"status": "hard_failure", "message": f"Error viendo reels: {error}"}

    async def _execute_behavior_scroll_feed(
        self,
        *,
        page: Any,
        account: Dict[str, Any],
        state: SessionState,
        **_: Any,
    ) -> Dict[str, str]:
        try:
            await self._navigate_to_surface(page, "feed", HOME_URL)
            await self._set_current_account(self._account_state_id(account), account["instagram_username"], "feed")
            for _index in range(random.randint(1, 3)):
                await self._scroll_page(page)
                await self._sleep_dynamic(random.uniform(1.0, 2.8))
            state.feed_scrolls += 1
            return {"status": "success", "message": "Feed scrolleado."}
        except Exception as error:
            return {"status": "hard_failure", "message": f"Error scrolleando feed: {error}"}

    async def _execute_behavior_open_profile(
        self,
        *,
        page: Any,
        account: Dict[str, Any],
        state: SessionState,
        config: Any,
        lead_provider: LeadProfileProvider,
        **_: Any,
    ) -> Dict[str, str]:
        if len(state.profiles_visited) >= config.max_profiles_per_account:
            return {"status": "soft_skip", "message": "limite de perfiles alcanzado."}

        username = await lead_provider.next_profile(state.profiles_visited)
        source = "lead"
        if not username:
            excluded = set(state.profiles_visited)
            excluded.add(database.normalize_username(account["instagram_username"]))
            excluded.add(database.normalize_username(state.current_profile_username))
            candidate = await self._find_visible_profile_candidate(page, excluded_usernames=excluded)
            username = str(candidate.get("username") or "").strip() if candidate else ""
            source = "surface"

        if not username:
            return {"status": "soft_skip", "message": "sin leads ni perfiles visibles; fallback a feed/reels."}

        outcome = await self._open_profile_page(page, account, username)
        if outcome["status"] != "success":
            return outcome
        await self._sleep_dynamic(config.random_profile_seconds())
        normalized_username = database.normalize_username(username)
        state.current_profile_username = normalized_username
        state.profiles_visited.add(normalized_username)
        return {"status": "success", "message": f"Perfil @{normalized_username} abierto desde {source}."}

    async def _execute_behavior_view_profile_posts(
        self,
        *,
        page: Any,
        account: Dict[str, Any],
        state: SessionState,
        config: Any,
        **_: Any,
    ) -> Dict[str, str]:
        if not state.current_profile_username:
            return {"status": "soft_skip", "message": "no hay perfil abierto."}
        profile_outcome = await self._open_profile_page(page, account, state.current_profile_username)
        if profile_outcome["status"] != "success":
            return profile_outcome
        post_outcome = await self._open_random_visible_post(page)
        if post_outcome["status"] != "success":
            return post_outcome
        await self._sleep_dynamic(config.random_profile_seconds())
        return {"status": "success", "message": f"Publicaciones de @{state.current_profile_username} vistas."}

    async def _execute_behavior_like(
        self,
        *,
        page: Any,
        account: Dict[str, Any],
        state: SessionState,
        config: Any,
        **_: Any,
    ) -> Dict[str, str]:
        if state.likes_done >= config.max_likes_per_account:
            return {"status": "soft_skip", "message": "limite de likes alcanzado."}
        if not state.current_profile_username:
            return {"status": "soft_skip", "message": "no hay perfil abierto para like."}
        profile_outcome = await self._open_profile_page(page, account, state.current_profile_username)
        if profile_outcome["status"] != "success":
            return profile_outcome
        post_outcome = await self._open_random_visible_post(page)
        if post_outcome["status"] != "success":
            return post_outcome
        outcome = await self._attempt_like(page)
        if outcome["status"] == "success":
            state.likes_done += 1
        return outcome

    async def _execute_behavior_follow(
        self,
        *,
        page: Any,
        account: Dict[str, Any],
        state: SessionState,
        config: Any,
        **_: Any,
    ) -> Dict[str, str]:
        if state.follows_done >= config.max_follows_per_account:
            return {"status": "soft_skip", "message": "limite de follows alcanzado."}
        profile_outcome = await self._open_profile_page(page, account, state.current_profile_username)
        if profile_outcome["status"] != "success":
            return profile_outcome
        outcome = await self._attempt_follow_current_profile(page, state.current_profile_username)
        if outcome["status"] == "success":
            state.follows_done += 1
        return outcome

    async def _execute_behavior_view_stories(
        self,
        *,
        page: Any,
        account: Dict[str, Any],
        state: SessionState,
        **_: Any,
    ) -> Dict[str, str]:
        if not state.current_profile_username:
            return {"status": "soft_skip", "message": "no hay perfil abierto."}
        profile_outcome = await self._open_profile_page(page, account, state.current_profile_username)
        if profile_outcome["status"] != "success":
            return profile_outcome
        try:
            opened = await page.evaluate(
                """
                () => {
                  const candidates = Array.from(document.querySelectorAll('header a, header button, a[href*="/stories/"]'))
                    .filter((node) => {
                      const rect = node.getBoundingClientRect();
                      const label = String(node.getAttribute('aria-label') || node.innerText || '').toLowerCase();
                      return rect.width > 0 && rect.height > 0 && (
                        node.href?.includes('/stories/') ||
                        label.includes('story') ||
                        label.includes('historia')
                      );
                    });
                  if (!candidates.length) {
                    return false;
                  }
                  candidates[0].click();
                  return true;
                }
                """
            )
            if not opened:
                return {"status": "soft_skip", "message": "no hay historias visibles o disponibles."}
            await self._sleep_dynamic(random.uniform(4.0, 9.0))
            try:
                await page.keyboard.press("Escape")
            except Exception:
                pass
            state.stories_viewed += 1
            return {"status": "success", "message": f"Historias vistas en @{state.current_profile_username}."}
        except Exception as error:
            return {"status": "hard_failure", "message": f"Error mirando historias: {error}"}

    async def _execute_behavior_comment(
        self,
        *,
        page: Any,
        account: Dict[str, Any],
        state: SessionState,
        config: Any,
        **_: Any,
    ) -> Dict[str, str]:
        if not config.comment_enabled:
            return {"status": "soft_skip", "message": "comentarios desactivados."}
        if state.comments_done >= config.max_comments_per_account:
            return {"status": "soft_skip", "message": "limite de comentarios alcanzado."}
        if not config.comment_templates:
            return {"status": "soft_skip", "message": "sin comentarios configurados."}
        if not state.current_profile_username:
            return {"status": "soft_skip", "message": "no hay perfil abierto para comentario."}

        comment = random.choice(config.comment_templates)
        profile_outcome = await self._open_profile_page(page, account, state.current_profile_username)
        if profile_outcome["status"] != "success":
            return profile_outcome
        post_outcome = await self._open_random_visible_post(page)
        if post_outcome["status"] != "success":
            return post_outcome
        try:
            submitted = await page.evaluate(
                """
                async (comment) => {
                  const isVisible = (node) => {
                    const rect = node.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                  };
                  let box = Array.from(document.querySelectorAll('textarea, [contenteditable="true"]'))
                    .find((node) => isVisible(node));
                  if (!box) {
                    const buttons = Array.from(document.querySelectorAll('button, [role="button"]'));
                    const commentButton = buttons.find((node) => {
                      const label = String(node.innerText || node.getAttribute('aria-label') || '').toLowerCase();
                      return isVisible(node) && (label.includes('comment') || label.includes('comentar'));
                    });
                    if (commentButton) {
                      commentButton.click();
                      await new Promise((resolve) => setTimeout(resolve, 500));
                    }
                    box = Array.from(document.querySelectorAll('textarea, [contenteditable="true"]'))
                      .find((node) => isVisible(node));
                  }
                  if (!box) {
                    return false;
                  }
                  box.focus();
                  if (box.tagName.toLowerCase() === 'textarea') {
                    box.value = comment;
                    box.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: comment }));
                  } else {
                    box.textContent = comment;
                    box.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: comment }));
                  }
                  await new Promise((resolve) => setTimeout(resolve, 500));
                  const postButtons = Array.from(document.querySelectorAll('button, [role="button"]'));
                  const submit = postButtons.find((node) => {
                    const text = String(node.innerText || node.getAttribute('aria-label') || '').trim().toLowerCase();
                    return isVisible(node) && ['post', 'publicar', 'send', 'enviar'].includes(text) && !node.disabled;
                  });
                  if (!submit) {
                    return false;
                  }
                  submit.click();
                  return true;
                }
                """,
                comment,
            )
            if not submitted:
                return {"status": "soft_skip", "message": "no se encontro un campo/boton de comentario disponible."}
            state.comments_done += 1
            await self._sleep_dynamic(random.uniform(1.5, 3.0))
            return {"status": "success", "message": "Comentario publicado desde la lista predefinida."}
        except Exception as error:
            return {"status": "hard_failure", "message": f"Error comentando: {error}"}

    async def _execute_behavior_idle(
        self,
        *,
        config: Any,
        **_: Any,
    ) -> Dict[str, str]:
        seconds = random.uniform(
            float(config.min_seconds_between_actions),
            float(max(config.max_seconds_between_actions, config.min_seconds_between_actions + 1)),
        )
        await self._sleep_dynamic(seconds)
        return {"status": "success", "message": f"Pausa irregular de {int(seconds)}s."}

    async def _attempt_like(self, page: Any) -> Dict[str, str]:
        try:
            clicked = await page.evaluate(
                """
                () => {
                  const labels = ['Like', 'Me gusta'];
                  const isVisible = (node) => {
                    const rect = node.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                  };
                  for (const label of labels) {
                    const button = document.querySelector(`button[aria-label="${label}"]`)
                      || document.querySelector(`svg[aria-label="${label}"]`)?.closest('button');
                    if (button && isVisible(button)) {
                      button.click();
                      return true;
                    }
                  }
                  return false;
                }
                """
            )
        except Exception as error:
            return {
                "status": "hard_failure",
                "message": f"Error al intentar dar like: {error}",
            }

        if clicked:
            await asyncio.sleep(random.uniform(0.8, 1.4))
            return {"status": "success", "message": "Like realizado."}

        return {
            "status": "soft_skip",
            "message": "No se encontro un boton de like visible.",
        }

    async def _find_visible_profile_candidate(
        self,
        page: Any,
        *,
        excluded_usernames: Optional[set[str]] = None,
    ) -> Optional[Dict[str, str]]:
        excluded = sorted(
            database.normalize_username(username)
            for username in (excluded_usernames or set())
            if database.normalize_username(username)
        )
        try:
            return await page.evaluate(
                """
                (excludedUsernames) => {
                  const reserved = new Set([
                    'accounts',
                    'about',
                    'api',
                    'blog',
                    'challenge',
                    'developer',
                    'directory',
                    'direct',
                    'explore',
                    'graphql',
                    'help',
                    'legal',
                    'p',
                    'popular',
                    'privacy',
                    'reel',
                    'reels',
                    'session',
                    'stories',
                    'terms'
                  ]);
                  const excluded = new Set((excludedUsernames || []).map((value) => String(value).toLowerCase()));
                  const isVisible = (node) => {
                    const rect = node.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                  };
                  const unique = new Map();
                  for (const anchor of document.querySelectorAll('a[href^="/"]')) {
                    const href = String(anchor.getAttribute('href') || '').trim();
                    if (!href || href.startsWith('/p/') || href.startsWith('/reel/') || href.startsWith('/explore')) {
                      continue;
                    }
                    const parts = href.split('/').filter(Boolean);
                    if (parts.length !== 1) {
                      continue;
                    }
                    const username = parts[0].replace(/^@+/, '');
                    const normalized = username.toLowerCase();
                    if (
                      !username ||
                      reserved.has(normalized) ||
                      excluded.has(normalized) ||
                      normalized.includes('.') && normalized.endsWith('.com') ||
                      !isVisible(anchor)
                    ) {
                      continue;
                    }
                    unique.set(username, {
                      username,
                      href: `https://www.instagram.com/${username}/`
                    });
                  }
                  const candidates = Array.from(unique.values());
                  if (!candidates.length) {
                    return null;
                  }
                  return candidates[Math.floor(Math.random() * candidates.length)];
                }
                """,
                excluded,
            )
        except Exception:
            return None

    async def _attempt_follow_current_profile(self, page: Any, username: str) -> Dict[str, str]:
        if not username:
            return {
                "status": "soft_skip",
                "message": "No hay perfil abierto para follow.",
            }

        try:
            clicked = await page.evaluate(
                """
                () => {
                  const followLabels = new Set(['follow', 'seguir']);
                  const blockedLabels = new Set(['following', 'siguiendo', 'requested', 'solicitado']);
                  const isVisible = (node) => {
                    const rect = node.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                  };
                  for (const node of document.querySelectorAll('button, [role="button"]')) {
                    const text = String(node.innerText || node.getAttribute('aria-label') || '').trim().toLowerCase();
                    if (!text || !isVisible(node) || blockedLabels.has(text)) {
                      continue;
                    }
                    if (followLabels.has(text)) {
                      node.click();
                      return true;
                    }
                  }
                  return false;
                }
                """
            )
            await asyncio.sleep(random.uniform(1.0, 1.8))
        except Exception as error:
            return {
                "status": "hard_failure",
                "message": f"Error al seguir @{username}: {error}",
            }

        if clicked:
            return {
                "status": "success",
                "message": f"Follow realizado a @{username}.",
            }

        return {
            "status": "soft_skip",
            "message": f"No se encontro un boton Follow visible en @{username}.",
        }

    async def _attempt_follow(self, page: Any, surface_url: str) -> Dict[str, str]:
        try:
            candidate = await self._find_visible_profile_candidate(page)
        except Exception as error:
            return {
                "status": "hard_failure",
                "message": f"Error al buscar un perfil para follow: {error}",
            }

        if not candidate or not str(candidate.get("href") or "").strip():
            return {
                "status": "soft_skip",
                "message": "No se encontro un perfil visible para follow.",
            }

        try:
            await page.goto(candidate["href"], wait_until="domcontentloaded", timeout=90000)
            await self._dismiss_common_prompts(page)
            clicked = await page.evaluate(
                """
                () => {
                  const followLabels = new Set(['follow', 'seguir']);
                  const blockedLabels = new Set(['following', 'siguiendo', 'requested', 'solicitado']);
                  const isVisible = (node) => {
                    const rect = node.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                  };
                  for (const node of document.querySelectorAll('button, [role="button"]')) {
                    const text = String(node.innerText || node.getAttribute('aria-label') || '').trim().toLowerCase();
                    if (!text || !isVisible(node) || blockedLabels.has(text)) {
                      continue;
                    }
                    if (followLabels.has(text)) {
                      node.click();
                      return true;
                    }
                  }
                  return false;
                }
                """
            )
            await asyncio.sleep(random.uniform(1.0, 1.8))
        except Exception as error:
            return {
                "status": "hard_failure",
                "message": f"Error al seguir un perfil: {error}",
            }
        finally:
            try:
                await page.goto(surface_url, wait_until="domcontentloaded", timeout=90000)
                await self._dismiss_common_prompts(page)
            except Exception:
                pass

        if clicked:
            return {
                "status": "success",
                "message": f"Follow realizado a @{candidate['username']}.",
            }

        return {
            "status": "soft_skip",
            "message": f"No se encontro un boton Follow visible en @{candidate['username']}.",
        }

    async def _skip_account(
        self,
        account_id: str,
        username: str,
        reason: str,
        *,
        run_id: str,
    ) -> None:
        await self._update_account_state(
            account_id,
            status="skipped",
            finished_at=_utc_now(),
            last_error=reason,
        )
        await self._increment_summary(accounts_completed=1, skipped_accounts=1)
        await self._log_event(
            message=f"Cuenta @{username} omitida: {reason}",
            event_type="account_skipped",
            account_id=int(account_id),
            account_username=username,
            run_id=run_id,
            level="warning",
        )
        self._active_usernames.discard(database.normalize_username(username))
        await self._set_current_account(None, "", "")

    async def _finish(self, status: str, *, last_error: str = "") -> None:
        async with self._state_lock:
            self._state["status"] = status
            self._state["finished_at"] = _utc_now()
            self._state["current_account_id"] = None
            self._state["current_account_username"] = ""
            self._state["current_surface"] = ""
            self._state["last_error"] = last_error

    async def _set_status(self, status: str) -> None:
        async with self._state_lock:
            self._state["status"] = status

    async def _set_current_account(
        self,
        account_id: Optional[Any],
        username: str,
        surface_name: str,
    ) -> None:
        async with self._state_lock:
            self._state["current_account_id"] = None if account_id is None else str(account_id)
            self._state["current_account_username"] = username
            self._state["current_surface"] = surface_name

    async def _get_state_accounts(self) -> List[Dict[str, Any]]:
        async with self._state_lock:
            return deepcopy(self._state["accounts"])

    async def _update_account_state(self, account_id: Any, **changes: Any) -> None:
        normalized_account_id = str(account_id)
        async with self._state_lock:
            for entry in self._state["accounts"]:
                if str(entry["account_id"]) != normalized_account_id:
                    continue
                for key, value in changes.items():
                    if value is not None:
                        entry[key] = value
                return

    async def _increment_summary(self, **values: int) -> None:
        async with self._state_lock:
            summary = self._state["summary"]
            for key, amount in values.items():
                summary[key] = max(0, int(summary.get(key) or 0) + int(amount or 0))

    async def _log_event(
        self,
        *,
        message: str,
        event_type: str,
        level: str = "info",
        account_id: Optional[int] = None,
        account_username: str = "",
        run_id: str = "",
    ) -> None:
        await database.add_warmup_activity_event(
            run_id=run_id or self._state.get("run_id") or None,
            level=level,
            event_type=event_type,
            account_id=account_id,
            account_username=account_username,
            message=message,
        )
