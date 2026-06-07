"""
Local account execution coordinator.

The web app talks to the agent, the agent talks to this runtime, and this
runtime delegates browser execution to the Playwright helpers in
`worker.session_manager`.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, Optional

from . import metadata_store as metadata, session_manager


class LocalExecutionError(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class LocalAccountRuntime:
    def __init__(self) -> None:
        self._login_queue: asyncio.Queue[str] = asyncio.Queue()
        self._processor_task: Optional[asyncio.Task] = None
        self._queued_ids: set[str] = set()
        self._running_ids: set[str] = set()
        self._deleting_ids: set[str] = set()
        self._account_locks: dict[str, asyncio.Lock] = {}
        self._open_handles: dict[str, session_manager.OpenBrowserHandle] = {}

    async def start(self) -> None:
        if self._processor_task and not self._processor_task.done():
            return
        self._processor_task = asyncio.create_task(self._process_login_queue())

    async def shutdown(self) -> None:
        if self._processor_task and not self._processor_task.done():
            self._processor_task.cancel()
            await asyncio.gather(self._processor_task, return_exceptions=True)

        open_ids = list(self._open_handles.keys())
        for account_id in open_ids:
            await self._close_open_handle(account_id)

    async def queue_accounts_for_login(self, account_ids: list[Any]) -> Dict[str, Any]:
        if not account_ids:
            raise LocalExecutionError("Select at least one account before starting login.")

        await self.start()
        normalized_account_ids = await self._normalize_unique_account_ids(account_ids)
        queueable_ids = [
            account_id for account_id in normalized_account_ids if account_id not in self._deleting_ids
        ]
        queued_accounts = await metadata.queue_local_account_logins(queueable_ids)

        requested_count = 0
        for account in queued_accounts:
            enqueued = await self._enqueue_login(self._runtime_state_key_from_account(account))
            if enqueued:
                requested_count += 1

        return {
            "requested_count": requested_count,
            "accounts": queued_accounts,
            "message": f"Queued {requested_count} account(s) for local login.",
        }

    async def queue_all_accounts_for_login(self) -> Dict[str, Any]:
        account_ids = await metadata.list_local_account_ids()
        if not account_ids:
            raise LocalExecutionError("No local accounts are available to log in.")
        return await self.queue_accounts_for_login(account_ids)

    async def refresh_accounts_runtime_metadata(self, account_ids: list[Any]) -> Dict[str, Any]:
        if not account_ids:
            raise LocalExecutionError("Select at least one account before refreshing runtime metadata.")

        refreshed_accounts = []
        requested_count = 0
        seen_ids: set[str] = set()
        for account_id in account_ids:
            normalized_account_id = await self._normalize_runtime_account_id(account_id)
            if normalized_account_id in seen_ids:
                continue
            seen_ids.add(normalized_account_id)
            refreshed_accounts.append(await self.refresh_account_runtime_metadata(normalized_account_id))
            requested_count += 1

        return {
            "requested_count": requested_count,
            "accounts": refreshed_accounts,
            "message": f"Refreshed runtime metadata for {requested_count} account(s).",
        }

    async def refresh_all_accounts_runtime_metadata(self) -> Dict[str, Any]:
        account_ids = await metadata.list_local_account_ids()
        if not account_ids:
            raise LocalExecutionError("No local accounts are available for runtime metadata refresh.")
        return await self.refresh_accounts_runtime_metadata(account_ids)

    async def check_accounts_readiness(self, account_ids: list[Any]) -> Dict[str, Any]:
        if not account_ids:
            raise LocalExecutionError("Select at least one account before checking readiness.")

        result = await self.refresh_accounts_runtime_metadata(account_ids)
        return {
            **result,
            "message": f"Checked readiness for {result['requested_count']} account(s).",
        }

    async def check_all_accounts_readiness(self) -> Dict[str, Any]:
        account_ids = await metadata.list_local_account_ids()
        if not account_ids:
            raise LocalExecutionError("No local accounts are available for readiness checks.")
        return await self.check_accounts_readiness(account_ids)

    async def refresh_account_runtime_metadata(self, account_id: Any) -> Dict[str, Any]:
        normalized_account_id = await self._normalize_runtime_account_id(account_id)
        await self.start()
        account_lock = self._get_account_lock(normalized_account_id)

        async with account_lock:
            if normalized_account_id in self._queued_ids or normalized_account_id in self._running_ids:
                raise LocalExecutionError(
                    "This account already has a local login job queued or running.",
                    status_code=409,
                )

            if normalized_account_id in self._open_handles:
                raise LocalExecutionError(
                    "Close the open browser for this account before refreshing runtime metadata.",
                    status_code=409,
                )

            await metadata.set_local_account_execution_state(
                normalized_account_id,
                login_job_state="running",
                status_detail="refreshing runtime metadata",
                event_type="runtime_snapshot_refresh_requested",
            )

            account = await metadata.get_local_account_runtime(normalized_account_id)
            result = await session_manager.refresh_local_account_runtime_metadata(
                account,
                progress=lambda detail: metadata.set_local_account_execution_state(
                    normalized_account_id,
                    login_job_state="running",
                    status_detail=detail,
                    event_type="runtime_snapshot_refresh_progress",
                ),
            )
            return await metadata.save_local_account_login_result(
                normalized_account_id,
                {
                    **result,
                    "touch_login_history": False,
                    "event_type": "runtime_snapshot_refreshed",
                },
            )

    async def open_account(self, account_id: Any) -> Dict[str, Any]:
        normalized_account_id = await self._normalize_runtime_account_id(account_id)
        await self.start()
        account_lock = self._get_account_lock(normalized_account_id)

        async with account_lock:
            if normalized_account_id in self._queued_ids or normalized_account_id in self._running_ids:
                raise LocalExecutionError(
                    "This account already has a local login job queued or running.",
                    status_code=409,
                )

            account = await metadata.get_local_account_runtime(normalized_account_id)
            if account["login_status"] != "connected":
                raise LocalExecutionError(
                    "Only connected accounts can be opened locally.",
                    status_code=409,
                )

            await metadata.set_local_account_execution_state(
                normalized_account_id,
                login_job_state="running",
                status_detail="opening account",
                event_type="open_account_requested",
            )

            existing_handle = self._open_handles.get(normalized_account_id)
            result = await session_manager.open_local_account_feed(account, existing_handle)
            if result.get("ok"):
                self._open_handles[normalized_account_id] = result["handle"]
                account_row = await metadata.save_local_account_login_result(
                    normalized_account_id,
                    {
                        **result,
                        "login_job_state": "idle",
                        "touch_login_history": False,
                        "event_type": "feed_opened",
                    },
                )
                return {
                    "opened": True,
                    "account": account_row,
                    "message": "feed opened",
                }

            if existing_handle:
                await self._close_open_handle(normalized_account_id)

            login_status = None
            if not session_manager.should_preserve_login_status(result):
                login_status = result.get("status", "disconnected")

            await metadata.set_local_account_execution_state(
                normalized_account_id,
                login_status=login_status,
                status_detail=result.get("status_detail", "account is not connected"),
                login_job_state="idle",
                event_type="open_account_failed",
            )
            raise LocalExecutionError(
                result.get("status_detail", "Unable to open the local account session."),
                status_code=409,
            )

    async def open_profile_and_scan_username(self, account_id: Any) -> Dict[str, Any]:
        normalized_account_id = await self._normalize_runtime_account_id(account_id)
        await self.start()
        account_lock = self._get_account_lock(normalized_account_id)

        async with account_lock:
            if normalized_account_id in self._queued_ids or normalized_account_id in self._running_ids:
                raise LocalExecutionError(
                    "This account already has a local login job queued or running.",
                    status_code=409,
                )

            account = await metadata.get_local_account_runtime(normalized_account_id)
            if account["login_status"] != "connected":
                raise LocalExecutionError(
                    "Only connected accounts can be opened locally.",
                    status_code=409,
                )

            await metadata.set_local_account_execution_state(
                normalized_account_id,
                login_job_state="running",
                status_detail="opening account for username scan",
                event_type="open_account_requested",
            )

            existing_handle = self._open_handles.get(normalized_account_id)
            result = await session_manager.open_local_account_and_scan_username(account, existing_handle)
            self._open_handles.pop(normalized_account_id, None)

            if result.get("ok"):
                account_row = await metadata.save_local_account_login_result(
                    normalized_account_id,
                    {
                        **result,
                        "login_job_state": "idle",
                        "touch_login_history": False,
                        "event_type": "username_scanned",
                    },
                )
                return {
                    "new_username": result.get("new_username") or "",
                    "account": account_row,
                    "message": "username scanned",
                }

            login_status = None
            if not session_manager.should_preserve_login_status(result):
                login_status = result.get("status", "disconnected")

            await metadata.set_local_account_execution_state(
                normalized_account_id,
                login_status=login_status,
                status_detail=result.get("status_detail", "Unable to scan the username."),
                login_job_state="idle",
                event_type="username_scan_failed",
            )
            raise LocalExecutionError(
                result.get("status_detail", "Unable to scan the username."),
                status_code=409,
            )

    async def get_status_snapshot(self, account_ids: Optional[list[Any]] = None) -> Dict[str, Any]:
        accounts = await metadata.list_local_account_statuses(account_ids)
        return {
            "accounts": accounts,
            "runtime": {
                "queued_count": len(self._queued_ids),
                "running_count": len(self._running_ids),
                "open_browser_count": len(self._open_handles),
            },
        }

    async def prepare_account_for_deletion(
        self,
        account_id: Any,
        *,
        lock_already_held: bool = False,
    ) -> None:
        normalized_account_id = await self._normalize_runtime_account_id(account_id)
        if lock_already_held:
            await self._prepare_account_for_deletion_locked(normalized_account_id)
            return

        account_lock = self._get_account_lock(normalized_account_id)
        async with account_lock:
            await self._prepare_account_for_deletion_locked(normalized_account_id)

    def finish_account_deletion(self, account_id: Any) -> None:
        self._deleting_ids.discard(str(account_id))

    def get_account_lock(self, account_id: Any) -> asyncio.Lock:
        return self._get_account_lock(account_id)

    def is_account_busy(self, account_id: Any) -> bool:
        normalized_account_id = str(account_id)
        return (
            normalized_account_id in self._queued_ids
            or normalized_account_id in self._running_ids
            or normalized_account_id in self._deleting_ids
            or normalized_account_id in self._open_handles
        )

    async def _enqueue_login(self, account_id: Any) -> bool:
        normalized_account_id = str(account_id)
        if (
            normalized_account_id in self._queued_ids
            or normalized_account_id in self._running_ids
            or normalized_account_id in self._deleting_ids
        ):
            return False
        self._queued_ids.add(normalized_account_id)
        await self._login_queue.put(normalized_account_id)
        return True

    async def _process_login_queue(self) -> None:
        while True:
            account_id = await self._login_queue.get()

            try:
                await self._run_login_job(account_id)
            finally:
                self._login_queue.task_done()

    async def _run_login_job(self, account_id: str) -> None:
        account_lock = self._get_account_lock(account_id)

        async with account_lock:
            if account_id in self._deleting_ids or account_id not in self._queued_ids:
                self._queued_ids.discard(account_id)
                return

            self._queued_ids.discard(account_id)
            self._running_ids.add(account_id)
            try:
                await self._close_open_handle(account_id)
                await metadata.mark_local_account_login_running(account_id, "opening browser")
                account = await metadata.get_local_account_runtime(account_id)
                result = await session_manager.login_local_account(
                    account,
                    progress=lambda detail: metadata.set_local_account_execution_state(
                        account_id,
                        login_job_state="running",
                        status_detail=detail,
                        event_type="login_progress",
                    ),
                )
                await metadata.save_local_account_login_result(account_id, result)
            except metadata.LocalNotFoundError:
                return
            except Exception as error:
                await metadata.save_local_account_login_result(
                    account_id,
                    {
                        "status": "disconnected",
                        "login_job_state": "idle",
                        "error_code": "local_runtime_error",
                        "preserve_login_status": True,
                        "status_detail": f"local runtime error: {error}",
                    },
                )
            finally:
                self._running_ids.discard(account_id)

    async def _close_open_handle(self, account_id: str) -> None:
        handle = self._open_handles.pop(account_id, None)
        if handle is None:
            return
        await session_manager.close_open_browser(handle)

    def _get_account_lock(self, account_id: Any) -> asyncio.Lock:
        normalized_account_id = str(account_id)
        lock = self._account_locks.get(normalized_account_id)
        if lock is None:
            lock = asyncio.Lock()
            self._account_locks[normalized_account_id] = lock
        return lock

    async def _normalize_runtime_account_id(self, account_id: Any) -> str:
        return str(await metadata._resolve_local_cache_account_id(account_id))

    async def _normalize_unique_account_ids(self, account_ids: list[Any]) -> list[str]:
        normalized_ids: list[str] = []
        seen_ids: set[str] = set()

        for account_id in account_ids:
            normalized_account_id = await self._normalize_runtime_account_id(account_id)
            if normalized_account_id in seen_ids:
                continue
            seen_ids.add(normalized_account_id)
            normalized_ids.append(normalized_account_id)

        return normalized_ids

    def _runtime_state_key_from_account(self, account: Dict[str, Any]) -> str:
        local_account_id = account.get("local_account_id")
        if local_account_id not in (None, ""):
            return str(local_account_id)
        return str(account["id"])

    async def _prepare_account_for_deletion_locked(self, account_id: str) -> None:
        self._deleting_ids.add(account_id)
        if account_id in self._queued_ids:
            self._queued_ids.discard(account_id)
            await metadata.set_local_account_execution_state(
                account_id,
                login_job_state="idle",
                status_detail="account deletion requested from the web panel",
                event_type="account_deletion_requested",
            )
        handle = self._open_handles.pop(account_id, None)
        if handle is not None:
            await session_manager._close_open_browser_safely(handle, account_id=account_id)
