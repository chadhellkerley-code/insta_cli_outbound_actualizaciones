"""
Shared runtime policy for browser locale and timezone.

The execution policy is intentionally simple:

* Browser locale should always stay in Spanish.
* Accounts with an assigned proxy inherit the proxy timezone.
* Accounts without proxy fall back to their stored timezone or a stable default.
"""

from __future__ import annotations

from typing import Any


DEFAULT_SPANISH_LOCALE = "es-419"
DEFAULT_TIMEZONE_ID = "America/Argentina/Cordoba"
MOBILE_OR_TABLET_USER_AGENT_HINTS = (
    " mobile",
    "iphone",
    "ipad",
    "ipod",
    "android",
    "tablet",
    "kindle",
    "silk/",
)


def normalize_spanish_locale(value: Any) -> str:
    locale = str(value or "").strip()
    if locale.lower().startswith("es"):
        return locale
    return DEFAULT_SPANISH_LOCALE


def resolve_runtime_timezone_id(
    account_timezone_id: Any,
    proxy_timezone_id: Any = None,
) -> str:
    proxy_timezone = str(proxy_timezone_id or "").strip()
    if proxy_timezone:
        return proxy_timezone

    account_timezone = str(account_timezone_id or "").strip()
    if account_timezone:
        return account_timezone

    return DEFAULT_TIMEZONE_ID


def is_mobile_or_tablet_user_agent(value: Any) -> bool:
    user_agent = f" {str(value or '').strip().lower()}"
    if not user_agent.strip():
        return False
    return any(hint in user_agent for hint in MOBILE_OR_TABLET_USER_AGENT_HINTS)


def normalize_desktop_user_agent(value: Any) -> str:
    user_agent = str(value or "").strip()
    if is_mobile_or_tablet_user_agent(user_agent):
        return ""
    return user_agent
