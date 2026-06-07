"""
API local del agente de Insta CLI Outbound.

Este proceso corre en la máquina del usuario, mantiene la base SQLite local y
expone una API HTTP solo para localhost. Las credenciales sensibles permanecen
siempre en la máquina del cliente.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import platform
import signal
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Union
from uuid import UUID, uuid4

logging.getLogger("asyncio").setLevel(logging.CRITICAL)
logging.getLogger("uvicorn.error").addFilter(
    lambda record: "ConnectionResetError" not in str(record.getMessage())
    and "ProactorBasePipeTransport" not in str(record.getMessage())
)

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field


ROOT_DIR = Path(__file__).resolve().parents[1]
BASE_DIR = Path(os.getenv("INSTA_CLI_BASE") or ROOT_DIR).resolve()
AGENT_ENV_FILE = Path(
    os.getenv("INSTA_CLI_AGENT_ENV_FILE") or (ROOT_DIR / "agent" / ".env")
).resolve()
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from worker import cleanup, database, metadata_store as metadata, session_manager  # noqa: E402
from worker.account_runtime import LocalAccountRuntime, LocalExecutionError  # noqa: E402
from worker.campaign_runner import CampaignRunner, get_campaign_state_snapshot  # noqa: E402
from worker.warmup import WarmupRunner  # noqa: E402


logger = logging.getLogger(__name__)
AGENT_API_VERSION = "0.2.0"
DEFAULT_VERCEL_ORIGIN_REGEX = r"^https://(?:[A-Za-z0-9-]+\.)*vercel\.app$"
PROFILE_BUSY_DETAIL_HINTS = (
    "chrome profile is still in use",
    "chrome is still running with this persistent profile",
    "browser is still closing",
)
TARGET_CLOSED_DETAIL_HINTS = (
    "target page, context or browser has been closed",
    "targetclosederror",
)


def _resolve_allowed_origins() -> List[str]:
    configured = [
        value.strip()
        for value in (os.getenv("LOCAL_AGENT_ALLOWED_ORIGINS") or "").split(",")
        if value.strip()
    ]
    defaults = [
        value.strip()
        for value in (
            os.getenv("PANEL_ORIGIN") or "",
            os.getenv("PANEL_URL") or "",
            "https://insta-cli-outbound.vercel.app",
            "http://127.0.0.1:3000",
            "http://localhost:3000",
            "https://localhost:3000",
        )
        if value.strip()
    ]
    seen = set()
    allowed: List[str] = []
    for origin in [*defaults, *configured]:
        if origin not in seen:
            seen.add(origin)
            allowed.append(origin)
    return allowed


def _resolve_allowed_origin_regex() -> str:
    configured = str(os.getenv("LOCAL_AGENT_ALLOWED_ORIGIN_REGEX") or "").strip()
    if configured:
        return configured
    return DEFAULT_VERCEL_ORIGIN_REGEX


def _append_vary_header(headers: Any, value: str) -> None:
    existing = str(headers.get("Vary") or "").strip()
    if not existing:
        headers["Vary"] = value
        return

    values = [item.strip() for item in existing.split(",") if item.strip()]
    if value not in values:
        values.append(value)
        headers["Vary"] = ", ".join(values)


def _request_needs_private_network_header(request) -> bool:
    return (
        str(request.headers.get("origin") or "").strip() != ""
        and str(request.headers.get("access-control-request-private-network") or "").strip().lower()
        == "true"
    )


app = FastAPI(title="Insta CLI Outbound Local Agent", version=AGENT_API_VERSION)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_resolve_allowed_origins(),
    allow_origin_regex=_resolve_allowed_origin_regex(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def _allow_private_network_access(request, call_next):
    response = await call_next(request)
    if _request_needs_private_network_header(request):
        response.headers["Access-Control-Allow-Private-Network"] = "true"
        _append_vary_header(response.headers, "Access-Control-Request-Private-Network")
    return response

runner: Optional[CampaignRunner] = None
account_runtime: Optional[LocalAccountRuntime] = None
warmup_runner: Optional[WarmupRunner] = None
purge_task: Optional[asyncio.Task] = None
startup_task: Optional[asyncio.Task] = None
open_request_lock = asyncio.Lock()
open_request_ids: set[str] = set()
STARTUP_STATE: Dict[str, Any] = {
    "phase": "starting",
    "ready": False,
    "started_at": None,
    "completed_at": None,
    "last_error": "",
}


class ProxyPayload(BaseModel):
    host: str
    port: int
    username: str = ""
    password: str = ""
    protocol: str = "http"

    model_config = {
        "extra": "ignore",
    }


class AccountPayload(BaseModel):
    instagram_username: str = Field(alias="username")
    password: str = ""
    secret_totp: str = ""
    assigned_proxy_id: Optional[Union[str, int]] = None
    proxy: Optional[ProxyPayload] = None
    is_active: Optional[bool] = Field(default=None, alias="isActive")

    model_config = {
        "populate_by_name": True,
        "extra": "ignore",
    }


class AccountImportRow(BaseModel):
    row_number: Optional[int] = Field(default=None, alias="rowNumber")
    instagram_username: Optional[str] = Field(default=None, alias="username")
    password: str = ""
    secret_totp: str = Field(default="", alias="secretTotp")
    host: str = ""
    port: Optional[int] = None
    proxy_username: str = ""
    proxy_password: str = ""
    protocol: str = "http"

    model_config = {
        "populate_by_name": True,
        "extra": "ignore",
    }


class ProxyImportRow(BaseModel):
    row_number: Optional[int] = Field(default=None, alias="rowNumber")
    host: str = ""
    port: Optional[int] = None
    username: str = ""
    password: str = ""
    protocol: str = "http"

    model_config = {
        "populate_by_name": True,
        "extra": "ignore",
    }


class AccountImportPayload(BaseModel):
    rows: List[AccountImportRow]


class ProxyImportPayload(BaseModel):
    rows: List[ProxyImportRow]


class StartCampaignPayload(BaseModel):
    accounts: Optional[List[str]] = None
    owner_id: Optional[str] = Field(default=None, alias="ownerId")

    model_config = {
        "populate_by_name": True,
        "extra": "ignore",
    }


class AccountSelectionPayload(BaseModel):
    account_ids: List[str] = Field(default_factory=list, alias="accountIds")

    model_config = {
        "populate_by_name": True,
        "extra": "ignore",
    }


class UsernamePayload(BaseModel):
    username: str


class UpdateUsernamePayload(BaseModel):
    old_username: str
    new_username: str


class SetupOwnerPayload(BaseModel):
    owner_id: str
    email: Optional[str] = None


class LeadPayload(BaseModel):
    username: str
    status: str = "libre"
    source: str = "manual"


class LeadImportPayload(BaseModel):
    usernames: List[str] = Field(default_factory=list)
    status: str = "libre"


class LeadDeletePayload(BaseModel):
    ids: List[str] = Field(default_factory=list)
    status: str = "all"


class MessageVariantPayload(BaseModel):
    title: str
    body: str


class WorkspaceSettingsPayload(BaseModel):
    messages_per_account: int = Field(alias="messagesPerAccount")
    min_delay_seconds: int = Field(alias="minDelaySeconds")
    max_delay_seconds: int = Field(alias="maxDelaySeconds")
    max_failures: int = Field(alias="maxFailures")
    simultaneous_workers: int = Field(alias="simultaneousWorkers")
    accounts_per_worker: int = Field(alias="accountsPerWorker")

    model_config = {
        "populate_by_name": True,
    }


class WarmupConfigPayload(BaseModel):
    account_ids: List[str] = Field(default_factory=list, alias="accountIds")
    duration_minutes: int = Field(alias="durationMinutes")
    likes_per_account: int = Field(alias="likesPerAccount")
    follows_per_account: int = Field(alias="followsPerAccount")
    failure_threshold: int = Field(alias="failureThreshold")
    behavior_engine: Dict[str, Any] = Field(default_factory=dict, alias="behaviorEngine")

    model_config = {
        "populate_by_name": True,
        "extra": "ignore",
    }


def _handle_storage_error(error: Exception) -> HTTPException:
    if isinstance(error, HTTPException):
        return error
    if isinstance(error, metadata.LocalNotFoundError):
        return HTTPException(status_code=404, detail=str(error))
    if isinstance(error, metadata.LocalConflictError):
        return HTTPException(status_code=409, detail=error.message)
    if isinstance(error, metadata.LocalValidationError):
        return HTTPException(status_code=400, detail=str(error))
    if isinstance(error, LocalExecutionError):
        return HTTPException(status_code=error.status_code, detail=error.message)
    return HTTPException(status_code=500, detail="Local agent request failed.")


def _normalize_result_keys(payload: Dict[str, Any]) -> Dict[str, Any]:
    if "skipped" in payload:
        payload["skipped"] = [
            {
                "row_number": item.get("row_number"),
                "rowNumber": item.get("row_number"),
                "row": item.get("row"),
                "error": item.get("error"),
                "assigned_to_account_id": item.get("assigned_to_account_id"),
                "reason": item.get("reason"),
            }
            for item in payload["skipped"]
        ]
    return payload


def _proxy_conflict_response(error: metadata.LocalConflictError) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": error.error, **error.details})


def _ensure_account_not_used_by_runner(account: Dict[str, Any]) -> None:
    normalized_username = database.normalize_username(
        account.get("normalized_username")
        or account.get("instagram_username")
        or account.get("username")
        or ""
    )
    if runner is not None and runner.is_account_running(normalized_username):
        raise HTTPException(status_code=409, detail="This account has an active campaign.")
    if warmup_runner is not None and warmup_runner.is_account_running(normalized_username):
        raise HTTPException(status_code=409, detail="This account is currently assigned to warmup.")


def _normalize_account_selection(account_ids: List[str]) -> List[str]:
    normalized_ids: List[str] = []
    seen_ids: set[str] = set()

    for account_id in account_ids:
        normalized_account_id = str(account_id or "").strip()
        if not normalized_account_id or normalized_account_id in seen_ids:
            continue
        seen_ids.add(normalized_account_id)
        normalized_ids.append(normalized_account_id)

    return normalized_ids


def _validate_owner_uuid(value: str) -> str:
    normalized = str(value or "").strip()
    try:
        return str(UUID(normalized))
    except ValueError as error:
        raise HTTPException(status_code=400, detail="owner_id must be a valid UUID.") from error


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


def _read_agent_env_contents() -> Optional[str]:
    if not AGENT_ENV_FILE.exists():
        return None
    return AGENT_ENV_FILE.read_text(encoding="utf-8")


def _write_agent_env_value(key: str, value: str) -> Dict[str, bool]:
    if not AGENT_ENV_FILE.exists():
        logger.warning("agent/.env does not exist, skipping %s file write.", key)
        return {"written": False, "available": False}

    contents = _read_agent_env_contents() or ""
    updated_contents = _upsert_env_value(contents, key, value)
    if updated_contents == contents:
        return {"written": False, "available": True}

    try:
        AGENT_ENV_FILE.write_text(updated_contents, encoding="utf-8")
        return {"written": True, "available": True}
    except OSError:
        logger.warning("agent/.env is not writable, skipping %s file write.", key, exc_info=True)
        return {"written": False, "available": True}


def _write_agent_owner_id(owner_id: str) -> Dict[str, bool]:
    return _write_agent_env_value("WORKSPACE_OWNER_ID", owner_id)


async def _sync_owner_context(owner_id: str, email: str = "") -> Dict[str, Any]:
    normalized_owner_id = _validate_owner_uuid(owner_id)
    email = str(email or "").strip()

    existing_env_contents = _read_agent_env_contents()
    existing_owner_id = _read_env_value(existing_env_contents or "", "WORKSPACE_OWNER_ID")
    status = "already_set" if existing_owner_id == normalized_owner_id and existing_owner_id else "ok"

    if status != "already_set":
        _write_agent_owner_id(normalized_owner_id)

    os.environ["WORKSPACE_OWNER_ID"] = normalized_owner_id
    metadata.reset_client_scope_cache()
    await database.claim_unassigned_client_scope()

    if email:
        logger.info("received owner setup for %s (%s)", normalized_owner_id, email)
    else:
        logger.info("received owner setup for %s", normalized_owner_id)

    return {
        "owner_id": normalized_owner_id,
        "status": status,
        "client_user_id": normalized_owner_id,
    }


def _ensure_agent_install_key() -> str:
    existing_env_contents = _read_agent_env_contents() or ""
    install_key = _read_env_value(existing_env_contents, "AGENT_INSTALL_KEY") or (
        os.getenv("AGENT_INSTALL_KEY") or ""
    ).strip()
    if not install_key:
        install_key = str(uuid4())
        _write_agent_env_value("AGENT_INSTALL_KEY", install_key)
    os.environ["AGENT_INSTALL_KEY"] = install_key
    return install_key


def _build_agent_device_payload() -> Dict[str, Any]:
    install_key = _ensure_agent_install_key()
    hostname = socket.gethostname().strip()
    os_name = platform.system().strip()
    os_version = platform.version().strip() or platform.release().strip()
    device_fingerprint = hashlib.sha256(
        f"{install_key}|{hostname}|{os_name}|{os_version}|{BASE_DIR}".encode("utf-8")
    ).hexdigest()
    device_label = hostname or BASE_DIR.name or "Local agent"
    return {
        "device_label": device_label,
        "install_key": install_key,
        "device_fingerprint": device_fingerprint,
        "hostname": hostname,
        "os_name": os_name,
        "os_version": os_version,
        "agent_version": AGENT_API_VERSION,
        "is_active": True,
        "last_seen_at": datetime.now(timezone.utc).isoformat(),
    }


async def _sync_agent_device_identity() -> Optional[Dict[str, Any]]:
    metadata.set_agent_device_context(None, AGENT_API_VERSION)
    return {"id": None, "agent_version": AGENT_API_VERSION}


def _is_profile_busy_conflict(error: Exception) -> bool:
    if not isinstance(error, LocalExecutionError) or error.status_code != 409:
        return False
    detail = (error.message or "").lower()
    return any(hint in detail for hint in PROFILE_BUSY_DETAIL_HINTS)


def _is_target_closed_conflict(error: Exception) -> bool:
    if not isinstance(error, LocalExecutionError) or error.status_code != 409:
        return False
    detail = (error.message or "").lower()
    return any(hint in detail for hint in TARGET_CLOSED_DETAIL_HINTS)


async def _kill_profile_browser_processes(
    account_id: int,
    profile_path: str,
    *,
    expected_owned_pids: Optional[list[int]] = None,
) -> bool:
    killed_any = False
    try:
        profile_state = session_manager._inspect_profile_runtime_state(
            profile_path,
            owned_browser_pids=expected_owned_pids,
        )
    except Exception:
        logger.warning(
            "error al inspeccionar procesos Chrome del perfil para la cuenta %s",
            account_id,
            exc_info=True,
        )
        return False

    if expected_owned_pids:
        if not profile_state.inspection_ok:
            logger.warning(
                "no se forzara el cierre del perfil para la cuenta %s porque no se pudo verificar ownership del browser",
                account_id,
            )
            return False
        if not profile_state.owned_by_agent:
            logger.warning(
                "se omitio el cierre forzado del perfil para la cuenta %s porque los procesos activos no coinciden con el browser del agent",
                account_id,
            )
            return False

    for process_id in profile_state.active_browser_pids:
        try:
            os.kill(process_id, signal.SIGTERM)
            killed_any = True
            logger.warning(
                "se finalizo el proceso Chrome %s del perfil para la cuenta %s",
                process_id,
                account_id,
            )
        except ProcessLookupError:
            continue
        except PermissionError:
            logger.warning(
                "sin permisos para finalizar el proceso Chrome %s del perfil para la cuenta %s",
                process_id,
                account_id,
            )
        except OSError:
            logger.warning(
                "fallo al finalizar el proceso Chrome %s del perfil para la cuenta %s",
                process_id,
                account_id,
                exc_info=True,
            )

    if killed_any:
        for _ in range(10):
            await asyncio.sleep(0.5)
            try:
                refreshed_state = session_manager._inspect_profile_runtime_state(profile_path)
            except Exception:
                logger.warning(
                    "error al revalidar procesos Chrome del perfil para la cuenta %s",
                    account_id,
                    exc_info=True,
                )
                break
            if not refreshed_state.browser_process_active:
                break
    return killed_any


async def _ensure_account_profile_released_for_deletion(account: Dict[str, Any]) -> None:
    profile_path = str(account.get("browser_profile_path") or "").strip()
    if not profile_path:
        profile_path = session_manager._resolve_account_profile_path(account)

    try:
        local_account_id = int(account.get("local_account_id") or account.get("id"))
    except (TypeError, ValueError):
        local_account_id = 0

    try:
        profile_state = session_manager._inspect_profile_runtime_state(profile_path)
    except Exception as error:
        raise LocalExecutionError(
            f"No se pudo inspeccionar el perfil Chrome antes de eliminar la cuenta: {error}",
            status_code=500,
        ) from error

    if profile_state.browser_process_active:
        await _kill_profile_browser_processes(local_account_id, profile_path)
        try:
            profile_state = session_manager._inspect_profile_runtime_state(profile_path)
        except Exception as error:
            raise LocalExecutionError(
                f"No se pudo revalidar el perfil Chrome antes de eliminar la cuenta: {error}",
                status_code=500,
            ) from error

    if profile_state.profile_locked or profile_state.browser_process_active:
        raise LocalExecutionError(
            "Chrome profile is still in use for this account. Close it and retry the deletion.",
            status_code=409,
        )


async def _recover_open_browser_state(account_id: str, error: Exception) -> bool:
    assert account_runtime is not None

    try:
        account = await metadata.get_local_account_runtime(account_id)
    except Exception:
        logger.warning(
            "no se pudo obtener el runtime de la cuenta %s para validar el browser activo",
            account_id,
            exc_info=True,
        )
        return False

    profile_path = session_manager._resolve_account_profile_path(account)
    handle = account_runtime._open_handles.get(account_id)
    handle_is_usable = False
    owned_browser_pids: list[int] = []
    if handle is not None:
        owned_browser_pids = list(getattr(handle, "active_browser_pids", []) or [])
        try:
            handle_is_usable = await session_manager._is_open_browser_handle_usable(handle)
        except Exception:
            logger.warning(
                "error al verificar si el browser abierto seguia usable para la cuenta %s",
                account_id,
                exc_info=True,
            )
        if handle_is_usable and not _is_target_closed_conflict(error):
            return False

        account_runtime._open_handles.pop(account_id, None)
        await session_manager._close_open_browser_safely(handle, account_id=account_id)

    try:
        profile_state = session_manager._inspect_profile_runtime_state(
            profile_path,
            owned_browser_pids=owned_browser_pids,
        )
    except Exception:
        logger.warning(
            "error al inspeccionar el estado real del perfil Chrome para la cuenta %s",
            account_id,
            exc_info=True,
        )
        return handle is not None

    should_kill_profile_processes = (
        profile_state.browser_process_active
        and profile_state.owned_by_agent
        and profile_state.inspection_ok
        and (_is_profile_busy_conflict(error) or not handle_is_usable or _is_target_closed_conflict(error))
    )
    if should_kill_profile_processes:
        await _kill_profile_browser_processes(
            account_id,
            profile_path,
            expected_owned_pids=owned_browser_pids,
        )
        try:
            profile_state = session_manager._inspect_profile_runtime_state(
                profile_path,
                owned_browser_pids=owned_browser_pids,
            )
        except Exception:
            logger.warning(
                "error al reinspeccionar el perfil Chrome tras limpiar procesos para la cuenta %s",
                account_id,
                exc_info=True,
            )
            return False

    if (
        profile_state.profile_locked
        or profile_state.browser_process_active
        or not profile_state.inspection_ok
    ):
        return False

    await metadata.set_local_account_execution_state(
        account_id,
        login_job_state="idle",
        status_detail="stale open browser state cleared",
        event_type="open_browser_state_cleared",
    )
    return True


async def _retry_open_if_browser_state_is_stale(
    account_id: str,
    operation: str,
    action: Callable[[], Awaitable[Dict[str, Any]]],
) -> Dict[str, Any]:
    try:
        return await action()
    except Exception as error:
        if not (_is_profile_busy_conflict(error) or _is_target_closed_conflict(error)):
            raise
        if not await _recover_open_browser_state(account_id, error):
            raise
        logger.info(
            "se limpio un estado stale de browser abierto para la cuenta %s; reintentando %s",
            account_id,
            operation,
        )
        return await action()


async def _run_purge_once() -> None:
    async with database.connect_db() as db:
        await cleanup.purge_expired_cache_entries(db, BASE_DIR)


async def _purge_cache_loop() -> None:
    while True:
        try:
            await _run_purge_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("error al ejecutar la purga automática de cuentas eliminadas")

        try:
            await asyncio.sleep(24 * 60 * 60)
        except asyncio.CancelledError:
            raise


def _set_startup_state(
    phase: str,
    *,
    ready: Optional[bool] = None,
    last_error: Optional[str] = None,
) -> None:
    STARTUP_STATE["phase"] = phase
    if ready is not None:
        STARTUP_STATE["ready"] = ready
        if ready:
            STARTUP_STATE["completed_at"] = datetime.now(timezone.utc).isoformat()
    if last_error is not None:
        STARTUP_STATE["last_error"] = last_error


def _current_owner_id() -> str:
    return str(
        os.getenv("WORKSPACE_OWNER_ID")
        or os.getenv("CAMPAIGN_OWNER_ID")
        or ""
    ).strip()


async def _finish_background_startup() -> None:
    if not _current_owner_id():
        logger.info(
            "workspace owner is not configured yet; local owner binding is deferred until the web panel binds this agent"
        )
        _set_startup_state("waiting_for_owner", ready=True, last_error="")
        return

    _set_startup_state("priming_metadata")
    try:
        accounts = await metadata.list_local_accounts()
        proxies = await metadata.list_local_proxies()
        logger.info(
            "metadata cache primed with %s local-profile accounts and %s proxies",
            len(accounts),
            len(proxies),
        )
    except Exception as error:
        logger.warning("failed to prime metadata cache during startup", exc_info=True)
        _set_startup_state("priming_metadata", last_error=str(error))

    _set_startup_state("ready", ready=True)


@app.on_event("startup")
async def startup_event() -> None:
    global runner, account_runtime, warmup_runner, purge_task, startup_task
    STARTUP_STATE["started_at"] = datetime.now(timezone.utc).isoformat()
    _set_startup_state("initializing_database", ready=False, last_error="")
    await database.init_db()
    _set_startup_state("starting_runtime")
    runner = CampaignRunner()
    account_runtime = LocalAccountRuntime()
    await account_runtime.start()
    warmup_runner = WarmupRunner(account_runtime, runner)
    purge_task = asyncio.create_task(_purge_cache_loop())
    startup_task = asyncio.create_task(_finish_background_startup())


@app.on_event("shutdown")
async def shutdown_event() -> None:
    global purge_task, startup_task
    if startup_task is not None:
        startup_task.cancel()
        await asyncio.gather(startup_task, return_exceptions=True)
        startup_task = None
    if purge_task is not None:
        purge_task.cancel()
        await asyncio.gather(purge_task, return_exceptions=True)
        purge_task = None
    if warmup_runner is not None:
        await warmup_runner.shutdown()
    if account_runtime is not None:
        await account_runtime.shutdown()


@app.get("/status")
async def get_status() -> Dict[str, Any]:
    runtime_snapshot = (
        await account_runtime.get_status_snapshot([]) if account_runtime is not None else {"runtime": {}}
    )
    ready = bool(STARTUP_STATE.get("ready"))
    device_id = database.get_current_device_id()
    return {
        "status": "ok",
        "ready": ready,
        "startup_phase": STARTUP_STATE.get("phase") or "starting",
        "startup_started_at": STARTUP_STATE.get("started_at"),
        "startup_completed_at": STARTUP_STATE.get("completed_at"),
        "startup_error": STARTUP_STATE.get("last_error") or "",
        "device_id": device_id,
        "device_id_short": device_id[:8],
        "message": (
            "Local agent online. SQLite local is the source of truth."
            if ready
            else "Local agent responded and is finishing startup in the background."
        ),
        "database_path": str(database.DATABASE_FILE),
        "campaign_running": bool(runner and runner.is_running),
        "warmup_running": bool(warmup_runner and warmup_runner.is_running),
        "runtime": runtime_snapshot.get("runtime", {}),
    }


@app.post("/api/setup/owner")
async def setup_owner(payload: SetupOwnerPayload) -> Dict[str, Any]:
    global startup_task
    sync_result = await _sync_owner_context(payload.owner_id, payload.email or "")
    device_row = await _sync_agent_device_identity()
    if startup_task is None or startup_task.done():
        startup_task = asyncio.create_task(_finish_background_startup())
    if sync_result["client_user_id"]:
        return {
            "status": sync_result["status"],
            "client_user_id": sync_result["client_user_id"],
            "agent_device_id": device_row.get("id") if device_row else None,
        }

    return {
        "status": sync_result["status"],
        "client_user_id": None,
        "agent_device_id": None,
        "warning": "Remote metadata sync is disabled; using SQLite local.",
    }


@app.get("/accounts")
async def get_accounts() -> Dict[str, List[Dict[str, Any]]]:
    return {"accounts": await metadata.list_local_accounts()}


@app.post("/accounts")
async def create_account(payload: AccountPayload) -> Dict[str, Any]:
    try:
        account = await metadata.create_local_account(payload.model_dump())
    except metadata.LocalConflictError as error:
        return _proxy_conflict_response(error)
    except Exception as error:
        raise _handle_storage_error(error) from error
    return {"account": account}


@app.put("/accounts/{account_id}")
async def update_account(account_id: str, payload: AccountPayload) -> Dict[str, Any]:
    try:
        account = await metadata.update_local_account(account_id, payload.model_dump())
    except metadata.LocalConflictError as error:
        return _proxy_conflict_response(error)
    except Exception as error:
        raise _handle_storage_error(error) from error
    return {"account": account}


async def _delete_local_account_record(account_id: str) -> Dict[str, Any]:
    assert account_runtime is not None
    normalized_runtime_account_id: Optional[str] = None

    try:
        try:
            account = await metadata.get_cached_local_account_runtime(account_id)
        except metadata.LocalNotFoundError:
            await metadata.delete_local_account(account_id)
            return {"deleted": True, "id": account_id}

        normalized_runtime_account_id = str(await metadata._resolve_local_cache_account_id(account_id))
        try:
            await account_runtime.prepare_account_for_deletion(normalized_runtime_account_id)
            _ensure_account_not_used_by_runner(account)
            await _ensure_account_profile_released_for_deletion(account)
            await metadata.delete_local_account(account_id)
        finally:
            account_runtime.finish_account_deletion(normalized_runtime_account_id)
    except metadata.LocalNotFoundError:
        return {"deleted": True, "id": account_id}

    return {"deleted": True, "id": account_id}


@app.delete("/accounts/{account_id}")
async def delete_account(account_id: str) -> Dict[str, Any]:
    try:
        return await _delete_local_account_record(account_id)
    except Exception as error:
        raise _handle_storage_error(error) from error


@app.post("/accounts/delete")
async def delete_accounts(payload: AccountSelectionPayload) -> Dict[str, Any]:
    account_ids = _normalize_account_selection(payload.account_ids)
    if not account_ids:
        raise HTTPException(status_code=400, detail="Select at least one account before deleting.")

    deleted_ids: List[str] = []
    failures: List[Dict[str, Any]] = []

    for account_id in account_ids:
        try:
            result = await _delete_local_account_record(account_id)
            deleted_ids.append(str(result["id"]))
        except Exception as error:
            mapped_error = error if isinstance(error, HTTPException) else _handle_storage_error(error)
            failures.append(
                {
                    "id": account_id,
                    "error": str(mapped_error.detail),
                    "status_code": mapped_error.status_code,
                }
            )

    deleted_count = len(deleted_ids)
    failed_count = len(failures)
    if failed_count and deleted_count:
        message = (
            f"Deleted {deleted_count} account(s). "
            f"{failed_count} account(s) could not be deleted."
        )
    elif failed_count:
        message = "No accounts were deleted. Review the returned failures."
    else:
        message = f"Deleted {deleted_count} account(s)."

    return {
        "requested_count": len(account_ids),
        "deleted_count": deleted_count,
        "deleted_ids": deleted_ids,
        "failed_count": failed_count,
        "failures": failures,
        "message": message,
    }


@app.post("/accounts/import")
async def import_accounts(payload: AccountImportPayload) -> Dict[str, Any]:
    try:
        result = await metadata.import_local_accounts(
            [row.model_dump(by_alias=False, exclude_none=True) for row in payload.rows]
        )
    except Exception as error:
        raise _handle_storage_error(error) from error
    return {"result": _normalize_result_keys(result)}


@app.get("/accounts/statuses")
async def get_account_statuses() -> Dict[str, Any]:
    assert account_runtime is not None
    return await account_runtime.get_status_snapshot()


@app.post("/accounts/statuses")
async def get_selected_account_statuses(payload: AccountSelectionPayload) -> Dict[str, Any]:
    assert account_runtime is not None
    return await account_runtime.get_status_snapshot(payload.account_ids)


@app.post("/accounts/login")
async def login_selected_accounts(payload: AccountSelectionPayload) -> Dict[str, Any]:
    assert account_runtime is not None
    try:
        return await account_runtime.queue_accounts_for_login(payload.account_ids)
    except Exception as error:
        raise _handle_storage_error(error) from error


@app.post("/accounts/login-all")
async def login_all_accounts() -> Dict[str, Any]:
    assert account_runtime is not None
    try:
        return await account_runtime.queue_all_accounts_for_login()
    except Exception as error:
        raise _handle_storage_error(error) from error


@app.post("/accounts/runtime-metadata/refresh")
async def refresh_selected_account_runtime_metadata(payload: AccountSelectionPayload) -> Dict[str, Any]:
    assert account_runtime is not None
    try:
        return await account_runtime.refresh_accounts_runtime_metadata(payload.account_ids)
    except Exception as error:
        raise _handle_storage_error(error) from error


@app.post("/accounts/runtime-metadata/refresh-all")
async def refresh_all_account_runtime_metadata() -> Dict[str, Any]:
    assert account_runtime is not None
    try:
        return await account_runtime.refresh_all_accounts_runtime_metadata()
    except Exception as error:
        raise _handle_storage_error(error) from error


@app.post("/accounts/readiness/check")
async def check_selected_account_readiness(payload: AccountSelectionPayload) -> Dict[str, Any]:
    assert account_runtime is not None
    try:
        return await account_runtime.check_accounts_readiness(payload.account_ids)
    except Exception as error:
        raise _handle_storage_error(error) from error


@app.post("/accounts/readiness/check-all")
async def check_all_account_readiness() -> Dict[str, Any]:
    assert account_runtime is not None
    try:
        return await account_runtime.check_all_accounts_readiness()
    except Exception as error:
        raise _handle_storage_error(error) from error


@app.post("/accounts/{account_id}/open")
async def open_account(account_id: str) -> Dict[str, Any]:
    assert account_runtime is not None
    try:
        account = await metadata.get_local_account_runtime(account_id)
        _ensure_account_not_used_by_runner(account)
    except Exception as error:
        raise _handle_storage_error(error) from error
    async with open_request_lock:
        if account_id in open_request_ids:
            raise HTTPException(
                status_code=409,
                detail="This account is already being opened. Wait a few seconds and retry.",
            )
        open_request_ids.add(account_id)
    try:
        return await _retry_open_if_browser_state_is_stale(
            account_id,
            "open_account",
            lambda: account_runtime.open_account(account_id),
        )
    except Exception as error:
        raise _handle_storage_error(error) from error
    finally:
        async with open_request_lock:
            open_request_ids.discard(account_id)


@app.post("/open-profile")
async def open_profile(payload: UsernamePayload) -> Dict[str, Any]:
    assert account_runtime is not None

    try:
        account = await metadata.get_local_account_runtime_by_username(payload.username)
    except Exception as error:
        raise _handle_storage_error(error) from error

    _ensure_account_not_used_by_runner(account)

    account_id = str(account["id"])
    async with open_request_lock:
        if account_id in open_request_ids:
            raise HTTPException(
                status_code=409,
                detail="This account is already being opened. Wait a few seconds and retry.",
            )
        open_request_ids.add(account_id)
    try:
        return await _retry_open_if_browser_state_is_stale(
            account_id,
            "open_profile",
            lambda: account_runtime.open_account(account_id),
        )
    except Exception as error:
        raise _handle_storage_error(error) from error
    finally:
        async with open_request_lock:
            open_request_ids.discard(account_id)


@app.post("/open-profile-and-scan")
async def open_profile_and_scan(payload: UsernamePayload) -> Dict[str, Any]:
    assert account_runtime is not None

    try:
        account = await metadata.get_local_account_runtime_by_username(payload.username)
    except Exception as error:
        raise _handle_storage_error(error) from error

    _ensure_account_not_used_by_runner(account)

    account_id = str(account["id"])
    async with open_request_lock:
        if account_id in open_request_ids:
            raise HTTPException(
                status_code=409,
                detail="This account is already being opened. Wait a few seconds and retry.",
            )
        open_request_ids.add(account_id)
    try:
        result = await _retry_open_if_browser_state_is_stale(
            account_id,
            "open_profile_and_scan",
            lambda: account_runtime.open_profile_and_scan_username(account_id),
        )
        return {
            "new_username": result.get("new_username") or "",
            "message": result.get("message") or "",
        }
    except Exception as error:
        raise _handle_storage_error(error) from error
    finally:
        async with open_request_lock:
            open_request_ids.discard(account_id)


@app.patch("/update-username")
async def update_username(payload: UpdateUsernamePayload) -> Dict[str, Any]:
    try:
        account = await metadata.get_local_account_record_by_username(payload.old_username)
    except Exception as error:
        raise _handle_storage_error(error) from error

    _ensure_account_not_used_by_runner(account)

    try:
        await metadata.update_local_account_username(
            account["id"],
            payload.new_username,
        )
    except Exception as error:
        raise _handle_storage_error(error) from error

    return {"success": True}


@app.get("/proxies")
async def get_proxies() -> Dict[str, List[Dict[str, Any]]]:
    return {"proxies": await metadata.list_local_proxies()}


@app.post("/proxies")
async def create_proxy(payload: ProxyPayload) -> Dict[str, Any]:
    try:
        proxy = await metadata.create_local_proxy(payload.model_dump())
    except Exception as error:
        raise _handle_storage_error(error) from error
    return {"proxy": proxy}


@app.put("/proxies/{proxy_id}")
async def update_proxy(proxy_id: str, payload: ProxyPayload) -> Dict[str, Any]:
    try:
        proxy = await metadata.update_local_proxy(proxy_id, payload.model_dump())
    except Exception as error:
        raise _handle_storage_error(error) from error
    return {"proxy": proxy}


@app.delete("/proxies/{proxy_id}")
async def delete_proxy(proxy_id: str) -> Dict[str, Any]:
    try:
        await metadata.delete_local_proxy(proxy_id)
    except Exception as error:
        raise _handle_storage_error(error) from error
    return {"deleted": True, "id": proxy_id}


@app.post("/proxies/import")
async def import_proxies(payload: ProxyImportPayload) -> Dict[str, Any]:
    try:
        result = await metadata.import_local_proxies(
            [row.model_dump(by_alias=False, exclude_none=True) for row in payload.rows]
        )
    except Exception as error:
        raise _handle_storage_error(error) from error
    return {"result": _normalize_result_keys(result)}


@app.get("/leads")
async def get_leads() -> Dict[str, List[Dict[str, Any]]]:
    return {"leads": await database.list_local_leads()}


@app.post("/leads")
async def create_lead(payload: LeadPayload) -> Dict[str, Any]:
    try:
        lead = await database.save_local_lead(payload.model_dump())
    except Exception as error:
        raise _handle_storage_error(error) from error
    return {"lead": lead}


@app.put("/leads/{lead_id}")
async def update_lead(lead_id: str, payload: LeadPayload) -> Dict[str, Any]:
    try:
        lead = await database.save_local_lead({"id": lead_id, **payload.model_dump()})
    except Exception as error:
        raise _handle_storage_error(error) from error
    return {"lead": lead}


@app.post("/leads/import")
async def import_leads(payload: LeadImportPayload) -> Dict[str, Any]:
    try:
        result = await database.import_local_leads(payload.usernames, payload.status)
    except Exception as error:
        raise _handle_storage_error(error) from error
    return {
        "inserted_count": result["inserted_count"],
        "duplicate_count": result["duplicate_count"],
    }


@app.delete("/leads/{lead_id}")
async def delete_lead(lead_id: str) -> Dict[str, Any]:
    try:
        await database.delete_local_leads([lead_id])
    except Exception as error:
        raise _handle_storage_error(error) from error
    return {"deleted": True, "id": lead_id}


@app.post("/leads/delete")
async def delete_leads(payload: LeadDeletePayload) -> Dict[str, Any]:
    try:
        await database.delete_local_leads(payload.ids, payload.status)
    except Exception as error:
        raise _handle_storage_error(error) from error
    return {"deleted": True}


@app.get("/message-variants")
async def get_message_variants() -> Dict[str, List[Dict[str, Any]]]:
    return {"message_variants": await database.list_local_message_variants()}


@app.post("/message-variants")
async def create_message_variant(payload: MessageVariantPayload) -> Dict[str, Any]:
    try:
        variant = await database.save_local_message_variant(payload.model_dump())
    except Exception as error:
        raise _handle_storage_error(error) from error
    return {"message_variant": variant}


@app.put("/message-variants/{variant_id}")
async def update_message_variant(variant_id: str, payload: MessageVariantPayload) -> Dict[str, Any]:
    try:
        variant = await database.save_local_message_variant({"id": variant_id, **payload.model_dump()})
    except Exception as error:
        raise _handle_storage_error(error) from error
    return {"message_variant": variant}


@app.delete("/message-variants/{variant_id}")
async def delete_message_variant(variant_id: str) -> Dict[str, Any]:
    try:
        await database.delete_local_message_variant(variant_id)
    except Exception as error:
        raise _handle_storage_error(error) from error
    return {"deleted": True, "id": variant_id}


@app.get("/workspace-settings")
async def get_workspace_settings() -> Dict[str, Any]:
    settings = await database.get_local_workspace_settings()
    exists = bool(settings.pop("exists", False))
    return {"exists": exists, "settings": settings}


@app.post("/workspace-settings")
async def save_workspace_settings(payload: WorkspaceSettingsPayload) -> Dict[str, Any]:
    try:
        settings = await database.save_local_workspace_settings(payload.model_dump(by_alias=False))
    except Exception as error:
        raise _handle_storage_error(error) from error
    settings.pop("exists", None)
    return {"exists": True, "settings": settings}


@app.get("/warmup/config")
async def get_warmup_config() -> Dict[str, Any]:
    return await database.get_warmup_settings()


@app.post("/warmup/config")
async def save_warmup_config(payload: WarmupConfigPayload) -> Dict[str, Any]:
    try:
        settings = await database.save_warmup_settings(payload.model_dump(by_alias=False))
        return {"exists": True, "settings": settings}
    except Exception as error:
        raise _handle_storage_error(error) from error


@app.get("/warmup/status")
async def get_warmup_status() -> Dict[str, Any]:
    assert warmup_runner is not None
    return await warmup_runner.get_status_snapshot()


@app.get("/warmup/activity")
async def get_warmup_activity() -> Dict[str, Any]:
    return {"events": await database.list_warmup_activity_events()}


@app.post("/warmup/start")
async def start_warmup() -> Dict[str, Any]:
    assert warmup_runner is not None
    try:
        return await warmup_runner.start()
    except Exception as error:
        raise _handle_storage_error(error) from error


@app.post("/warmup/stop")
async def stop_warmup() -> Dict[str, Any]:
    assert warmup_runner is not None
    try:
        return await warmup_runner.stop()
    except Exception as error:
        raise _handle_storage_error(error) from error


@app.post("/start-campaign")
async def start_campaign(payload: StartCampaignPayload) -> Dict[str, Any]:
    assert runner is not None
    if warmup_runner is not None and warmup_runner.is_running:
        raise HTTPException(status_code=409, detail="Stop warmup before starting a campaign.")

    workspace_owner_id = str(
        payload.owner_id
        or os.getenv("WORKSPACE_OWNER_ID")
        or os.getenv("CAMPAIGN_OWNER_ID")
        or ""
    ).strip()

    if not workspace_owner_id:
        raise HTTPException(status_code=400, detail="Missing workspace owner id")

    workspace_owner_id = (await _sync_owner_context(workspace_owner_id))["owner_id"]

    available_accounts = await metadata.list_local_accounts()

    if payload.accounts:
        usernames_set = {
            database.normalize_username(username)
            for username in payload.accounts
            if database.normalize_username(username)
        }
        selected = [
            {**account, "owner_id": workspace_owner_id}
            for account in available_accounts
            if database.normalize_username(account.get("instagram_username") or "") in usernames_set
        ]
    else:
        selected = [{**account, "owner_id": workspace_owner_id} for account in available_accounts]

    # LEGACY: this endpoint used to read campaign accounts from the SQLite
    # `accounts` table instead of `local_accounts`.
    # accounts_records = await database.get_accounts()
    # if payload.accounts:
    #     usernames_set = set(payload.accounts)
    #     selected = [acc for acc in accounts_records if acc["username"] in usernames_set]
    # else:
    #     selected = accounts_records

    if not selected:
        raise HTTPException(
            status_code=400,
            detail="No local campaign accounts matched the current selection.",
        )
    return await runner.start_campaign(selected)


@app.post("/stop-campaign")
async def stop_campaign() -> Dict[str, Any]:
    assert runner is not None
    return await runner.stop()


@app.get("/logs")
async def get_logs() -> Dict[str, Any]:
    assert runner is not None
    return {"logs": await runner.drain_logs()}


@app.get("/campaign-status")
async def get_campaign_status() -> Dict[str, Any]:
    snapshot = get_campaign_state_snapshot()
    snapshot["daily"] = runner.get_daily_metrics_snapshot() if runner is not None else {
        "dayKey": "",
        "messagesSentToday": 0,
        "messagesFailedToday": 0,
        "activeSecondsToday": 0,
    }
    return snapshot


@app.get("/metrics/daily")
async def get_daily_metrics() -> Dict[str, Any]:
    assert runner is not None
    return runner.get_daily_dm_activity_snapshot()


@app.get("/metrics/dm-events")
async def get_dm_events_metrics(
    from_date: str = Query(alias="from"),
    to_date: str = Query(alias="to"),
    weekdays: str = "",
) -> Dict[str, Any]:
    assert runner is not None
    try:
        return runner.get_dm_events_range(from_date, to_date, weekdays)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.get("/metrics/dm-events/export")
async def export_dm_events_metrics(
    from_date: str = Query(alias="from"),
    to_date: str = Query(alias="to"),
    weekdays: str = "",
) -> Response:
    assert runner is not None
    try:
        csv_content = runner.export_dm_events_csv(from_date, to_date, weekdays)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error

    filename = f"dm-events-{from_date}-to-{to_date}.csv"
    return Response(
        content=csv_content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/metrics/cleanup")
async def cleanup_dm_event_metrics() -> Dict[str, Any]:
    assert runner is not None
    return runner.cleanup_old_dm_events(retention_days=30)
