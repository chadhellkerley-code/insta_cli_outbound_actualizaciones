"""
Structured account readiness checks for local browser execution.

This module keeps the readiness rules in one place so the local agent can
evaluate the same fingerprint/session criteria across login, metadata refresh,
API responses, and the web panel.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

from .runtime_policy import (
    normalize_desktop_user_agent,
    normalize_spanish_locale,
    resolve_runtime_timezone_id,
)


READINESS_READY = "ready"
READINESS_REVIEW = "review"
READINESS_NOT_READY = "not_ready"

FINGERPRINT_COHERENT = "coherent"
FINGERPRINT_INCOHERENT = "incoherent"
FINGERPRINT_UNCHECKED = "unchecked"


def _stringify(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _json_value(value: Any) -> Any:
    if value in (None, ""):
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(str(value))
    except (TypeError, ValueError, json.JSONDecodeError):
        return None


def _has_material_json_value(value: Any) -> bool:
    payload = _json_value(value)
    if payload in (None, "", [], {}):
        return False
    return True


def build_expected_browser_fingerprint(account: Dict[str, Any]) -> Dict[str, str]:
    username = (
        account.get("normalized_username")
        or account.get("instagram_username")
        or account.get("username")
        or ""
    )
    profile_key = _stringify(account.get("profile_key")) or _build_account_profile_slug(_stringify(username))
    proxy = account.get("proxy") if isinstance(account.get("proxy"), dict) else {}
    proxy_timezone_id = _stringify((proxy or {}).get("timezone_id")) or _stringify(account.get("proxy_timezone_id"))
    return {
        "profile_key": profile_key,
        "locale": normalize_spanish_locale(account.get("locale")),
        "timezone_id": resolve_runtime_timezone_id(
            account.get("timezone_id"),
            proxy_timezone_id,
        ),
        "user_agent": normalize_desktop_user_agent(account.get("user_agent")),
    }


def _build_account_profile_slug(value: str = "") -> str:
    normalized = _stringify(value).replace("@", "").replace(" ", "").lower()
    slug_chars = [char if char.isalnum() or char in "._-" else "-" for char in normalized]
    slug = "".join(slug_chars).strip("-")
    return slug or "account"


def build_observed_browser_fingerprint(account: Dict[str, Any]) -> Dict[str, Any]:
    proxy = account.get("proxy") if isinstance(account.get("proxy"), dict) else {}
    proxy_timezone_id = _stringify((proxy or {}).get("timezone_id")) or _stringify(account.get("proxy_timezone_id"))
    runtime_user_agent = _stringify(account.get("runtime_user_agent"))
    runtime_locale = _stringify(account.get("runtime_locale"))
    runtime_timezone_id = _stringify(account.get("runtime_timezone_id"))
    explicit_runtime_checked_at = account.get("runtime_fingerprint_checked_at")
    has_dedicated_runtime_fields = any(
        (
            runtime_user_agent,
            runtime_locale,
            runtime_timezone_id,
            explicit_runtime_checked_at,
        )
    )

    if has_dedicated_runtime_fields:
        observed = {
            "user_agent": runtime_user_agent,
            "locale": normalize_spanish_locale(runtime_locale),
            "timezone_id": resolve_runtime_timezone_id(runtime_timezone_id, proxy_timezone_id),
        }
        return {
            "checked_at": (
                explicit_runtime_checked_at
                or account.get("cookies_extracted_at")
                or account.get("session_state_extracted_at")
            ),
            "source": "runtime_snapshot",
            **observed,
        }

    # Backward compatibility for existing local rows created before the
    # dedicated runtime_* fields were introduced.
    legacy_snapshot_exists = any(
        (
            account.get("cookies_extracted_at"),
            account.get("session_state_extracted_at"),
            account.get("last_login_result_at"),
        )
    )
    if legacy_snapshot_exists:
        observed = {
            "user_agent": normalize_desktop_user_agent(account.get("user_agent")),
            "locale": normalize_spanish_locale(account.get("locale")),
            "timezone_id": resolve_runtime_timezone_id(account.get("timezone_id"), proxy_timezone_id),
        }
        return {
            "checked_at": (
                account.get("cookies_extracted_at")
                or account.get("session_state_extracted_at")
                or account.get("last_login_result_at")
            ),
            "source": "legacy_account_fields",
            **observed,
        }

    return {
        "checked_at": None,
        "source": "unchecked",
        "user_agent": "",
        "locale": "",
        "timezone_id": "",
    }


def build_account_readiness(account: Dict[str, Any]) -> Dict[str, Any]:
    expected = build_expected_browser_fingerprint(account)
    observed = build_observed_browser_fingerprint(account)
    login_status = _stringify(account.get("login_status")) or "disconnected"
    assigned_proxy_id = account.get("assigned_proxy_id")
    proxy = account.get("proxy") if isinstance(account.get("proxy"), dict) else {}
    proxy_timezone_id = _stringify((proxy or {}).get("timezone_id")) or _stringify(account.get("proxy_timezone_id"))

    blockers: List[str] = []
    warnings: List[str] = []
    mismatches: List[str] = []

    has_session_cookies = _has_material_json_value(account.get("session_cookies"))
    has_session_storage_state = _has_material_json_value(account.get("session_storage_state"))
    has_runtime_snapshot = bool(observed.get("checked_at"))

    if login_status != "connected":
        blockers.append("No hay una sesion local conectada para esta cuenta.")

    if not has_runtime_snapshot:
        blockers.append("Todavia no existe un snapshot runtime del browser para validar la huella.")

    if not has_session_cookies:
        blockers.append("No se detectaron cookies de sesion de Instagram en el perfil local.")

    if not has_session_storage_state:
        blockers.append("No se detecto storage state persistido para la sesion local.")

    if has_runtime_snapshot:
        if expected["user_agent"] and observed["user_agent"] and expected["user_agent"] != observed["user_agent"]:
            mismatches.append("user_agent")
        if expected["locale"] and observed["locale"] and expected["locale"] != observed["locale"]:
            mismatches.append("locale")
        if expected["timezone_id"] and observed["timezone_id"] and expected["timezone_id"] != observed["timezone_id"]:
            mismatches.append("timezone_id")

    if mismatches:
        readable_fields = ", ".join(mismatches)
        blockers.append(f"La huella observada no coincide con la configuracion esperada en: {readable_fields}.")

    if not expected["user_agent"]:
        warnings.append("El user agent esperado no esta fijado en la cuenta.")
    if not expected["locale"]:
        warnings.append("La locale esperada no esta fijada en la cuenta.")
    if assigned_proxy_id and not proxy_timezone_id:
        warnings.append("El proxy asignado todavia no tiene timezone resuelta para validar coherencia geografica.")

    if mismatches:
        fingerprint_status = FINGERPRINT_INCOHERENT
        fingerprint_summary = blockers[-1]
    elif has_runtime_snapshot:
        fingerprint_status = FINGERPRINT_COHERENT
        fingerprint_summary = "La huella observada es coherente con la configuracion esperada."
    else:
        fingerprint_status = FINGERPRINT_UNCHECKED
        fingerprint_summary = "Todavia no se ejecuto un chequeo runtime de huella."

    if blockers:
        status = READINESS_NOT_READY
        summary = blockers[0]
    elif warnings:
        status = READINESS_REVIEW
        summary = warnings[0]
    else:
        status = READINESS_READY
        summary = "La cuenta quedo lista para uso productivo con sesion y huella coherentes."

    return {
        "status": status,
        "summary": summary,
        "checked_at": observed.get("checked_at"),
        "has_runtime_snapshot": has_runtime_snapshot,
        "has_session_cookies": has_session_cookies,
        "has_session_storage_state": has_session_storage_state,
        "fingerprint_status": fingerprint_status,
        "fingerprint_summary": fingerprint_summary,
        "fingerprint_mismatches": mismatches,
        "expected_fingerprint": expected,
        "observed_fingerprint": {
            "user_agent": observed.get("user_agent") or "",
            "locale": observed.get("locale") or "",
            "timezone_id": observed.get("timezone_id") or "",
            "source": observed.get("source") or "unchecked",
        },
        "blockers": blockers,
        "warnings": warnings,
    }


def attach_account_readiness(account: Dict[str, Any]) -> Dict[str, Any]:
    enriched = dict(account)
    enriched["readiness"] = build_account_readiness(enriched)
    return enriched
