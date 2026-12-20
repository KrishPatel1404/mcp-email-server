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

from mcp_email_server.remote_auth.ipgate import IPGate, OpenAIRanges
from mcp_email_server.remote_auth.provider import LOGIN_PATH, OwnerOAuthProvider
from mcp_email_server.remote_auth.settings import RemoteAuthSettings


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


def build_app(mcp: FastMCP, settings: RemoteAuthSettings, ranges: OpenAIRanges) -> ASGIApp:
    configure_auth(mcp, settings)
    return IPGate(mcp.streamable_http_app(), settings, ranges)


async def serve(mcp: FastMCP, settings: RemoteAuthSettings, host: str, port: int) -> None:
    ranges = OpenAIRanges(settings.openai_ranges_url)
    app = build_app(mcp, settings, ranges)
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
