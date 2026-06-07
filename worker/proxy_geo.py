"""
Resolve proxy exit-node geography metadata through the proxy itself.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import (
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
)


LOGGER = logging.getLogger(__name__)

PROVIDER_TIMEOUT_SECONDS = 12.0
PROVIDER_URLS: tuple[str, ...] = (
    "https://ipapi.co/json/",
    "https://ipwho.is/",
)


class ProxyGeoResolutionError(RuntimeError):
    """Raised when the proxy timezone could not be resolved."""


def _proxy_url(proxy: Dict[str, Any]) -> str:
    protocol = str(proxy.get("protocol") or "http").strip().lower() or "http"
    host = str(proxy.get("host") or "").strip()
    port = int(proxy.get("port") or 0)
    username = str(proxy.get("username") or "").strip()
    password = str(proxy.get("password") or "")
    if not host or port <= 0:
        raise ProxyGeoResolutionError("Proxy host/port is missing.")

    if username:
        auth = f"{quote(username, safe='')}:{quote(password, safe='')}@"
    else:
        auth = ""
    return f"{protocol}://{auth}{host}:{port}"


def _normalize_payload(
    payload: Dict[str, Any],
    *,
    provider_name: str,
) -> Dict[str, Any]:
    timezone_id = ""
    if provider_name == "ipapi":
        timezone_id = str(payload.get("timezone") or "").strip()
        country_code = str(payload.get("country_code") or "").strip().upper()
        country_name = str(payload.get("country_name") or "").strip()
        region_name = str(payload.get("region") or "").strip()
        city = str(payload.get("city") or "").strip()
        resolved_ip = str(payload.get("ip") or "").strip()
    else:
        timezone_id = str(((payload.get("timezone") or {}) if isinstance(payload.get("timezone"), dict) else {}).get("id") or "").strip()
        country_code = str(payload.get("country_code") or "").strip().upper()
        country_name = str(payload.get("country") or "").strip()
        region_name = str(payload.get("region") or "").strip()
        city = str(payload.get("city") or "").strip()
        resolved_ip = str(payload.get("ip") or "").strip()

    if not timezone_id:
        raise ProxyGeoResolutionError("Timezone not present in proxy geolocation response.")

    return {
        "timezone_id": timezone_id,
        "country_code": country_code,
        "country_name": country_name,
        "region_name": region_name,
        "city": city,
        "resolved_ip": resolved_ip,
        "timezone_source": provider_name,
        "timezone_resolved_at": datetime.now(timezone.utc).isoformat(),
    }


def _request_provider(provider_url: str, proxy: Dict[str, Any]) -> Dict[str, Any]:
    proxy_url = _proxy_url(proxy)
    opener = build_opener(
        ProxyHandler({"http": proxy_url, "https": proxy_url}),
        HTTPSHandler(),
    )
    request = Request(
        provider_url,
        headers={
            "accept": "application/json",
            "user-agent": "InstaCliOutbound/1.0",
        },
        method="GET",
    )
    with opener.open(request, timeout=PROVIDER_TIMEOUT_SECONDS) as response:
        body = response.read()
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception as exc:
        raise ProxyGeoResolutionError("Proxy geolocation response was not valid JSON.") from exc

    if "ipapi.co" in provider_url:
        if payload.get("error"):
            raise ProxyGeoResolutionError(str(payload.get("reason") or "ipapi request failed."))
        return _normalize_payload(payload, provider_name="ipapi")

    if payload.get("success") is False:
        raise ProxyGeoResolutionError(str(payload.get("message") or "ipwho.is request failed."))
    return _normalize_payload(payload, provider_name="ipwhois")


async def resolve_proxy_timezone(proxy: Dict[str, Any]) -> Dict[str, Any]:
    def _run() -> Dict[str, Any]:
        last_error: Optional[Exception] = None
        for provider_url in PROVIDER_URLS:
            try:
                return _request_provider(provider_url, proxy)
            except (ProxyGeoResolutionError, HTTPError, URLError, OSError) as error:
                last_error = error
                LOGGER.warning("Proxy geolocation lookup failed via %s: %s", provider_url, error)
                continue
        raise ProxyGeoResolutionError(
            f"Could not resolve proxy timezone for {proxy.get('host')}:{proxy.get('port')}: {last_error}"
        )

    return await asyncio.to_thread(_run)
