from __future__ import annotations

import asyncio
import base64
import socket
import struct
from dataclasses import dataclass
from typing import Any, Dict, Optional
from urllib.parse import urlparse


SUPPORTED_PROXY_PROTOCOLS = {"http", "https", "socks4", "socks5"}
PROBE_TIMEOUT_SECONDS = 8.0
PROBE_TARGET_HOST = "www.instagram.com"
PROBE_TARGET_PORT = 443


@dataclass
class ProxyEndpoint:
    protocol: str
    host: str
    port: int
    username: str = ""
    password: str = ""


@dataclass
class ProxyConnectivityResult:
    ok: bool
    detail: str
    failure_code: str = ""
    endpoint: Optional[ProxyEndpoint] = None


class ProxyConnectivityError(RuntimeError):
    def __init__(self, result: ProxyConnectivityResult):
        super().__init__(result.detail)
        self.result = result


def normalize_proxy_protocol(value: Any = "") -> str:
    protocol = str(value or "http").strip().lower().removesuffix("://")
    if protocol == "socks":
        return "socks5"
    return protocol if protocol in SUPPORTED_PROXY_PROTOCOLS else "http"


def parse_proxy_endpoint(proxy: Optional[Dict[str, Any]]) -> Optional[ProxyEndpoint]:
    if not proxy:
        return None

    raw_host = str(proxy.get("host") or "").strip()
    raw_port = proxy.get("port")
    protocol = normalize_proxy_protocol(proxy.get("protocol"))
    username = str(proxy.get("username") or "").strip()
    password = str(proxy.get("password") or "")

    if "://" in raw_host:
        parsed = urlparse(raw_host)
        if parsed.scheme:
            protocol = normalize_proxy_protocol(proxy.get("protocol") or parsed.scheme)
        if parsed.hostname:
            raw_host = parsed.hostname
        if raw_port in (None, "") and parsed.port:
            raw_port = parsed.port
        if not username and parsed.username:
            username = parsed.username
        if not password and parsed.password:
            password = parsed.password

    try:
        port = int(raw_port)
    except (TypeError, ValueError):
        return None

    host = raw_host.strip()
    if not host or port < 1 or port > 65535:
        return None

    return ProxyEndpoint(
        protocol=protocol,
        host=host,
        port=port,
        username=username,
        password=password,
    )


def _open_socket(endpoint: ProxyEndpoint) -> socket.socket:
    sock = socket.create_connection((endpoint.host, endpoint.port), timeout=PROBE_TIMEOUT_SECONDS)
    sock.settimeout(PROBE_TIMEOUT_SECONDS)
    return sock


def _probe_http_connect(endpoint: ProxyEndpoint) -> ProxyConnectivityResult:
    with _open_socket(endpoint) as sock:
        headers = [
            f"CONNECT {PROBE_TARGET_HOST}:{PROBE_TARGET_PORT} HTTP/1.1",
            f"Host: {PROBE_TARGET_HOST}:{PROBE_TARGET_PORT}",
            "User-Agent: InstaCliOutbound/1.0",
            "Proxy-Connection: keep-alive",
        ]
        if endpoint.username:
            token = base64.b64encode(f"{endpoint.username}:{endpoint.password}".encode("utf-8")).decode("ascii")
            headers.append(f"Proxy-Authorization: Basic {token}")
        request = "\r\n".join(headers) + "\r\n\r\n"
        sock.sendall(request.encode("ascii"))
        response = sock.recv(4096).decode("iso-8859-1", errors="replace")

    first_line = response.splitlines()[0] if response.splitlines() else ""
    if " 200 " in first_line:
        return ProxyConnectivityResult(True, "proxy accepted HTTP CONNECT", endpoint=endpoint)
    if " 407 " in first_line:
        return ProxyConnectivityResult(
            False,
            "el proxy requiere autenticacion o rechazo el usuario/password",
            "proxy_auth_failed",
            endpoint,
        )
    if first_line:
        return ProxyConnectivityResult(
            False,
            f"el proxy respondio pero no permitio CONNECT a Instagram: {first_line}",
            "proxy_connect_rejected",
            endpoint,
        )
    return ProxyConnectivityResult(False, "el proxy cerro la conexion sin responder", "proxy_no_response", endpoint)


