"""``MCP_MAIL_ENGINE_*`` settings."""

from __future__ import annotations

from zoneinfo import ZoneInfo

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class MailEngineSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="MCP_MAIL_ENGINE_", extra="ignore")

    enabled: bool = False
    # SQLite file for headers and attachment names. Never message bodies. Empty keeps everything in memory.
    cache_path: str = ""
    # Used for dates without an offset ("2026-12-21") and for the dates in results.
    timezone: str = "UTC"
    sync_seconds: int = Field(default=60, ge=15, le=600)
    # Newest messages indexed per folder (0 = all of them), and how many keep their body text in memory for search.
    max_messages: int = Field(default=0, ge=0)
    warm_bodies: int = Field(default=1000, ge=0, le=5000)
    file_test: bool = False  # temporary, see file_test.py
    body_cache_mb: int = Field(default=24, ge=1, le=512)

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except Exception:
            raise ValueError("MCP_MAIL_ENGINE_TIMEZONE is not a known timezone") from None
        return value

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)
