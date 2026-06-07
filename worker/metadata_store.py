"""
Local account/proxy metadata store.

SQLite is the only source of truth for account, proxy, login, and runtime
metadata. This module keeps the historical metadata_store API as a small local
facade so callers do not need to know about the database layer directly.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Set

from . import database, session_manager


LocalDataError = database.LocalDataError
LocalValidationError = database.LocalValidationError
LocalNotFoundError = database.LocalNotFoundError
LocalConflictError = database.LocalConflictError

_AGENT_DEVICE_ID: Optional[str] = None
_AGENT_VERSION: str = ""


def _stringify(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _is_local_numeric_id(value: Any) -> bool:
    try:
        return str(int(str(value).strip())) == str(value).strip()
    except (TypeError, ValueError):
        return False


def set_agent_device_context(device_id: Optional[str], agent_version: str = "") -> None:
    global _AGENT_DEVICE_ID, _AGENT_VERSION
    _AGENT_DEVICE_ID = _stringify(device_id) or None
    _AGENT_VERSION = _stringify(agent_version)


def get_agent_device_context() -> Dict[str, str]:
    return {
        "agent_device_id": _AGENT_DEVICE_ID or "",
        "agent_version": _AGENT_VERSION,
    }


def reset_client_scope_cache() -> None:
    return None


async def ensure_agent_device(device_payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    set_agent_device_context(None, _stringify(device_payload.get("agent_version")))
    return {"id": None, **device_payload}


async def _resolve_local_cache_account_id(account_id: Any) -> int:
    if not _is_local_numeric_id(account_id):
        raise LocalNotFoundError("That local account no longer exists.")
    return int(str(account_id).strip())


async def _resolve_local_cache_proxy_id(proxy_id: Any) -> int:
    if not _is_local_numeric_id(proxy_id):
        raise LocalNotFoundError("That local proxy no longer exists.")
    return int(str(proxy_id).strip())


async def _resolve_fallback_local_account_ids(
    account_ids: Optional[Sequence[Any]],
) -> Optional[List[int]]:
    if account_ids is None:
        return None
    resolved: List[int] = []
    seen: Set[int] = set()
    for account_id in account_ids:
        normalized_id = await _resolve_local_cache_account_id(account_id)
        if normalized_id in seen:
            continue
        seen.add(normalized_id)
        resolved.append(normalized_id)
    return resolved


async def list_local_accounts(
    account_ids: Optional[List[Any]] = None,
    *,
    include_inactive: bool = True,
) -> List[Dict[str, Any]]:
    del include_inactive
    return await database.list_local_accounts(await _resolve_fallback_local_account_ids(account_ids))


async def list_local_cache_accounts(
    account_ids: Optional[Sequence[Any]] = None,
    *,
    include_inactive: bool = True,
) -> List[Dict[str, Any]]:
    del include_inactive
    return await database.list_local_accounts(await _resolve_fallback_local_account_ids(account_ids))


async def list_local_account_statuses(account_ids: Optional[List[Any]] = None) -> List[Dict[str, Any]]:
    return await database.list_local_account_statuses(await _resolve_fallback_local_account_ids(account_ids))


async def list_local_account_ids() -> List[Any]:
    return await database.list_local_account_ids()


async def get_local_account_runtime(account_id: Any) -> Dict[str, Any]:
    return await database.get_local_account_runtime(await _resolve_local_cache_account_id(account_id))


async def get_local_account_runtime_by_username(username: str) -> Dict[str, Any]:
    return await database.get_local_account_runtime_by_username(username)


async def get_cached_local_account_runtime(account_id: Any) -> Dict[str, Any]:
    return await get_local_account_runtime(account_id)


async def get_local_account_record(account_id: Any) -> Dict[str, Any]:
    return await database.get_local_account_record(await _resolve_local_cache_account_id(account_id))


async def get_local_account_record_by_username(username: str) -> Dict[str, Any]:
    return await database.get_local_account_record_by_username(username)


async def list_local_proxies(proxy_ids: Optional[List[Any]] = None) -> List[Dict[str, Any]]:
    proxies = await database.list_local_proxies()
    if proxy_ids is None:
        return proxies
    requested_ids = {str(await _resolve_local_cache_proxy_id(proxy_id)) for proxy_id in proxy_ids}
    return [proxy for proxy in proxies if str(proxy.get("id")) in requested_ids]


async def create_local_account(values: Dict[str, Any]) -> Dict[str, Any]:
    return await database.create_local_account(values)


async def update_local_account(account_id: Any, values: Dict[str, Any]) -> Dict[str, Any]:
    return await database.update_local_account(await _resolve_local_cache_account_id(account_id), values)


async def update_local_account_username(account_id: Any, username: str) -> Dict[str, Any]:
    local_id = await _resolve_local_cache_account_id(account_id)
    account = await database.get_local_account_record(local_id)
    profile_path = _stringify(account.get("browser_profile_path")) or str(
        database.PROFILES_DIR
        / database.resolve_account_storage_key(
            account.get("profile_key") or "",
            account.get("normalized_username") or account.get("instagram_username") or "",
        )
    )
    profile_state = session_manager._inspect_profile_runtime_state(profile_path)
    if profile_state.profile_locked or profile_state.browser_process_active:
        raise LocalConflictError(
            "profile_in_use",
            "Chrome profile is still in use. Close it before renaming the account profile.",
            details={"profile_path": profile_path},
        )
    return await database.update_local_account_username(local_id, username)


async def delete_local_account(account_id: Any) -> None:
    await database.hard_delete_local_account_complete(await _resolve_local_cache_account_id(account_id))
    await database.cleanup_orphan_owned_proxies()


async def create_local_proxy(values: Dict[str, Any]) -> Dict[str, Any]:
    return await database.create_local_proxy(values)


async def update_local_proxy(proxy_id: Any, values: Dict[str, Any]) -> Dict[str, Any]:
    return await database.update_local_proxy(await _resolve_local_cache_proxy_id(proxy_id), values)


async def delete_local_proxy(proxy_id: Any) -> None:
    await database.delete_local_proxy(await _resolve_local_cache_proxy_id(proxy_id))


async def import_local_accounts(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    return await database.import_local_accounts(rows)


async def import_local_proxies(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    return await database.import_local_proxies(rows)


async def set_local_account_execution_state(
    account_id: Any,
    *,
    login_status: Optional[str] = None,
    status_detail: Optional[str] = None,
    login_job_state: Optional[str] = None,
    touch_login_attempt: bool = False,
    touch_login_result: bool = False,
    event_type: str = "execution_state_changed",
) -> Dict[str, Any]:
    return await database.set_local_account_execution_state(
        await _resolve_local_cache_account_id(account_id),
        login_status=login_status,
        status_detail=status_detail,
        login_job_state=login_job_state,
        touch_login_attempt=touch_login_attempt,
        touch_login_result=touch_login_result,
        event_type=event_type,
    )


async def mark_local_account_login_running(
    account_id: Any,
    status_detail: str = "opening browser",
) -> Dict[str, Any]:
    return await set_local_account_execution_state(
        account_id,
        login_job_state="running",
        status_detail=status_detail,
        touch_login_attempt=True,
        event_type="login_started",
    )


async def record_account_dm_success(
    account_id: Any,
    *,
    status_detail: str = "dm delivered",
    strategy: str = "",
    failure_class: str = "",
    evidence_source: str = "",
    current_url: str = "",
    lead_username: str = "",
) -> Dict[str, Any]:
    return await database.record_account_dm_success(
        await _resolve_local_cache_account_id(account_id),
        status_detail=status_detail,
        strategy=strategy,
        failure_class=failure_class,
        evidence_source=evidence_source,
        current_url=current_url,
        lead_username=lead_username,
    )


async def record_account_dm_failure(
    account_id: Any,
    *,
    failure_type: str = "normal_failure",
    status_detail: str = "",
    strategy: str = "",
    failure_class: str = "",
    evidence_source: str = "",
    current_url: str = "",
    lead_username: str = "",
) -> Dict[str, Any]:
    return await database.record_account_dm_failure(
        await _resolve_local_cache_account_id(account_id),
        failure_type=failure_type,
        status_detail=status_detail,
        strategy=strategy,
        failure_class=failure_class,
        evidence_source=evidence_source,
        current_url=current_url,
        lead_username=lead_username,
    )


async def record_account_dm_ambiguous_strike(
    account_id: Any,
    *,
    strike_type: str = "dm_thread_technical_error",
    status_detail: str = "",
    strategy: str = "",
    failure_class: str = "",
    evidence_source: str = "",
    current_url: str = "",
    lead_username: str = "",
    threshold: int = database.ACCOUNT_AMBIGUOUS_DM_STRIKE_THRESHOLD,
    window_minutes: int = database.ACCOUNT_AMBIGUOUS_DM_STRIKE_WINDOW_MINUTES,
) -> Dict[str, Any]:
    return await database.record_account_dm_ambiguous_strike(
        await _resolve_local_cache_account_id(account_id),
        strike_type=strike_type,
        status_detail=status_detail,
        strategy=strategy,
        failure_class=failure_class,
        evidence_source=evidence_source,
        current_url=current_url,
        lead_username=lead_username,
        threshold=threshold,
        window_minutes=window_minutes,
    )


async def mark_account_challenged(
    account_id: Any,
    *,
    challenge_type: str = "challenge",
    status_detail: str = "",
    cooldown_hours: int = database.ACCOUNT_CHALLENGE_COOLDOWN_HOURS,
    strategy: str = "",
    failure_class: str = "",
    evidence_source: str = "",
    current_url: str = "",
    lead_username: str = "",
) -> Dict[str, Any]:
    return await database.mark_account_challenged(
        await _resolve_local_cache_account_id(account_id),
        challenge_type=challenge_type,
        status_detail=status_detail,
        cooldown_hours=cooldown_hours,
        strategy=strategy,
        failure_class=failure_class,
        evidence_source=evidence_source,
        current_url=current_url,
        lead_username=lead_username,
    )


async def mark_account_restricted(
    account_id: Any,
    *,
    restriction_type: str,
    status_detail: str = "",
    strategy: str = "",
    failure_class: str = "",
    evidence_source: str = "",
    current_url: str = "",
    lead_username: str = "",
) -> Dict[str, Any]:
    return await database.mark_account_restricted(
        await _resolve_local_cache_account_id(account_id),
        restriction_type=restriction_type,
        status_detail=status_detail,
        strategy=strategy,
        failure_class=failure_class,
        evidence_source=evidence_source,
        current_url=current_url,
        lead_username=lead_username,
    )


async def queue_local_account_login(account_id: Any) -> Dict[str, Any]:
    return await database.queue_local_account_login(await _resolve_local_cache_account_id(account_id))


async def queue_local_account_logins(account_ids: List[Any]) -> List[Dict[str, Any]]:
    queued_accounts: List[Dict[str, Any]] = []
    seen_ids: Set[int] = set()
    for account_id in account_ids:
        normalized_id = await _resolve_local_cache_account_id(account_id)
        if normalized_id in seen_ids:
            continue
        seen_ids.add(normalized_id)
        queued_accounts.append(await database.queue_local_account_login(normalized_id))
    return queued_accounts


async def save_local_account_login_result(account_id: Any, result: Dict[str, Any]) -> Dict[str, Any]:
    return await database.save_local_account_login_result(
        await _resolve_local_cache_account_id(account_id),
        result,
    )
