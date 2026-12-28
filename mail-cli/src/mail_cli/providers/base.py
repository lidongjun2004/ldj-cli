"""Abstract mailbox provider interface implemented by every mail provider."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path
from typing import Any

from mail_cli.errors import UnsupportedOperationError
from mail_cli.models import (
    AccountConfig,
    AttachmentInfo,
    DraftAttachment,
    FolderInfo,
    MessageDetail,
    MessageSummary,
    OutgoingMessage,
)


class MailProvider(ABC):
    """Unified mailbox provider contract (read + optional write operations)."""

    def __init__(self, account: AccountConfig) -> None:
        self.account = account

    @abstractmethod
    def check_connection(self) -> dict[str, Any]:
        """Verify credentials and remote connectivity without mutating mailbox state."""

    @abstractmethod
    def list_folders(self) -> list[FolderInfo]:
        """Return available mailbox folders."""

    @abstractmethod
    def list_messages(
        self,
        *,
        folder: str = "INBOX",
        unread: bool = False,
        since: datetime | None = None,
        limit: int = 20,
    ) -> list[MessageSummary]:
        """List messages in a folder, newest first."""

    @abstractmethod
    def search_messages(
        self,
        query: str,
        *,
        folder: str | None = None,
        since: datetime | None = None,
        limit: int = 20,
    ) -> list[MessageSummary]:
        """Search messages matching query text."""

    @abstractmethod
    def read_message(
        self,
        message_id: str,
        *,
        folder: str = "INBOX",
    ) -> MessageDetail:
        """Read full content and attachment metadata of one message without marking it read."""

    @abstractmethod
    def list_attachments(
        self,
        message_id: str,
        *,
        folder: str = "INBOX",
    ) -> list[AttachmentInfo]:
        """Return attachment metadata for one message."""

    @abstractmethod
    def download_attachments(
        self,
        message_id: str,
        save_dir: Path,
        *,
        folder: str = "INBOX",
    ) -> list[dict[str, Any]]:
        """Download non-inline attachments of one message into save_dir."""

    def get_attachment_payloads(
        self,
        message_id: str,
        *,
        folder: str = "INBOX",
    ) -> list[DraftAttachment]:
        """Load raw attachment bytes of a message (used for forwarding)."""
        raise UnsupportedOperationError(
            f"Provider {self.account.provider!r} does not support loading raw attachment payloads."
        )

    def resolve_special_folder(
        self,
        kind: str,
        *,
        override: str | None = None,
        live: bool = False,
    ) -> str:
        """Resolve drafts/sent/trash/archive folder name."""
        if override:
            return override
        defaults = {
            "drafts": "Drafts",
            "sent": "Sent",
            "trash": "Trash",
            "archive": "Archive",
        }
        return defaults.get(kind, kind.title())

    def send_message(
        self,
        msg: OutgoingMessage,
        *,
        save_sent: bool = False,
    ) -> dict[str, Any]:
        """Send an email via this provider."""
        raise UnsupportedOperationError(
            f"Provider {self.account.provider!r} does not support sending email yet."
        )

    def save_draft(
        self,
        msg: OutgoingMessage,
        *,
        folder: str | None = None,
    ) -> dict[str, Any]:
        """Save an email as a draft in the mailbox."""
        raise UnsupportedOperationError(
            f"Provider {self.account.provider!r} does not support saving drafts yet."
        )

    def mark_messages(
        self,
        message_ids: list[str],
        *,
        folder: str = "INBOX",
        read: bool | None = None,
        starred: bool | None = None,
    ) -> dict[str, Any]:
        """Update read/starred flags on one or more messages."""
        raise UnsupportedOperationError(
            f"Provider {self.account.provider!r} does not support marking messages yet."
        )

    def move_messages(
        self,
        message_ids: list[str],
        target_folder: str,
        *,
        folder: str = "INBOX",
    ) -> dict[str, Any]:
        """Move one or more messages to target_folder."""
        raise UnsupportedOperationError(
            f"Provider {self.account.provider!r} does not support moving messages yet."
        )

    def archive_messages(
        self,
        message_ids: list[str],
        *,
        folder: str = "INBOX",
        target_folder: str | None = None,
    ) -> dict[str, Any]:
        """Move one or more messages to the Archive folder."""
        raise UnsupportedOperationError(
            f"Provider {self.account.provider!r} does not support archiving messages yet."
        )

    def delete_messages(
        self,
        message_ids: list[str],
        *,
        folder: str = "INBOX",
        expunge: bool = False,
        trash_folder: str | None = None,
    ) -> dict[str, Any]:
        """Move messages to Trash or permanently expunge them when expunge=True."""
        raise UnsupportedOperationError(
            f"Provider {self.account.provider!r} does not support deleting messages yet."
        )
