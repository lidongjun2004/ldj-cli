"""Standard-library SMTP client and RFC 5322 MIME builder for mail-cli."""

from __future__ import annotations

import mimetypes
import smtplib
import ssl
from collections.abc import Callable
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Any

from mail_cli.errors import AuthError, ConfigError, ProviderError
from mail_cli.models import AccountConfig, OutgoingMessage
from mail_cli.presets import get_preset_for_account, resolve_smtp_settings

SmtpFactory = Callable[[str, int, str, float], Any]


def _default_smtp_factory(host: str, port: int, security: str, timeout: float) -> Any:
    if security == "ssl":
        ctx = ssl.create_default_context()
        return smtplib.SMTP_SSL(host=host, port=port, timeout=timeout, context=ctx)
    if security in {"starttls", "none"}:
        return smtplib.SMTP(host=host, port=port, timeout=timeout)
    raise ConfigError(f"Unsupported SMTP security mode: {security!r}")


def build_mime_message(msg: OutgoingMessage) -> EmailMessage:
    """Build an RFC 5322 / MIME EmailMessage from an OutgoingMessage.

    Note: Bcc recipients are intentionally omitted from message headers and passed
    only via SMTP envelope recipients (to_addrs).
    """
    mime = EmailMessage()
    mime["From"] = msg.sender
    if msg.to:
        mime["To"] = ", ".join(msg.to)
    if msg.cc:
        mime["Cc"] = ", ".join(msg.cc)
    mime["Subject"] = msg.subject
    mime["Date"] = formatdate(localtime=True)
    domain = msg.sender.split("@", 1)[1].strip("> ") if "@" in msg.sender else None
    mime["Message-ID"] = make_msgid(domain=domain)
    if msg.in_reply_to:
        mime["In-Reply-To"] = msg.in_reply_to
    if msg.references:
        mime["References"] = msg.references

    mime.set_content(msg.body, subtype="plain", charset="utf-8")

    for att in msg.attachments:
        raw = att.load_bytes()
        ctype = att.content_type
        if not ctype or ctype == "application/octet-stream":
            guessed, _ = mimetypes.guess_type(att.filename)
            ctype = guessed or "application/octet-stream"
        if "/" in ctype:
            maintype, subtype = ctype.split("/", 1)
        else:
            maintype, subtype = "application", "octet-stream"
        mime.add_attachment(raw, maintype=maintype, subtype=subtype, filename=att.filename)

    return mime


class SmtpClient:
    """Lightweight SMTP sender supporting SSL (465) and STARTTLS (587)."""

    def __init__(
        self,
        account: AccountConfig,
        *,
        smtp_factory: SmtpFactory | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.account = account
        self._smtp_factory = smtp_factory or _default_smtp_factory
        self.timeout = timeout

    def _format_auth_error(self, exc: Exception) -> str:
        preset = get_preset_for_account(self.account.preset, self.account.imap_host)
        label = preset.secret_label if preset else "SMTP 客户端授权码 / 专用密码"
        return (
            f"SMTP 认证失败（{exc}）。请确认已在邮箱网页端开启 SMTP 服务，"
            f"并使用「{label}」完成 `mail-cli auth login {self.account.name}`。"
        )

    def send(
        self,
        msg: OutgoingMessage,
        *,
        username: str,
        password: str,
    ) -> tuple[EmailMessage, dict[str, Any]]:
        """Send OutgoingMessage over SMTP and return (mime_message, result_metadata)."""
        recipients = msg.all_recipients()
        if not recipients:
            raise ConfigError("At least one recipient (--to, --cc, or --bcc) is required to send mail.")

        host, port, security = resolve_smtp_settings(self.account)
        mime_msg = build_mime_message(msg)

        try:
            client = self._smtp_factory(host, port, security, self.timeout)
        except Exception as exc:
            raise ProviderError(
                f"Failed to connect to SMTP server {host}:{port} ({security}): {exc}"
            ) from exc

        try:
            client.ehlo()
            if security == "starttls":
                ctx = ssl.create_default_context()
                client.starttls(context=ctx)
                client.ehlo()
            client.login(username, password)
            refused = client.send_message(mime_msg, from_addr=msg.sender, to_addrs=recipients)
        except smtplib.SMTPAuthenticationError as exc:
            raise AuthError(self._format_auth_error(exc)) from exc
        except smtplib.SMTPException as exc:
            raise ProviderError(f"SMTP error sending via {host}:{port}: {exc}") from exc
        except OSError as exc:
            raise ProviderError(f"Network error communicating with SMTP server {host}:{port}: {exc}") from exc
        finally:
            try:
                client.quit()
            except Exception:
                pass

        return mime_msg, {
            "smtp_host": host,
            "smtp_port": port,
            "smtp_security": security,
            "message_id_header": str(mime_msg.get("Message-ID", "")),
            "recipients": recipients,
            "refused": {k: list(v) for k, v in (refused or {}).items()},
        }
