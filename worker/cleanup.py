from __future__ import annotations

import asyncio
import json
import logging
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List

import aiosqlite

from . import database


logger = logging.getLogger(__name__)
_MODULE_BASE_DIR = Path(__file__).resolve().parent.parent
_LEGACY_BASE_DIR = Path.home() / "InstaCliOutbound"


class AccountCleanupError(RuntimeError):
    """Error claro para fallas de movimiento o purga de cuentas."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _to_utc_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _parse_utc_iso(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _is_within(parent: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _iter_runtime_candidates(runtime_dir: Path, account_id: int, username: str) -> Iterable[Path]:
    boundary_prefixes = [username]
    if account_id is not None:
        boundary_prefixes.insert(0, f"{account_id}-{username}")
    allowed_boundaries = ("", "-", "_", ".")
    seen: set[Path] = set()
    for entry in runtime_dir.iterdir():
        name = entry.name
        for prefix in boundary_prefixes:
            if not name.startswith(prefix):
                continue
            suffix = name[len(prefix) : len(prefix) + 1]
            if suffix not in allowed_boundaries:
                continue
            resolved = entry.resolve()
            if resolved in seen:
                break
            seen.add(resolved)
            yield entry
            break


def _iter_cookie_candidates(cookies_dir: Path, username: str) -> Iterable[Path]:
    allowed_boundaries = ("", "-", "_", ".")
    for entry in cookies_dir.iterdir():
        if not entry.name.startswith(username):
            continue
        suffix = entry.name[len(username) : len(username) + 1]
        if suffix not in allowed_boundaries:
            continue
        yield entry


def _dedupe_paths(paths: Iterable[Path]) -> List[Path]:
    unique_paths: List[Path] = []
    seen: set[str] = set()
    for path in paths:
        normalized = str(path.resolve(strict=False)).lower()
        if normalized in seen:
            continue
        seen.add(normalized)
        unique_paths.append(path)
    return unique_paths


def _managed_base_dirs(base_dir: Path) -> List[Path]:
    candidates = (
        base_dir.resolve(),
        _MODULE_BASE_DIR.resolve(),
        _LEGACY_BASE_DIR.resolve(),
    )
    unique_dirs: List[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        normalized = str(candidate.resolve(strict=False)).lower()
        if normalized in seen:
            continue
        seen.add(normalized)
        unique_dirs.append(candidate)
    return unique_dirs


def _collect_account_path_tokens(accounts: Iterable[Dict[str, Any]], keys: Iterable[str]) -> List[str]:
    tokens: List[str] = []
    seen: set[str] = set()
    for account in accounts:
        for key in keys:
            raw_value = str(account.get(key) or "").strip()
            if not raw_value:
                continue
            token = database.build_account_storage_slug(raw_value)
            if not token or token in seen:
                continue
            seen.add(token)
            tokens.append(token)
    return tokens


def _resolve_allowed_root(path: Path, allowed_roots: Iterable[Path]) -> Path:
    for root in allowed_roots:
        if _is_within(root, path):
            return root
    raise AccountCleanupError(f"Ruta fuera del directorio administrado detectada: {path}")


def _is_managed_candidate(path: Path, allowed_roots: Iterable[Path]) -> bool:
    try:
        _resolve_allowed_root(path, allowed_roots)
    except AccountCleanupError:
        return False
    return True


def _load_meta_from_disk(meta_path: Path) -> Dict[str, Any]:
    payload = json.loads(meta_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("meta.json no contiene un objeto JSON")
    account_id = payload.get("account_id")
    username = payload.get("username")
    deleted_at = payload.get("deleted_at")
    purge_after = payload.get("purge_after")
    moved_paths = payload.get("moved_paths")
    if not isinstance(account_id, int):
        raise ValueError("account_id inválido")
    if not isinstance(username, str) or not username.strip():
        raise ValueError("username inválido")
    if not isinstance(moved_paths, list) or any(not isinstance(item, str) for item in moved_paths):
        raise ValueError("moved_paths inválido")
    if not isinstance(deleted_at, str) or not isinstance(purge_after, str):
        raise ValueError("fechas inválidas")
    _parse_utc_iso(deleted_at)
    _parse_utc_iso(purge_after)
    return payload


def _remove_path_from_cache(path: Path, cache_root: Path) -> None:
    if not _is_within(cache_root, path):
        raise AccountCleanupError(f"Ruta fuera de cache detectada: {path}")
    if not path.exists():
        return
    logger.info("eliminando destino previo en cache %s", path)
    if path.is_dir():
        for child in path.iterdir():
            _remove_path_from_cache(child, cache_root)
        path.rmdir()
        return
    path.unlink()


def _write_meta_to_disk(meta_path: Path, payload: Dict[str, Any]) -> None:
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    meta_path.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")


async def _overwrite_move(src: Path, dst: Path, cache_root: Path) -> None:
    await asyncio.to_thread(_remove_path_from_cache, dst, cache_root)
    await asyncio.to_thread(lambda: dst.parent.mkdir(parents=True, exist_ok=True))
    try:
        await asyncio.to_thread(shutil.move, str(src), str(dst))
    except Exception as error:
        raise AccountCleanupError(f"No se pudo mover {src} hacia {dst}: {error}") from error
    logger.info("moved %s → %s", src, dst)


async def move_account_data_to_cache(account: dict, base_dir: Path) -> None:
    account_id = int(account["id"])
    username = database.build_account_storage_slug(
        account.get("normalized_username") or account.get("instagram_username") or ""
    )
    profile_key = database.resolve_account_storage_key(
        str(account.get("profile_key") or ""),
        username,
    )
    base_dir = base_dir.resolve()
    cache_root = base_dir / "cache" / "accounts" / str(account_id)
    configured_profile_src = str(account.get("browser_profile_path") or "").strip()
    profile_src = Path(configured_profile_src) if configured_profile_src else base_dir / "profiles" / profile_key
    runtime_dir = base_dir / "runtime"
    cookies_dir = base_dir / "cookies"
    meta_path = cache_root / "meta.json"

    existing_meta: Dict[str, Any] = {}
    if meta_path.exists():
        try:
            existing_meta = await asyncio.to_thread(_load_meta_from_disk, meta_path)
        except (OSError, ValueError, json.JSONDecodeError) as error:
            logger.warning("meta.json existente inválido en %s: %s", meta_path, error)

    deleted_at = existing_meta.get("deleted_at") or _to_utc_iso(_utc_now())
    purge_after = _to_utc_iso(_parse_utc_iso(deleted_at) + timedelta(days=database.SOFT_DELETE_RETENTION_DAYS))
    moved_paths: List[str] = list(existing_meta.get("moved_paths", []))

    cache_root.mkdir(parents=True, exist_ok=True)

    if profile_src.exists():
        destination = cache_root / "profile"
        await _overwrite_move(profile_src, destination, cache_root)
        moved_path = str(profile_src.resolve())
        if moved_path not in moved_paths:
            moved_paths.append(moved_path)

    if runtime_dir.exists():
        for runtime_src in sorted(
            _dedupe_paths(
                [
                    *_iter_runtime_candidates(runtime_dir, account_id, username),
                    *_iter_runtime_candidates(runtime_dir, account_id, profile_key),
                ]
            ),
            key=lambda item: item.name,
        ):
            destination = cache_root / "runtime" / runtime_src.name
            await _overwrite_move(runtime_src, destination, cache_root)
            moved_path = str(runtime_src.resolve())
            if moved_path not in moved_paths:
                moved_paths.append(moved_path)

    if cookies_dir.exists():
        for cookie_src in sorted(
            _dedupe_paths(
                [
                    *_iter_cookie_candidates(cookies_dir, username),
                    *_iter_cookie_candidates(cookies_dir, profile_key),
                ]
            ),
            key=lambda item: item.name,
        ):
            destination = cache_root / "cookies" / cookie_src.name
            await _overwrite_move(cookie_src, destination, cache_root)
            moved_path = str(cookie_src.resolve())
            if moved_path not in moved_paths:
                moved_paths.append(moved_path)

    payload = {
        "account_id": account_id,
        "username": username,
        "deleted_at": deleted_at,
        "purge_after": purge_after,
        "moved_paths": moved_paths,
    }
    await asyncio.to_thread(_write_meta_to_disk, meta_path, payload)
    logger.info("meta escrito en %s", meta_path)


async def _delete_managed_path(path: Path, allowed_roots: Iterable[Path]) -> None:
    _resolve_allowed_root(path, allowed_roots)
    if not path.exists():
        return
    logger.info("eliminando artefacto local %s", path)
    if path.is_dir():
        await asyncio.to_thread(shutil.rmtree, path)
        return
    await asyncio.to_thread(path.unlink)


async def delete_account_data(
    account: Dict[str, Any],
    base_dir: Path,
    *,
    remote_account: Dict[str, Any] | None = None,
) -> None:
    raw_account_id = account.get("local_account_id")
    if raw_account_id in (None, ""):
        raw_account_id = account.get("id")

    account_id: int | None = None
    account_id_text = str(raw_account_id or "").strip()
    if account_id_text.isdigit():
        account_id = int(account_id_text)

    account_payloads = [account]
    if remote_account is not None:
        account_payloads.append(remote_account)

    base_dirs = _managed_base_dirs(base_dir)
    profiles_dirs = tuple((root / "profiles").resolve() for root in base_dirs)
    runtime_dirs = tuple((root / "runtime").resolve() for root in base_dirs)
    cookies_dirs = tuple((root / "cookies").resolve() for root in base_dirs)
    cache_accounts_dirs = tuple((root / "cache" / "accounts").resolve() for root in base_dirs)
    allowed_roots = profiles_dirs + runtime_dirs + cookies_dirs + cache_accounts_dirs

    usernames = _collect_account_path_tokens(
        account_payloads,
        ("normalized_username", "instagram_username", "username"),
    )
    profile_keys = _collect_account_path_tokens(account_payloads, ("profile_key",))

    candidates: List[Path] = []
    for payload in account_payloads:
        for key in ("browser_profile_path", "local_profile_path", "session_state_path", "cookies_path"):
            raw_value = str(payload.get(key) or "").strip()
            if raw_value:
                candidate = Path(raw_value)
                if _is_managed_candidate(candidate, allowed_roots):
                    candidates.append(candidate)
                else:
                    logger.warning(
                        "omitiendo ruta legacy fuera del directorio administrado durante cleanup: %s",
                        candidate,
                    )

    for profiles_dir in profiles_dirs:
        for token in usernames:
            candidates.append(profiles_dir / token)
        for token in profile_keys:
            candidates.append(profiles_dir / token)

    for username in usernames:
        for runtime_dir in runtime_dirs:
            if runtime_dir.exists():
                candidates.extend(_iter_runtime_candidates(runtime_dir, account_id, username))
        for cookies_dir in cookies_dirs:
            if cookies_dir.exists():
                candidates.extend(_iter_cookie_candidates(cookies_dir, username))

    if account_id is not None:
        for cache_accounts_dir in cache_accounts_dirs:
            candidates.append(cache_accounts_dir / str(account_id))

    for candidate in _dedupe_paths(candidates):
        await _delete_managed_path(candidate, allowed_roots)


async def attach_proxy_to_cached_meta(account_id: int, proxy: Dict[str, Any], base_dir: Path) -> None:
    base_dir = base_dir.resolve()
    cache_root = base_dir / "cache" / "accounts" / str(account_id)
    meta_path = cache_root / "meta.json"

    if not meta_path.exists():
        raise AccountCleanupError(f"No existe meta.json para la cuenta {account_id} en cache.")

    try:
        payload = await asyncio.to_thread(_load_meta_from_disk, meta_path)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        raise AccountCleanupError(f"No se pudo leer meta.json para la cuenta {account_id}: {error}") from error

    payload["proxy"] = {
        "id": int(proxy["id"]),
        "host": proxy["host"],
        "port": int(proxy["port"]),
        "username": proxy.get("username") or "",
        "password": proxy.get("password") or "",
        "owned_by_account_id": proxy.get("owned_by_account_id"),
        "deleted_at": proxy.get("deleted_at"),
    }
    await asyncio.to_thread(_write_meta_to_disk, meta_path, payload)
    logger.info("proxy anexado a meta.json para la cuenta %s", account_id)


async def purge_expired_cache_entries(db: aiosqlite.Connection, base_dir: Path) -> None:
    base_dir = base_dir.resolve()
    cache_accounts_dir = base_dir / "cache" / "accounts"
    if not cache_accounts_dir.exists():
        return

    now = _utc_now()
    for entry in sorted(cache_accounts_dir.iterdir(), key=lambda item: item.name):
        if not entry.is_dir():
            continue
        try:
            meta_path = entry / "meta.json"
            try:
                meta = await asyncio.to_thread(_load_meta_from_disk, meta_path)
            except (OSError, ValueError, json.JSONDecodeError) as error:
                logger.warning("meta.json faltante o inválido en %s: %s", entry, error)
                continue

            purge_after = _parse_utc_iso(meta["purge_after"])
            if purge_after > now:
                continue

            account_id = int(meta["account_id"])
            username = str(meta["username"])
            device_id = database.get_current_device_id()
            owned_proxy_cursor = await db.execute(
                """
                SELECT id
                FROM local_proxies
                WHERE agent_device_id = ?
                  AND owned_by_account_id = ?
                  AND deleted_at IS NOT NULL
                """,
                (device_id, account_id),
            )
            owned_proxy_rows = await owned_proxy_cursor.fetchall()
            owned_proxy_ids = [int(row[0]) for row in owned_proxy_rows]

            try:
                logger.info("eliminando árbol de cache %s", entry)
                await asyncio.to_thread(shutil.rmtree, entry)
            except FileNotFoundError:
                logger.info("el árbol de cache %s ya no existía", entry)
            except OSError as error:
                logger.error("no se pudo eliminar el árbol de cache %s: %s", entry, error)
                continue

            try:
                delete_account_cursor = await db.execute(
                    """
                    DELETE FROM local_accounts
                    WHERE agent_device_id = ? AND id = ? AND deleted_at IS NOT NULL
                    """,
                    (device_id, account_id),
                )
                for proxy_id in owned_proxy_ids:
                    await db.execute(
                        """
                        DELETE FROM local_proxies
                        WHERE agent_device_id = ? AND id = ? AND deleted_at IS NOT NULL
                        """,
                        (device_id, proxy_id),
                    )
                await db.commit()
                if delete_account_cursor.rowcount:
                    logger.info("cuenta %s (%s) purgada definitivamente", account_id, username)
                else:
                    logger.info(
                        "cache expirado limpiado para la cuenta %s (%s), pero la fila ya estaba activa",
                        account_id,
                        username,
                    )
            except aiosqlite.Error as error:
                logger.error(
                    "no se pudo eliminar la fila de base de datos para la cuenta %s: %s",
                    account_id,
                    error,
                )
        except Exception as error:
            logger.error("error inesperado al purgar %s: %s", entry, error)
