"""Unified data models shared across mail providers."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


@dataclass(slots=True)
class AccountConfig:
    """Non-secret account metadata stored in ~/.config/mail-cli/accounts.json."""

    name: str
    provider: str  # "msgraph" | "imap"
    email: str
    default: bool = False
    preset: str | None = None
    # IMAP fields
    imap_host: str | None = None
    imap_port: int = 993
    imap_use_ssl: bool = True
    imap_send_id: bool = False
    # SMTP fields (optional; auto-derived from preset/imap_host when omitted)
    smtp_host: str | None = None
    smtp_port: int | None = None
    smtp_security: str | None = None  # "ssl" | "starttls" | "none"
    # Microsoft Graph fields
    msgraph_client_id: str | None = None
    msgraph_tenant: str = "common"
    msgraph_scopes: list[str] = field(
        default_factory=lambda: ["offline_access", "User.Read", "Mail.ReadWrite", "Mail.Send"]
    )
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AccountConfig:
        scopes = data.get("msgraph_scopes")
        if not isinstance(scopes, list) or not scopes:
            scopes = ["offline_access", "User.Read", "Mail.ReadWrite", "Mail.Send"]
        raw_smtp_port = data.get("smtp_port")
        smtp_port = int(raw_smtp_port) if raw_smtp_port is not None else None
        raw_smtp_sec = data.get("smtp_security")
        smtp_security = str(raw_smtp_sec).strip().lower() if raw_smtp_sec else None
        return cls(
            name=str(data["name"]),
            provider=str(data["provider"]),
            email=str(data["email"]),
            default=bool(data.get("default", False)),
            preset=data.get("preset"),
            imap_host=data.get("imap_host"),
            imap_port=int(data.get("imap_port", 993)),
            imap_use_ssl=bool(data.get("imap_use_ssl", True)),
            imap_send_id=bool(data.get("imap_send_id", False)),
            smtp_host=data.get("smtp_host"),
            smtp_port=smtp_port,
            smtp_security=smtp_security,
            msgraph_client_id=data.get("msgraph_client_id"),
            msgraph_tenant=str(data.get("msgraph_tenant", "common")),
            msgraph_scopes=[str(s) for s in scopes],
            created_at=str(data.get("created_at", "")),
        )


@dataclass(slots=True)
class EmailAddress:
    """Normalized email address entry."""

    address: str
    name: str = ""

    def format(self) -> str:
        if self.name and self.address:
            return f"{self.name} <{self.address}>"
        return self.address or self.name

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "address": self.address}


@dataclass(slots=True)
class FolderInfo:
    """Unified mail folder representation."""

    id: str
    name: str
    display_name: str
    total_count: int | None = None
    unread_count: int | None = None
    flags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class AttachmentInfo:
    """Unified attachment metadata."""

    id: str
    filename: str
    content_type: str
    size: int
    is_inline: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class DraftAttachment:
    """Attachment to be included in an outgoing email or draft."""

    filename: str
    content_type: str = "application/octet-stream"
    path: Path | None = None
    data: bytes | None = None
    size: int = 0

    def load_bytes(self) -> bytes:
        if self.data is not None:
            return self.data
        if self.path is not None:
            return self.path.read_bytes()
        return b""

    def to_preview_dict(self) -> dict[str, Any]:
        actual_size = self.size
        if actual_size == 0:
            if self.data is not None:
                actual_size = len(self.data)
            elif self.path is not None and self.path.exists():
                actual_size = self.path.stat().st_size
        return {
            "filename": self.filename,
            "content_type": self.content_type,
            "size": actual_size,
            "source": str(self.path) if self.path is not None else "inline_bytes",
        }


@dataclass(slots=True)
class OutgoingMessage:
    """Structured outgoing message used for send, reply, forward, and draft save."""

    sender: str
    to: list[str] = field(default_factory=list)
    cc: list[str] = field(default_factory=list)
    bcc: list[str] = field(default_factory=list)
    subject: str = ""
    body: str = ""
    in_reply_to: str = ""
    references: str = ""
    attachments: list[DraftAttachment] = field(default_factory=list)

    def all_recipients(self) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for group in (self.to, self.cc, self.bcc):
            for addr in group:
                cleaned = addr.strip()
                key = cleaned.lower()
                if cleaned and key not in seen:
                    seen.add(key)
                    result.append(cleaned)
        return result

    def to_preview_dict(self) -> dict[str, Any]:
        body_excerpt = self.body if len(self.body) <= 240 else self.body[:240] + "…"
        return {
            "from": self.sender,
            "to": list(self.to),
            "cc": list(self.cc),
            "bcc": list(self.bcc),
            "subject": self.subject,
            "in_reply_to": self.in_reply_to or None,
            "references": self.references or None,
            "body_length": len(self.body),
            "body_preview": body_excerpt,
            "attachments": [att.to_preview_dict() for att in self.attachments],
        }


@dataclass(slots=True)
class MessageSummary:
    """Compact message item returned by list and search."""

    id: str
    account: str
    folder: str
    subject: str
    sender: EmailAddress
    to: list[EmailAddress] = field(default_factory=list)
    date: str = ""
    is_read: bool = True
    has_attachments: bool = False
    snippet: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "account": self.account,
            "folder": self.folder,
            "subject": self.subject,
            "sender": self.sender.to_dict(),
            "to": [addr.to_dict() for addr in self.to],
            "date": self.date,
            "is_read": self.is_read,
            "has_attachments": self.has_attachments,
            "snippet": self.snippet,
        }


@dataclass(slots=True)
class MessageDetail:
    """Full message representation returned by read."""

    id: str
    account: str
    folder: str
    subject: str
    sender: EmailAddress
    to: list[EmailAddress] = field(default_factory=list)
    cc: list[EmailAddress] = field(default_factory=list)
    reply_to: list[EmailAddress] = field(default_factory=list)
    date: str = ""
    is_read: bool = True
    message_id_header: str = ""
    references_header: str = ""
    body_text: str = ""
    body_markdown: str = ""
    body_html: str = ""
    attachments: list[AttachmentInfo] = field(default_factory=list)

    def to_dict(self, *, body_format: str = "text") -> dict[str, Any]:
        body = self.body_markdown if body_format == "markdown" else self.body_text
        return {
            "id": self.id,
            "account": self.account,
            "folder": self.folder,
            "subject": self.subject,
            "sender": self.sender.to_dict(),
            "to": [addr.to_dict() for addr in self.to],
            "cc": [addr.to_dict() for addr in self.cc],
            "reply_to": [addr.to_dict() for addr in self.reply_to],
            "date": self.date,
            "is_read": self.is_read,
            "message_id_header": self.message_id_header,
            "references_header": self.references_header,
            "body_format": body_format,
            "body": body,
            "attachments": [att.to_dict() for att in self.attachments],
        }
