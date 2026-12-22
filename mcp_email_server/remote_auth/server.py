"""Wire the owner OAuth provider and IP gate into the FastMCP Streamable HTTP app."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Callable, Collection
from contextlib import asynccontextmanager

import anyio
import uvicorn
from loguru import logger
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import ProviderTokenVerifier
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.fastmcp import FastMCP
from pydantic import AnyHttpUrl
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mcp_email_server import yahoo_accounts
from mcp_email_server.config import get_settings
from mcp_email_server.mail_engine.settings import MailEngineSettings
from mcp_email_server.mail_engine.tools import ENGINE_TOOLS, MailTools
from mcp_email_server.remote_auth.ipgate import IPGate, OpenAIRanges
from mcp_email_server.remote_auth.provider import LOGIN_PATH, OwnerOAuthProvider
from mcp_email_server.remote_auth.settings import RemoteAuthSettings
from mcp_email_server.remote_auth.status_page import STATUS_PATH, StatusPage
from mcp_email_server.remote_auth.yahoo_connect import CALLBACK_PATH, CONNECT_PATH, YahooConnect
from mcp_email_server.runtime import close_application_runtime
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


def granted_mutations() -> set[str] | None:
    """Every mutation some account allows. None in managed mode, where the application decides per account."""
    settings = get_settings()
    if settings.mode != "legacy":
        return None
    granted: set[str] = set()
    for account in settings.emails:
        allowed = account.allowed_mutations if account.allowed_mutations is not None else settings.allowed_mutations
        granted.update(allowed)
    return granted


def mutations_granted() -> bool:
    """True when this deployment allows at least one mail mutation for some account."""
    return granted_mutations() != set()


def hide_write_tools(mcp: FastMCP, *, keep: Collection[str] = ()) -> list[str]:
    """Remove every write-capable tool from the advertised catalog. Returns removed names."""
    tools = getattr(getattr(mcp, "_tool_manager", None), "_tools", {})
    removed: list[str] = []
    for name in sorted(READ_ONLY_HIDDEN_TOOLS):
        if name in tools and name not in keep:
            mcp.remove_tool(name)
            removed.append(name)
    if removed:
        logger.info("Hid {} write tools from the catalog", len(removed))
    return removed


def connected_inbox() -> str:
    """The inbox this request's login belongs to. Comes from the checked token, never from the request itself."""
    token = get_access_token()
    if token is None or not token.subject or token.subject not in yahoo_accounts.inboxes():
        raise PermissionError("This connection has no inbox. Reconnect the plugin in ChatGPT and pick one.")
    return token.subject


def lock_to_inbox(mcp: FastMCP, tools: MailTools) -> None:
    """Every login only reaches its own inbox: bind the mail tools to it and drop everything else."""
    tools.bind(connected_inbox)
    catalog = mcp._tool_manager._tools
    keep = ENGINE_TOOLS | {"get_test_file"} if tools.settings.file_test else ENGINE_TOOLS
    for name in [name for name in catalog if name not in keep]:
        mcp.remove_tool(name)
    for tool in catalog.values():
        tool.parameters.get("properties", {}).pop("account_name", None)
    mcp._resource_manager._resources.clear()
    mcp._resource_manager._templates.clear()
    logger.info("Several inboxes: each login is locked to its own ({} connected)", len(yahoo_accounts.inboxes()))


def configure_auth(mcp: FastMCP, settings: RemoteAuthSettings) -> OwnerOAuthProvider:
    """Turn on the SDK's built-in OAuth routes with a single-owner provider."""
    provider = OwnerOAuthProvider(settings, inboxes=yahoo_accounts.inboxes if yahoo_accounts.enabled() else None)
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
    on_connected: Callable[[], None] | None = None,
) -> YahooConnect | None:
    """Register the Yahoo connect routes when enabled."""
    if not yahoo_settings.enabled or not yahoo_settings.pages:
        return None
    connect = YahooConnect(settings, provider, yahoo_settings, on_connected=on_connected)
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
    on_connected: Callable[[], None] | None = None,
) -> ASGIApp:
    provider = configure_auth(mcp, settings)
    if yahoo_settings is not None:
        configure_yahoo(mcp, settings, provider, yahoo_settings, on_connected)
    pages = yahoo_settings is not None and yahoo_settings.pages
    return IPGate(mcp.streamable_http_app(), settings, ranges, yahoo_pages=pages)


class RequestTimer:
    """Log how long each MCP request took. Method, path, status and duration only."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] != "/mcp":
            await self._app(scope, receive, send)
            return
        started = time.perf_counter()
        status = 0

        async def watch(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self._app(scope, receive, watch)
        finally:
            logger.info("http {} /mcp {} {:.0f}ms", scope["method"], status, (time.perf_counter() - started) * 1000)


def configure_mail_engine(
    mcp: FastMCP, settings: MailEngineSettings, granted: Collection[str] | None
) -> MailTools | None:
    """Swap in the fast mail tools when enabled."""
    if not settings.enabled:
        return None
    tools = MailTools(settings)
    tools.register(mcp, drafts=granted is None or "draft" in granted)
    # ChatGPT opens a new session for every call. Without sessions each call is one request instead of four.
    mcp.settings.stateless_http = True
    mcp.settings.json_response = True

    @asynccontextmanager
    async def shared_lifespan(_server: object) -> AsyncIterator[dict[str, object]]:
        yield {}  # stateless requests must not tear down the shared runtime; serve() closes it

    mcp._mcp_server.lifespan = shared_lifespan
    logger.info("Mail engine on")
    return tools


async def serve(mcp: FastMCP, settings: RemoteAuthSettings, host: str, port: int) -> None:
    granted = granted_mutations()
    if not granted and granted is not None:
        hide_write_tools(mcp)
    elif granted == {"draft"}:
        hide_write_tools(mcp, keep={"save_draft"})
    mail_tools = configure_mail_engine(mcp, MailEngineSettings(), granted)
    if yahoo_accounts.enabled():
        if mail_tools is None:
            raise ValueError("MCP_YAHOO_MULTI_ACCOUNT needs MCP_MAIL_ENGINE_ENABLED=1")
        lock_to_inbox(mcp, mail_tools)
    yahoo_settings = YahooConnectSettings()
    if mail_tools is not None and yahoo_settings.pages:
        mcp.custom_route(STATUS_PATH, methods=["GET"])(StatusPage(mail_tools).page)
    ranges = OpenAIRanges(settings.openai_ranges_url)
    on_connected = mail_tools.accounts_changed if mail_tools else None
    app = build_app(mcp, settings, ranges, yahoo_settings, on_connected)
    config = uvicorn.Config(
        RequestTimer(app) if mail_tools else app,
        host=host,
        port=port,
        log_level=mcp.settings.log_level.lower(),
        proxy_headers=False,  # the IP gate reads X-Real-IP itself, only from trusted proxies
        server_header=False,
    )
    logger.info("Remote auth on: issuer {}, resource {}", settings.base_url, settings.resource_url)
    async with anyio.create_task_group() as tg:
        tg.start_soon(ranges.run_forever, settings.openai_refresh_seconds, settings.openai_retry_seconds)
        if mail_tools:
            tg.start_soon(mail_tools.run_forever)
        await uvicorn.Server(config).serve()
        tg.cancel_scope.cancel()
    if mail_tools:
        await mail_tools.aclose()
        await close_application_runtime()