def _probe_socks5(endpoint: ProxyEndpoint) -> ProxyConnectivityResult:
    with _open_socket(endpoint) as sock:
        methods = [0x00]
        if endpoint.username:
            methods.append(0x02)
        sock.sendall(bytes([0x05, len(methods), *methods]))
        selected = sock.recv(2)
        if len(selected) != 2 or selected[0] != 0x05:
            return ProxyConnectivityResult(False, "el proxy no respondio como SOCKS5", "proxy_protocol_mismatch", endpoint)
        if selected[1] == 0xFF:
            return ProxyConnectivityResult(False, "el proxy SOCKS5 no acepto los metodos de autenticacion", "proxy_auth_failed", endpoint)
        if selected[1] == 0x02:
            username = endpoint.username.encode("utf-8")
            password = endpoint.password.encode("utf-8")
            if len(username) > 255 or len(password) > 255:
                return ProxyConnectivityResult(False, "usuario/password del proxy SOCKS5 demasiado largo", "proxy_auth_failed", endpoint)
            sock.sendall(bytes([0x01, len(username)]) + username + bytes([len(password)]) + password)
            auth_response = sock.recv(2)
            if len(auth_response) != 2 or auth_response[1] != 0x00:
                return ProxyConnectivityResult(False, "el proxy SOCKS5 rechazo usuario/password", "proxy_auth_failed", endpoint)

        target = PROBE_TARGET_HOST.encode("idna")
        sock.sendall(bytes([0x05, 0x01, 0x00, 0x03, len(target)]) + target + struct.pack("!H", PROBE_TARGET_PORT))
        response = sock.recv(10)
        if len(response) < 2 or response[0] != 0x05:
            return ProxyConnectivityResult(False, "el proxy SOCKS5 no respondio al CONNECT", "proxy_no_response", endpoint)
        if response[1] == 0x00:
            return ProxyConnectivityResult(True, "proxy accepted SOCKS5 CONNECT", endpoint=endpoint)
        return ProxyConnectivityResult(
            False,
            f"el proxy SOCKS5 rechazo la conexion a Instagram (codigo {response[1]})",
            "proxy_connect_rejected",
            endpoint,
        )


def _probe_socks4(endpoint: ProxyEndpoint) -> ProxyConnectivityResult:
    with _open_socket(endpoint) as sock:
        user_id = endpoint.username.encode("utf-8")
        host = PROBE_TARGET_HOST.encode("idna")
        request = (
            bytes([0x04, 0x01])
            + struct.pack("!H", PROBE_TARGET_PORT)
            + b"\x00\x00\x00\x01"
            + user_id
            + b"\x00"
            + host
            + b"\x00"
        )
        sock.sendall(request)
        response = sock.recv(8)
        if len(response) < 2:
            return ProxyConnectivityResult(False, "el proxy SOCKS4 no respondio al CONNECT", "proxy_no_response", endpoint)
        if response[1] == 0x5A:
            return ProxyConnectivityResult(True, "proxy accepted SOCKS4 CONNECT", endpoint=endpoint)
        return ProxyConnectivityResult(
            False,
            f"el proxy SOCKS4 rechazo la conexion a Instagram (codigo {response[1]})",
            "proxy_connect_rejected",
            endpoint,
        )


def _probe_sync(endpoint: ProxyEndpoint) -> ProxyConnectivityResult:
    try:
        if endpoint.protocol in {"http", "https"}:
            return _probe_http_connect(endpoint)
        if endpoint.protocol == "socks5":
            return _probe_socks5(endpoint)
        if endpoint.protocol == "socks4":
            return _probe_socks4(endpoint)
        return ProxyConnectivityResult(False, f"protocolo de proxy no soportado: {endpoint.protocol}", "proxy_protocol_unsupported", endpoint)
    except TimeoutError as error:
        return ProxyConnectivityResult(False, f"timeout conectando al proxy {endpoint.host}:{endpoint.port}: {error}", "proxy_timeout", endpoint)
    except OSError as error:
        return ProxyConnectivityResult(False, f"no se pudo conectar al proxy {endpoint.host}:{endpoint.port}: {error}", "proxy_unreachable", endpoint)


async def verify_proxy_connectivity(proxy: Optional[Dict[str, Any]]) -> ProxyConnectivityResult:
    endpoint = parse_proxy_endpoint(proxy)
    if endpoint is None:
        return ProxyConnectivityResult(False, "proxy incompleto: falta host, puerto o protocolo valido", "proxy_invalid")
    return await asyncio.to_thread(_probe_sync, endpoint)

