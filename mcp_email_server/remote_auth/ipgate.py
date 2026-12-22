"""ASGI IP gate: OpenAI-only for MCP/token calls, private ranges only for the login page.

Default deny: any path not listed below gets 404 without reaching the app.
"""

from __future__ import annotations

import ipaddress
import json
import urllib.request
from collections.abc import Callable, Iterable
from typing import Any

import anyio
from loguru import logger
from starlette.types import ASGIApp, Receive, Scope, Send

from mcp_email_server.remote_auth.settings import IPNetwork, RemoteAuthSettings

OPENAI_PATHS = frozenset({"/mcp", "/token", "/revoke"})
YAHOO_PATHS = frozenset({"/yahoo/connect", "/yahoo/connect/callback", "/yahoo/status"})
LOGIN_PATHS = frozenset({"/authorize", "/login"}) | YAHOO_PATHS
PUBLIC_PREFIX = "/.well-known/"
MAX_RANGES_BYTES = 2 * 1024 * 1024
MIN_IPV4_PREFIX = 16
MIN_IPV6_PREFIX = 32
FORWARDING_HEADERS = frozenset({b"x-real-ip", b"x-forwarded-for", b"forwarded"})

PathClass = str  # "openai" | "login" | "public" | "unknown"


def classify(path: str) -> PathClass:
    normalized = path.rstrip("/") or "/"
    if normalized in OPENAI_PATHS:
        return "openai"
    if normalized in LOGIN_PATHS:
        return "login"
    if path.startswith(PUBLIC_PREFIX):
        return "public"
    return "unknown"


def creation_time(payload: bytes) -> str | None:
    try:
        value = json.loads(payload).get("creationTime")
    except (ValueError, AttributeError):
        return None
    return value[:64] if isinstance(value, str) else None


def parse_openai_ranges(payload: bytes) -> list[IPNetwork]:
    """Parse chatgpt-connectors.json. Raises ValueError on anything suspicious."""
    if len(payload) > MAX_RANGES_BYTES:
        raise ValueError("OpenAI range list too large")
    data = json.loads(payload)
    prefixes = data.get("prefixes") if isinstance(data, dict) else None
    if not isinstance(prefixes, list) or not prefixes:
        raise ValueError("no prefixes in OpenAI range list")
    networks: list[IPNetwork] = []
    for entry in prefixes:
        if not isinstance(entry, dict):
            raise ValueError("bad prefix entry")  # noqa: TRY004
        raw = entry.get("ipv4Prefix") or entry.get("ipv6Prefix")
        if not isinstance(raw, str):
            raise ValueError("bad prefix entry")  # noqa: TRY004
        network = ipaddress.ip_network(raw, strict=False)
        too_broad = MIN_IPV4_PREFIX if network.version == 4 else MIN_IPV6_PREFIX
        if network.prefixlen < too_broad:
            raise ValueError(f"refusing overly broad prefix {network}")
        networks.append(network)
    return networks


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise ValueError(f"refusing redirect ({code}) for OpenAI range list")


def _fetch(url: str) -> bytes:
    if not url.startswith("https://"):
        raise ValueError("OpenAI range URL must be https")
    request = urllib.request.Request(url, headers={"User-Agent": "mcp-email-server-ipgate"})  # noqa: S310
    opener = urllib.request.build_opener(_NoRedirect)
    with opener.open(request, timeout=20) as response:
        return response.read(MAX_RANGES_BYTES + 1)


class OpenAIRanges:
    """Holds the last good OpenAI range list. Empty until the first successful fetch (fail closed)."""

    def __init__(self, url: str, fetch: Callable[[str], bytes] = _fetch) -> None:
        self.url = url
        self._fetch = fetch
        self.networks: list[IPNetwork] = []
        self.creation_time: str | None = None

    async def refresh(self) -> bool:
        try:
            payload = await anyio.to_thread.run_sync(self._fetch, self.url)
            networks = parse_openai_ranges(payload)
        except Exception as exc:
            logger.warning("OpenAI IP range refresh failed, keeping {} known ranges: {}", len(self.networks), exc)
            return False
        created = creation_time(payload)
        if not self.networks:
            logger.info("Loaded {} OpenAI IP ranges (list created {})", len(networks), created)
        elif created != self.creation_time or set(networks) != set(self.networks):
            added = len(set(networks) - set(self.networks))
            removed = len(set(self.networks) - set(networks))
            logger.warning(
                "OpenAI IP ranges changed (list created {} -> {}): {} total, {} added, {} removed",
                self.creation_time,
                created,
                len(networks),
                added,
                removed,
            )
        self.networks = networks
        self.creation_time = created
        return True

    async def run_forever(self, refresh_seconds: int, retry_seconds: int) -> None:
        while True:
            ok = await self.refresh()
            await anyio.sleep(refresh_seconds if ok else retry_seconds)


def _in_any(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, networks: Iterable[IPNetwork]) -> bool:
    return any(ip in network for network in networks)


class IPGate:
    def __init__(
        self, app: ASGIApp, settings: RemoteAuthSettings, ranges: OpenAIRanges, *, yahoo_pages: bool = True
    ) -> None:
        self.app = app
        self.yahoo_pages = yahoo_pages
        self.ranges = ranges
        self.login_networks = settings.login_networks
        self.extra_mcp_networks = settings.extra_mcp_networks
        self.trusted_proxies = settings.trusted_proxy_ips

    def client_ip(self, scope: Scope) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
        client = scope.get("client")
        if not client:
            return None
        try:
            peer = ipaddress.ip_address(client[0])
        except ValueError:
            return None
        headers: list[tuple[bytes, bytes]] = scope.get("headers", [])
        if str(peer) not in self.trusted_proxies:
            # Forwarding headers from an untrusted peer mean a proxy we don't know about
            # (or a spoof attempt): fail closed instead of trusting the proxy's own IP.
            if any(k in FORWARDING_HEADERS for k, _ in headers):
                return None
            return peer
        values = [v for k, v in headers if k == b"x-real-ip"]
        if len(values) != 1:
            return None
        try:
            return ipaddress.ip_address(values[0].decode("ascii").strip())
        except (ValueError, UnicodeDecodeError):
            return None

    def classify(self, path: str) -> PathClass:
        """Pages that are turned off look like any other unknown path, from everywhere."""
        off = not self.yahoo_pages and path.rstrip("/") in YAHOO_PATHS
        return "unknown" if off else classify(path)

    def allowed(self, path: str, ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None) -> bool:
        kind = self.classify(path)
        if kind == "public":
            return True
        if ip is None:
            return False
        if kind == "openai":
            return _in_any(ip, self.ranges.networks) or _in_any(ip, self.extra_mcp_networks)
        if kind == "login":
            return _in_any(ip, self.login_networks)
        return False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        path: str = scope.get("path", "")
        ip = self.client_ip(scope)
        if self.allowed(path, ip):
            await self.app(scope, receive, send)
            return
        status = 404 if self.classify(path) == "unknown" else 403
        logger.info("IP gate denied {} {} from {}", scope.get("method", ""), path, ip)
        await _deny(send, status, scope["type"])


async def _deny(send: Send, status: int, kind: Any) -> None:
    if kind == "websocket":
        await send({"type": "websocket.close", "code": 1008})
        return
    body = b'{"error":"forbidden"}' if status == 403 else b'{"error":"not_found"}'
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
    })
    await send({"type": "http.response.body", "body": body})
