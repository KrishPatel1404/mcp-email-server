"""Save drafts over the engine's open connection. Every permission check stays in ``SaveDraftService``."""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING, Any

from mcp_email_server.adapters.mutations import (
    ClassicMutationProvider,
    LocalMutationBackend,
    LocalMutationProjectionFactory,
    _bounded_mutation_call,
)
from mcp_email_server.application.metadata import RuntimeMode
from mcp_email_server.application.mutations import (
    AppendMutationOutcome,
    DraftAppendCommand,
    MutationAccountSnapshot,
    MutationProviderAccess,
    MutationProviderPurpose,
    SaveDraftService,
    SaveToMailboxCommand,
)
from mcp_email_server.emails.classic import (
    _append_message,
    _imap_effect_status,
    _message_requires_smtputf8,
    _prepare_imap_append,
    _quote_mailbox,
)

if TYPE_CHECKING:
    from mcp_email_server.mail_engine.engine import MailEngine

_SAVED_UID = re.compile(rb"APPENDUID\s+\d+\s+(\d+)", re.IGNORECASE)


class WarmDraftProvider(ClassicMutationProvider):
    """The classic provider, minus the two extra logins it needs to save one draft."""

    def __init__(self, classic: ClassicMutationProvider, engine: MailEngine) -> None:
        super().__init__(classic._handler, classic._fresh_authority)
        self._engine = engine

    async def find_drafts_mailbox(self) -> str:
        names = [folder.name for folder in self._engine.folders.values() if folder.role == "drafts"]
        return names[0] if len(names) == 1 else await super().find_drafts_mailbox()

    async def save_to_mailbox(
        self, command: SaveToMailboxCommand, account: MutationAccountSnapshot
    ) -> AppendMutationOutcome:
        if not isinstance(command, DraftAppendCommand):
            return await super().save_to_mailbox(command, account)
        self._guard(account, "draft", command)
        client = self._handler.incoming_client
        message = client.compose_message(
            list(command.recipients),
            command.subject,
            command.body,
            list(command.cc) or None,
            list(command.bcc) or None,
            command.html,
            list(command.attachments) or None,
            command.in_reply_to,
            command.references,
            include_bcc_header=True,
            sender_override=account.sender(command.from_address),
        )
        if _message_requires_smtputf8(message):
            # Needs a session setting that would change how the shared connection behaves.
            return await super().save_to_mailbox(command, account)
        message_id, mailbox = message["Message-Id"] or "saved", command.mailbox
        connection = await self._engine.spare_connection()

        async def work(imap: Any) -> AppendMutationOutcome:
            # This round trip finds a dead connection while it is still safe to reconnect and start again.
            mode = await _prepare_imap_append(imap, message)
            client._check_mutation_authority()
            try:
                response = await _append_message(
                    imap,
                    message,
                    mailbox=_quote_mailbox(mailbox, utf8=mode.session_utf8_enabled),
                    flags=r"(\Draft)",
                    mode=mode,
                )
            except (asyncio.CancelledError, Exception):
                # It may have been saved. Never raise here: the connection would retry and could save it twice.
                connection.drop()
                return AppendMutationOutcome("unknown", message_id, mailbox=mailbox, detail="append-unknown")
            if mode.session_utf8_enabled:
                connection.drop()
            status = _imap_effect_status(response)
            if status != "succeeded":
                detail = "append-rejected" if status == "failed" else "append-unknown"
                return AppendMutationOutcome(status, message_id, mailbox=mailbox, detail=detail)
            uids = [match[1].decode() for line in response.lines if (match := _SAVED_UID.search(bytes(line)))]
            return AppendMutationOutcome("succeeded", message_id, uid=uids[0] if uids else None, mailbox=mailbox)

        return await _bounded_mutation_call(connection.run(work))


class _WarmProviders:
    def __init__(self, backend: LocalMutationBackend, engine: MailEngine) -> None:
        self._backend = backend
        self._engine = engine

    def open(
        self, account_name: str, *, expected_mode: RuntimeMode, purpose: MutationProviderPurpose
    ) -> MutationProviderAccess:
        access = self._backend.open(account_name, expected_mode=expected_mode, purpose=purpose)
        assert isinstance(access.provider, ClassicMutationProvider)  # noqa: S101
        return MutationProviderAccess(account=access.account, provider=WarmDraftProvider(access.provider, self._engine))


def draft_service(engine: MailEngine) -> SaveDraftService:
    backend = LocalMutationBackend()
    return SaveDraftService(backend, _WarmProviders(backend, engine), LocalMutationProjectionFactory(backend))
