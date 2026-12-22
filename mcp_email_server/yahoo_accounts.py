"""Fork-only: several Yahoo inboxes on one server (``MCP_YAHOO_MULTI_ACCOUNT=1``).

The token directory is the list of inboxes: one file per inbox, written by the connect page. The account from the
environment is the first inbox and the template (host, port, policy) for the others. Ids are opaque, so they can go in
logs and tokens without showing an address.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from mcp_email_server import yahoo_tokens
from mcp_email_server.yahoo_oauth import YahooConnectSettings

if TYPE_CHECKING:
    from mcp_email_server.config import EmailSettings

MAX_INBOXES = 10
_ADDRESS = re.compile(r"[a-z0-9._%+-]{1,64}@[a-z0-9-]+(?:\.[a-z0-9-]+)+")


class _Switch(BaseSettings):
    """Only what is needed to know whether the feature is on. Read on every call, so it stays small."""

    model_config = SettingsConfigDict(env_prefix="MCP_", extra="ignore", hide_input_in_errors=True)

    yahoo_enabled: bool = False
    yahoo_multi_account: bool = False
    first_address: str = Field(default="", validation_alias="MCP_XOAUTH2_USER")


def enabled() -> bool:
    switch = _Switch()
    return switch.yahoo_enabled and switch.yahoo_multi_account


def clean_address(value: str) -> str | None:
    """A lower-case email address, or None when it isn't one."""
    address = value.strip().lower()
    return address if len(address) <= 254 and _ADDRESS.fullmatch(address) else None


def inboxes() -> dict[str, str]:
    """Every inbox as ``{account id: address}``. The environment's account comes first."""
    switch = _Switch()
    found: dict[str, str] = {}
    if switch.first_address:
        found[yahoo_tokens.current_account_name()] = switch.first_address.casefold()
    token_dir = YahooConnectSettings().token_dir
    for path in sorted(Path(token_dir).glob("*.json")):
        if path.stem in found or not yahoo_tokens.ACCOUNT_PATTERN.fullmatch(path.stem):
            continue
        record = yahoo_tokens.load(token_dir, path.stem)
        if record is not None and record.user.casefold() not in found.values():
            found[path.stem] = record.user.casefold()
    return found


def account_id(address: str) -> str:
    """The id of a known inbox, or the one a new inbox will get."""
    address = address.casefold()
    for name, known in inboxes().items():
        if known == address:
            return name
    return f"inbox-{hashlib.sha256(address.encode()).hexdigest()[:12]}"


def add_to(emails: list[EmailSettings]) -> None:
    """Add every connected inbox to the runtime settings, copied from the environment's account."""
    if not enabled():
        return
    first = next((account for account in emails if account.account_name == yahoo_tokens.current_account_name()), None)
    if first is None:
        return
    names = {account.account_name for account in emails}
    for name, address in inboxes().items():
        if name not in names:
            emails.append(
                first.model_copy(
                    deep=True,
                    update={
                        "account_name": name,
                        "full_name": address.partition("@")[0],
                        "email_address": address,
                        "incoming": first.incoming.model_copy(update={"user_name": address}),
                        "outgoing": None,
                        "allowed_from_addresses": (),
                    },
                )
            )
