"""Wire the owner OAuth provider and IP gate into the FastMCP Streamable HTTP app."""

from __future__ import annotations

import anyio
import uvicorn
from loguru import logger
from mcp.server.auth.provider import ProviderTokenVerifier
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.fastmcp import FastMCP
from pydantic import AnyHttpUrl
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp

from mcp_email_server.config import get_settings
from mcp_email_server.remote_auth.ipgate import IPGate, OpenAIRanges
from mcp_email_server.remote_auth.provider import LOGIN_PATH, OwnerOAuthProvider
from mcp_email_server.remote_auth.settings import RemoteAuthSettings
from mcp_email_server.remote_auth.yahoo_connect import CALLBACK_PATH, CONNECT_PATH, YahooConnect
from mcp_email_server.yahoo_oauth import YahooConnectSettings

# Tools that change mail, write files, or run raw protocol commands. Hidden when the
# deployment grants no mutations, so a prompt-injected model cannot even try them.
READ_ONLY_HIDDEN_TOOLS = frozenset({
    "send_email",
    "forward_email",
    "save_to_mailbox",
    "save_draft",
    "delete_emails",
    "set_email_flags",
    "set_email_tags",
    "mark_emails_as_read",
    "move_emails",
    "archive_emails",
    "create_mailbox",
    "download_attachment",
    "email_command",
})


def mutations_granted() -> bool:
    """True when this deployment allows at least one mail mutation for some account."""
    settings = get_settings()
    if settings.mode != "legacy":
        # Managed policies are enforced per account by the application; keep tools listed.
        return True
    for account in settings.emails:
        allowed = account.allowed_mutations if account.allowed_mutations is not None else settings.allowed_mutations
        if allowed:
            return True
    return False


def hide_write_tools(mcp: FastMCP) -> list[str]:
    """Remove every write-capable tool from the advertised catalog. Returns removed names."""
    tools = getattr(getattr(mcp, "_tool_manager", None), "_tools", {})
    removed: list[str] = []
    for name in sorted(READ_ONLY_HIDDEN_TOOLS):
        if name in tools:
            mcp.remove_tool(name)
            removed.append(name)
    if removed:
        logger.info("Read-only mode: hid {} write tools from the catalog", len(removed))
    return removed


def configure_auth(mcp: FastMCP, settings: RemoteAuthSettings) -> OwnerOAuthProvider:
    """Turn on the SDK's built-in OAuth routes with a single-owner provider."""
    provider = OwnerOAuthProvider(settings)
    scopes = settings.scope.split()
    mcp.settings.auth = AuthSettings(
        issuer_url=AnyHttpUrl(settings.base_url),
        resource_server_url=AnyHttpUrl(settings.resource_url),
        required_scopes=scopes,
        validate_token_resource=True,
        client_registration_options=ClientRegistrationOptions(
            enabled=False, valid_scopes=scopes, default_scopes=scopes
        ),
        revocation_options=RevocationOptions(enabled=False),
    )
    # FastMCP only accepts these in __init__; the server object is created at import time upstream.
    mcp._auth_server_provider = provider
    mcp._token_verifier = ProviderTokenVerifier(provider)

    async def login(request: Request) -> Response:
        if request.method == "POST":
            return await provider.login_submit(request)
        return await provider.login_page(request)

    mcp.custom_route(LOGIN_PATH, methods=["GET", "POST"])(login)
    return provider


def configure_yahoo(
    mcp: FastMCP,
    settings: RemoteAuthSettings,
    provider: OwnerOAuthProvider,
    yahoo_settings: YahooConnectSettings,
) -> YahooConnect | None:
    """Register the Yahoo connect routes when enabled."""
    if not yahoo_settings.enabled:
        return None
    connect = YahooConnect(settings, provider, yahoo_settings)
    mcp.custom_route(CONNECT_PATH, methods=["GET"])(connect.page)
    mcp.custom_route(CONNECT_PATH, methods=["POST"])(connect.submit)
    mcp.custom_route(CALLBACK_PATH, methods=["POST"])(connect.callback)
    logger.info("Yahoo connect page enabled ({})", CONNECT_PATH)
    return connect


def build_app(
    mcp: FastMCP,
    settings: RemoteAuthSettings,
    ranges: OpenAIRanges,
    yahoo_settings: YahooConnectSettings | None = None,
) -> ASGIApp:
    provider = configure_auth(mcp, settings)
    if yahoo_settings is not None:
        configure_yahoo(mcp, settings, provider, yahoo_settings)
    return IPGate(mcp.streamable_http_app(), settings, ranges)


async def serve(mcp: FastMCP, settings: RemoteAuthSettings, host: str, port: int) -> None:
    if not mutations_granted():
        hide_write_tools(mcp)
    ranges = OpenAIRanges(settings.openai_ranges_url)
    app = build_app(mcp, settings, ranges, YahooConnectSettings())  # type: ignore[call-arg]
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level=mcp.settings.log_level.lower(),
        proxy_headers=False,  # the IP gate reads X-Real-IP itself, only from trusted proxies
        server_header=False,
    )
    logger.info("Remote auth on: issuer {}, resource {}", settings.base_url, settings.resource_url)
    async with anyio.create_task_group() as tg:
        tg.start_soon(ranges.run_forever, settings.openai_refresh_seconds, settings.openai_retry_seconds)
        await uvicorn.Server(config).serve()
        tg.cancel_scope.cancel()
