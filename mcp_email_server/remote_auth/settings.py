"""Environment configuration for remote OAuth + IP gate (prefix ``MCP_REMOTE_``)."""

from __future__ import annotations

import ipaddress
from typing import Literal

from pydantic import AnyHttpUrl, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

DEFAULT_OPENAI_RANGES_URL = "https://openai.com/chatgpt-connectors.json"
MIN_SECRET_LENGTH = 16


def split_csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def parse_networks(value: str) -> list[IPNetwork]:
    return [ipaddress.ip_network(item, strict=False) for item in split_csv(value)]


class RemoteAuthSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="MCP_REMOTE_", extra="ignore", hide_input_in_errors=True)

    public_url: AnyHttpUrl = Field(description="Public base URL, e.g. https://mail-mcp.example.com")
    owner_password: SecretStr = Field(description="The one password the login page accepts.")
    client_id: str = Field(min_length=8)
    client_secret: SecretStr
    client_auth_method: Literal["client_secret_post", "client_secret_basic"] = "client_secret_post"
    redirect_uris: str = Field(description="Comma-separated exact redirect URIs (the one ChatGPT shows).")
    scope: str = "mail"

    login_allowed_cidrs: str = Field(
        description="Comma-separated CIDRs where the login page works, e.g. your LAN /24 + 100.64.0.0/10."
    )
    trusted_proxies: str = Field(description="Comma-separated reverse proxy IPs whose X-Real-IP is trusted.")
    openai_ranges_url: str = DEFAULT_OPENAI_RANGES_URL
    openai_refresh_seconds: int = Field(default=3_600, ge=300)
    openai_retry_seconds: int = Field(default=300, ge=30)
    extra_mcp_cidrs: str = Field(default="", description="Extra CIDRs allowed on /mcp and /token (testing only).")

    access_token_ttl: int = Field(default=3_600, ge=60, le=86_400)
    refresh_token_ttl: int = Field(default=30 * 86_400, ge=3_600)
    auth_code_ttl: int = Field(default=300, ge=30, le=600)
    login_ttl: int = Field(default=600, ge=60, le=3_600)
    logins_path: str = Field(default="", description="File that keeps ChatGPT logged in across restarts (hashed).")
    lockout_attempts: int = Field(default=5, ge=1)
    lockout_seconds: int = Field(default=900, ge=60)

    @field_validator("owner_password", "client_secret")
    @classmethod
    def _long_secret(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value()) < MIN_SECRET_LENGTH:
            raise ValueError(f"must be at least {MIN_SECRET_LENGTH} characters")
        return value

    @field_validator("login_allowed_cidrs", "extra_mcp_cidrs")
    @classmethod
    def _valid_cidrs(cls, value: str) -> str:
        parse_networks(value)
        return value

    @field_validator("trusted_proxies")
    @classmethod
    def _valid_ips(cls, value: str) -> str:
        for item in split_csv(value):
            ipaddress.ip_address(item)
        return value

    @model_validator(mode="after")
    def _check(self) -> RemoteAuthSettings:
        if self.public_url.scheme != "https" and self.public_url.host not in {"localhost", "127.0.0.1"}:
            raise ValueError("public_url must be https (except localhost for testing)")
        if not split_csv(self.redirect_uris):
            raise ValueError("redirect_uris must list at least one URI")
        if not split_csv(self.trusted_proxies):
            raise ValueError("trusted_proxies must list the reverse proxy IP")
        if not split_csv(self.login_allowed_cidrs):
            raise ValueError("login_allowed_cidrs must list at least one CIDR")
        return self

    @property
    def base_url(self) -> str:
        return str(self.public_url).rstrip("/")

    @property
    def resource_url(self) -> str:
        return f"{self.base_url}/mcp"

    @property
    def redirect_uri_list(self) -> list[str]:
        return split_csv(self.redirect_uris)

    @property
    def login_networks(self) -> list[IPNetwork]:
        return parse_networks(self.login_allowed_cidrs)

    @property
    def extra_mcp_networks(self) -> list[IPNetwork]:
        return parse_networks(self.extra_mcp_cidrs)

    @property
    def trusted_proxy_ips(self) -> set[str]:
        return {str(ipaddress.ip_address(item)) for item in split_csv(self.trusted_proxies)}
