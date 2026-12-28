"""IMAP SSL + SMTP provider supporting 163/126/Gmail/QQ/BUAA/Outlook and custom servers."""

from __future__ import annotations

import imaplib
import re
import ssl
import time
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mail_cli import __version__
from mail_cli.config import ConfigStore
from mail_cli.errors import AuthError, ConfigError, NotFoundError, ProviderError
from mail_cli.mime_utils import (
    decode_imap_utf7,
    encode_imap_utf7,
    make_snippet,
    parse_raw_email,
    resolve_unique_path,
)
from mail_cli.models import (
    AccountConfig,
    AttachmentInfo,
    DraftAttachment,
    FolderInfo,
    MessageDetail,
    MessageSummary,
    OutgoingMessage,
)
from mail_cli.presets import get_preset_for_account
from mail_cli.providers.base import MailProvider
from mail_cli.smtp_client import SmtpClient, SmtpFactory, build_mime_message

# Register RFC 2971 IMAP ID command so imaplib allows sending it (Coremail / NetEase 163 & 126 / BUAA).
if "ID" not in imaplib.Commands:
    imaplib.Commands["ID"] = ("NONAUTH", "AUTH", "SELECTED")

_LIST_LINE_RE = re.compile(
    rb'^\((?P<flags>[^)]*)\)\s+(?P<delim>"(?:\\.|[^"])*"|NIL)\s+(?P<name>.+)$'
)
_UID_RE = re.compile(rb"\bUID\s+(\d+)\b", re.IGNORECASE)
_FLAGS_RE = re.compile(rb"FLAGS\s+\(([^)]*)\)", re.IGNORECASE)
_STATUS_RE = re.compile(rb"MESSAGES\s+(\d+)|UNSEEN\s+(\d+)", re.IGNORECASE)
_APPENDUID_RE = re.compile(rb"APPENDUID\s+(\d+)\s+(\d+)", re.IGNORECASE)
_INVISIBLE_CHARS_RE = re.compile(r"[\r\n\u200b\u200c\u200d\ufeff]")

_SPECIAL_USE_FLAG_MAP: dict[str, str] = {
    "drafts": "\\drafts",
    "sent": "\\sent",
    "trash": "\\trash",
    "archive": "\\archive",
}

_FALLBACK_SPECIAL_FOLDERS: dict[str, tuple[str, ...]] = {
    "drafts": ("Drafts", "草稿箱", "[Gmail]/Drafts", "Draft"),
    "sent": ("Sent", "已发送", "Sent Messages", "Sent Items", "[Gmail]/Sent Mail"),
    "trash": ("Deleted Messages", "Deleted", "Trash", "已删除", "[Gmail]/Trash", "废纸篓"),
    "archive": ("Archive", "归档", "已归档", "[Gmail]/All Mail", "存档"),
}


def sanitize_imap_secret(raw: str, *, strip_internal_spaces: bool = False) -> str:
    """Clean pasted IMAP authorization code / password without corrupting valid punctuation."""
    cleaned = _INVISIBLE_CHARS_RE.sub("", raw).strip()
    if strip_internal_spaces:
        cleaned = cleaned.replace(" ", "")
    return cleaned


def _decode_imap_error(exc: Exception) -> str:
    """Turn imaplib.IMAP4.error(b'...') into clean readable text without b'...' wrapper."""
    if exc.args:
        first = exc.args[0]
        if isinstance(first, bytes):
            return first.decode("utf-8", errors="replace").strip()
        if isinstance(first, str):
            text = first.strip()
            if (text.startswith("b'") and text.endswith("'")) or (
                text.startswith('b"') and text.endswith('"')
            ):
                return text[2:-1]
            return text
    return str(exc).strip()


def _quote_imap_mailbox(name: str) -> str:
    encoded = encode_imap_utf7(name)
    escaped = encoded.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _parse_list_line(raw_line: bytes) -> tuple[str, str, list[str]] | None:
    match = _LIST_LINE_RE.match(raw_line.strip())
    if not match:
        return None
    flags_raw = match.group("flags").decode("ascii", errors="ignore").split()
    raw_name = match.group("name").strip()
    if raw_name.startswith(b'"') and raw_name.endswith(b'"'):
        raw_name = raw_name[1:-1].replace(b'\\"', b'"').replace(b"\\\\", b"\\")
    wire_name = raw_name.decode("ascii", errors="replace")
    display = decode_imap_utf7(wire_name)
    return wire_name, display, flags_raw


def _split_message_id(message_id: str, default_folder: str) -> tuple[str, str]:
    """Split '<folder>:<uid>' into (folder, uid); fallback to (default_folder, uid)."""
    if ":" in message_id:
        folder_part, uid_part = message_id.rsplit(":", 1)
        if folder_part and uid_part.isdigit():
            return folder_part, uid_part
    if message_id.isdigit():
        return default_folder, message_id
    raise ProviderError(
        f"Invalid IMAP message ID {message_id!r}. Expected '<folder>:<uid>' or numeric UID."
    )


def _group_message_ids(message_ids: list[str], default_folder: str) -> dict[str, list[str]]:
    """Group message IDs by folder while preserving deduplicated order."""
    if not message_ids:
        raise ConfigError("At least one message ID is required.")
    grouped: dict[str, list[str]] = defaultdict(list)
    seen: set[tuple[str, str]] = set()
    for mid in message_ids:
        folder, uid = _split_message_id(mid.strip(), default_folder)
        key = (folder, uid)
        if key not in seen:
            seen.add(key)
            grouped[folder].append(uid)
    return dict(grouped)


def _format_imap_date(dt: datetime) -> str:
    months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    utc_dt = dt.astimezone(UTC)
    return f"{utc_dt.day:02d}-{months[utc_dt.month - 1]}-{utc_dt.year}"


def _extract_fetch_records(fetch_data: list[Any]) -> list[tuple[bytes, bytes]]:
    """Pair IMAP FETCH metadata bytes with literal message payload bytes."""
    records: list[tuple[bytes, bytes]] = []
    for item in fetch_data:
        if isinstance(item, tuple) and len(item) >= 2:
            meta = item[0] if isinstance(item[0], bytes) else str(item[0]).encode("utf-8")
            body = item[1] if isinstance(item[1], bytes) else str(item[1]).encode("utf-8")
            records.append((meta, body))
    return records


def _parse_iso_to_utc(value: str) -> datetime | None:
    if not value:
        return None
    candidate = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


def _client_capabilities(client: Any) -> set[str]:
    caps = getattr(client, "capabilities", None)
    if not caps:
        return set()
    return {str(c).upper() for c in caps}


def _default_imap_factory(host: str, port: int, use_ssl: bool, timeout: float) -> Any:
    if use_ssl:
        ctx = ssl.create_default_context()
        return imaplib.IMAP4_SSL(host=host, port=port, ssl_context=ctx, timeout=timeout)
    return imaplib.IMAP4(host=host, port=port, timeout=timeout)


ImapFactory = Callable[[str, int, bool, float], Any]


class ImapProvider(MailProvider):
    """Standard IMAP SSL + SMTP provider."""

    def __init__(
        self,
        account: AccountConfig,
        store: ConfigStore,
        *,
        imap_factory: ImapFactory | None = None,
        smtp_factory: SmtpFactory | None = None,
        timeout: float = 30.0,
    ) -> None:
        super().__init__(account)
        self.store = store
        self._imap_factory = imap_factory or _default_imap_factory
        self._smtp_factory = smtp_factory
        self.timeout = timeout

    def _get_credentials(self) -> tuple[str, str]:
        creds = self.store.load_credentials(self.account.name)
        if not creds or not creds.get("password"):
            raise AuthError(
                f"No IMAP credentials stored for account {self.account.name!r}. "
                f"Run `mail-cli auth login {self.account.name}` first."
            )
        username = str(creds.get("username") or self.account.email)
        password = str(creds["password"])
        return username, password

    def _should_send_id(self) -> bool:
        return bool(
            self.account.imap_send_id
            or self.account.preset in {"163", "126", "buaa"}
            or (self.account.imap_host or "").lower() in {"imap.163.com", "imap.126.com", "mail.buaa.edu.cn"}
        )

    def _send_imap_id(self, client: Any) -> None:
        """Send RFC 2971 IMAP ID required by NetEase 163/126 and supported by Coremail."""
        id_payload = f'("name" "mail-cli" "version" "{__version__}" "vendor" "mail-cli")'
        if hasattr(client, "_simple_command"):
            try:
                client._simple_command("ID", id_payload)
            except Exception:
                pass

    def _format_auth_error(self, raw_msg: str) -> str:
        """Build actionable Chinese diagnosis for IMAP authentication/access errors."""
        lower = raw_msg.lower()
        preset = get_preset_for_account(self.account.preset, self.account.imap_host)
        secret_label = preset.secret_label if preset else "IMAP 客户端授权码 / 专用密码"

        lines = [f"IMAP 认证失败（服务器返回: {raw_msg}）。"]

        if "unsafe" in lower or "kefu@188.com" in lower:
            lines.append("诊断：触发网易安全策略拦截（RFC 2971 IMAP ID 未通过或账号存在异地/风控限制）。")
            lines.append(
                f"建议：确认账号已在网页端开启 IMAP 服务且无异常锁定，并使用 `mail-cli auth login {self.account.name} --open-web` 复查设置。"
            )
        elif any(k in lower for k in ("disabled", "not enabled", "closed", "未开启", "not open")):
            lines.append("诊断：邮箱网页端尚未开启 IMAP 服务开关。")
            if preset and preset.auth_steps:
                lines.append("操作步骤：")
                lines.extend(f"  {s}" for s in preset.auth_steps)
            if preset and preset.web_url:
                lines.append(f"快捷打开设置页：mail-cli auth login {self.account.name} --open-web")
        else:
            lines.append("常见原因排查：")
            lines.append(f"  1. 填成了网页登录密码，而非「{secret_label}」（启用两步验证/安全策略后网页密码无法登录 IMAP）；")
            lines.append("  2. 邮箱网页端尚未开启 IMAP 服务开关（或手机号/安全审核尚未完成）；")
            lines.append("  3. 复制授权码时漏字、多了多余字符，或旧授权码已被重置。")
            if preset and preset.auth_steps:
                lines.append("获取专用密码/授权码步骤：")
                lines.extend(f"  {s}" for s in preset.auth_steps)
            if preset and preset.web_url:
                lines.append(f"快捷命令：mail-cli auth login {self.account.name} --open-web")

        return "\n".join(lines)

    @contextmanager
    def _connect(
        self,
        *,
        credentials_override: tuple[str, str] | None = None,
    ) -> Iterator[Any]:
        if not self.account.imap_host:
            raise ProviderError(f"IMAP host is not configured for account {self.account.name!r}.")
        username, password = credentials_override if credentials_override is not None else self._get_credentials()
        try:
            client = self._imap_factory(
                self.account.imap_host,
                self.account.imap_port,
                self.account.imap_use_ssl,
                self.timeout,
            )
        except Exception as exc:
            raise ProviderError(
                f"Failed to connect to IMAP server {self.account.imap_host}:{self.account.imap_port}: {exc}"
            ) from exc

        try:
            send_id = self._should_send_id()
            if send_id:
                self._send_imap_id(client)
            try:
                typ, _ = client.login(username, password)
            except UnicodeEncodeError as exc:
                raise AuthError(
                    "IMAP 认证失败：密码包含非 ASCII 字符（例如中文或全角符号）。"
                    "请确认输入的是纯英文/数字的客户端专用密码或授权码。"
                ) from exc
            if typ != "OK":
                raise AuthError(self._format_auth_error(f"LOGIN returned {typ}"))
            if send_id:
                self._send_imap_id(client)
            yield client
        except AuthError:
            raise
        except imaplib.IMAP4.error as exc:
            msg = _decode_imap_error(exc)
            if any(
                k in msg.lower()
                for k in ("auth", "login", "password", "credential", "unsafe", "disabled", "not enabled", "kefu@188.com")
            ):
                raise AuthError(self._format_auth_error(msg)) from exc
            raise ProviderError(f"IMAP protocol error: {msg}") from exc
        finally:
            try:
                client.logout()
            except Exception:
                pass

    def _select_mailbox(self, client: Any, folder: str, *, readonly: bool) -> None:
        mailbox = _quote_imap_mailbox(folder)
        typ, data = client.select(mailbox, readonly=readonly)
        if typ != "OK":
            detail = data[0].decode("utf-8", errors="replace") if data and isinstance(data[0], bytes) else ""
            if "unsafe" in detail.lower() or "kefu@188.com" in detail.lower():
                raise AuthError(self._format_auth_error(detail))
            raise NotFoundError(f"Failed to select IMAP folder {folder!r}: {detail or typ}")

    def _select_readonly(self, client: Any, folder: str) -> None:
        self._select_mailbox(client, folder, readonly=True)

    def _select_readwrite(self, client: Any, folder: str) -> None:
        self._select_mailbox(client, folder, readonly=False)

    def _list_folders_on_client(self, client: Any, *, include_status: bool = True) -> list[FolderInfo]:
        folders: list[FolderInfo] = []
        typ, data = client.list()
        if typ != "OK" or not data:
            return []
        for raw in data:
            if not isinstance(raw, bytes):
                continue
            parsed = _parse_list_line(raw)
            if not parsed:
                continue
            wire_name, display_name, flags = parsed
            total_count: int | None = None
            unread_count: int | None = None
            if include_status:
                try:
                    st_typ, st_data = client.status(
                        _quote_imap_mailbox(display_name), "(MESSAGES UNSEEN)"
                    )
                    if st_typ == "OK" and st_data and isinstance(st_data[0], bytes):
                        for m in _STATUS_RE.finditer(st_data[0]):
                            if m.group(1) is not None:
                                total_count = int(m.group(1))
                            if m.group(2) is not None:
                                unread_count = int(m.group(2))
                except Exception:
                    pass
            folders.append(
                FolderInfo(
                    id=wire_name,
                    name=display_name,
                    display_name=display_name,
                    total_count=total_count,
                    unread_count=unread_count,
                    flags=flags,
                )
            )
        return folders

    def _special_folder_candidates(self, kind: str) -> tuple[str, ...]:
        preset = get_preset_for_account(self.account.preset, self.account.imap_host)
        if preset is not None:
            attr = f"{kind}_folders"
            preset_names = getattr(preset, attr, ())
            if preset_names:
                return tuple(preset_names)
        return _FALLBACK_SPECIAL_FOLDERS.get(kind, (kind.title(),))

    def _resolve_special_folder_on_client(
        self,
        client: Any,
        kind: str,
        *,
        override: str | None = None,
    ) -> str:
        if override:
            return override
        folders = self._list_folders_on_client(client, include_status=False)
        target_flag = _SPECIAL_USE_FLAG_MAP.get(kind, "")
        if target_flag:
            for folder in folders:
                if any(f.lower() == target_flag for f in folder.flags):
                    return folder.name

        candidates = self._special_folder_candidates(kind)
        by_lower = {f.name.lower(): f.name for f in folders}
        for candidate in candidates:
            matched = by_lower.get(candidate.lower())
            if matched:
                return matched
        return candidates[0]

    def resolve_special_folder(
        self,
        kind: str,
        *,
        override: str | None = None,
        live: bool = False,
    ) -> str:
        if override:
            return override
        if live:
            with self._connect() as client:
                return self._resolve_special_folder_on_client(client, kind)
        return self._special_folder_candidates(kind)[0]

    def check_connection(
        self,
        *,
        credentials_override: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        with self._connect(credentials_override=credentials_override) as client:
            typ, _ = client.noop()
            if typ != "OK":
                raise ProviderError("IMAP NOOP failed.")
            self._select_readonly(client, "INBOX")
        return {
            "provider": "imap",
            "host": self.account.imap_host,
            "port": self.account.imap_port,
            "ssl": self.account.imap_use_ssl,
            "email": self.account.email,
        }

    def list_folders(self) -> list[FolderInfo]:
        with self._connect() as client:
            return self._list_folders_on_client(client, include_status=True)

    def _fetch_summaries(
        self,
        client: Any,
        folder: str,
        uids: list[str],
    ) -> list[MessageSummary]:
        if not uids:
            return []
        uid_set = ",".join(uids)
        typ, data = client.uid("fetch", uid_set, "(UID FLAGS BODY.PEEK[])")
        if typ != "OK" or not data:
            return []

        summaries_by_uid: dict[str, MessageSummary] = {}
        for meta, raw_bytes in _extract_fetch_records(data):
            uid_match = _UID_RE.search(meta)
            uid_str = uid_match.group(1).decode("ascii") if uid_match else ""
            flags_match = _FLAGS_RE.search(meta)
            flags_bytes = flags_match.group(1) if flags_match else b""
            is_read = b"\\Seen" in flags_bytes or b"\\seen" in flags_bytes

            parsed = parse_raw_email(raw_bytes, include_attachment_bytes=False)
            attachments = parsed["attachments"]
            assert isinstance(attachments, list)
            body_text = str(parsed["body_text"])

            summary = MessageSummary(
                id=f"{folder}:{uid_str}" if uid_str else f"{folder}:unknown",
                account=self.account.name,
                folder=folder,
                subject=str(parsed["subject"]),
                sender=parsed["sender"],  # type: ignore[arg-type]
                to=parsed["to"],  # type: ignore[arg-type]
                date=str(parsed["date"]),
                is_read=is_read,
                has_attachments=len(attachments) > 0,
                snippet=make_snippet(body_text),
            )
            if uid_str:
                summaries_by_uid[uid_str] = summary

        # Preserve newest-first ordering requested by caller
        ordered: list[MessageSummary] = []
        for uid in uids:
            if uid in summaries_by_uid:
                ordered.append(summaries_by_uid[uid])
        return ordered

    def list_messages(
        self,
        *,
        folder: str = "INBOX",
        unread: bool = False,
        since: datetime | None = None,
        limit: int = 20,
    ) -> list[MessageSummary]:
        criteria: list[str] = []
        if unread:
            criteria.append("UNSEEN")
        if since is not None:
            criteria.extend(["SINCE", _format_imap_date(since)])
        if not criteria:
            criteria.append("ALL")

        with self._connect() as client:
            self._select_readonly(client, folder)
            typ, data = client.uid("search", None, *criteria)
            if typ != "OK" or not data or not data[0]:
                return []
            all_uids = data[0].decode("ascii", errors="ignore").split()
            newest_uids = list(reversed(all_uids))[:limit]
            summaries = self._fetch_summaries(client, folder, newest_uids)

        if since is not None:
            since_utc = since.astimezone(UTC)
            filtered: list[MessageSummary] = []
            for item in summaries:
                msg_dt = _parse_iso_to_utc(item.date)
                if msg_dt is None or msg_dt >= since_utc:
                    filtered.append(item)
            return filtered[:limit]
        return summaries[:limit]

    def search_messages(
        self,
        query: str,
        *,
        folder: str | None = None,
        since: datetime | None = None,
        limit: int = 20,
    ) -> list[MessageSummary]:
        target_folder = folder or "INBOX"
        needle = query.strip()
        if not needle:
            return self.list_messages(folder=target_folder, since=since, limit=limit)

        with self._connect() as client:
            self._select_readonly(client, target_folder)

            # Try server-side IMAP search first; fallback to client-side filtering for servers rejecting UTF-8 search.
            uids: list[str] | None = None
            quoted_q = '"' + needle.replace("\\", "\\\\").replace('"', '\\"') + '"'
            base_criteria: list[str] = []
            if since is not None:
                base_criteria.extend(["SINCE", _format_imap_date(since)])

            is_ascii = needle.isascii()
            try:
                if is_ascii:
                    typ, data = client.uid("search", None, *base_criteria, "TEXT", quoted_q)
                else:
                    typ, data = client.uid(
                        "search",
                        "UTF-8",
                        *base_criteria,
                        "TEXT",
                        quoted_q.encode("utf-8"),
                    )
                if typ == "OK" and data:
                    uids = data[0].decode("ascii", errors="ignore").split() if data[0] else []
            except Exception:
                uids = None

            if uids is not None:
                newest_uids = list(reversed(uids))[:limit]
                return self._fetch_summaries(client, target_folder, newest_uids)

            # Fallback: fetch recent window and match locally across subject, sender, and snippet/body
            fallback_criteria = base_criteria if base_criteria else ["ALL"]
            typ, data = client.uid("search", None, *fallback_criteria)
            if typ != "OK" or not data or not data[0]:
                return []
            all_uids = data[0].decode("ascii", errors="ignore").split()
            candidate_uids = list(reversed(all_uids))[: max(limit * 5, 100)]
            candidates = self._fetch_summaries(client, target_folder, candidate_uids)

        needle_lower = needle.lower()
        matched: list[MessageSummary] = []
        for item in candidates:
            haystack = " ".join(
                [item.subject, item.sender.name, item.sender.address, item.snippet]
            ).lower()
            if needle_lower in haystack:
                matched.append(item)
                if len(matched) >= limit:
                    break
        return matched

    def _fetch_single_raw(
        self,
        message_id: str,
        default_folder: str,
    ) -> tuple[str, str, bool, bytes]:
        folder, uid = _split_message_id(message_id, default_folder)
        with self._connect() as client:
            self._select_readonly(client, folder)
            typ, data = client.uid("fetch", uid, "(UID FLAGS BODY.PEEK[])")
            if typ != "OK" or not data:
                raise NotFoundError(f"Message {message_id!r} not found in folder {folder!r}.")
            records = _extract_fetch_records(data)
            if not records:
                raise NotFoundError(f"Message {message_id!r} not found in folder {folder!r}.")
            meta, raw_bytes = records[0]
            flags_match = _FLAGS_RE.search(meta)
            flags_bytes = flags_match.group(1) if flags_match else b""
            is_read = b"\\Seen" in flags_bytes or b"\\seen" in flags_bytes
            return folder, uid, is_read, raw_bytes

    def read_message(
        self,
        message_id: str,
        *,
        folder: str = "INBOX",
    ) -> MessageDetail:
        resolved_folder, uid, is_read, raw_bytes = self._fetch_single_raw(message_id, folder)
        parsed = parse_raw_email(raw_bytes, include_attachment_bytes=False)
        return MessageDetail(
            id=f"{resolved_folder}:{uid}",
            account=self.account.name,
            folder=resolved_folder,
            subject=str(parsed["subject"]),
            sender=parsed["sender"],  # type: ignore[arg-type]
            to=parsed["to"],  # type: ignore[arg-type]
            cc=parsed["cc"],  # type: ignore[arg-type]
            reply_to=parsed["reply_to"],  # type: ignore[arg-type]
            date=str(parsed["date"]),
            is_read=is_read,
            message_id_header=str(parsed["message_id_header"]),
            references_header=str(parsed.get("references_header", "")),
            body_text=str(parsed["body_text"]),
            body_markdown=str(parsed["body_markdown"]),
            body_html=str(parsed["body_html"]),
            attachments=parsed["attachments"],  # type: ignore[arg-type]
        )

    def list_attachments(
        self,
        message_id: str,
        *,
        folder: str = "INBOX",
    ) -> list[AttachmentInfo]:
        _, _, _, raw_bytes = self._fetch_single_raw(message_id, folder)
        parsed = parse_raw_email(raw_bytes, include_attachment_bytes=False)
        attachments = parsed["attachments"]
        assert isinstance(attachments, list)
        return attachments

    def get_attachment_payloads(
        self,
        message_id: str,
        *,
        folder: str = "INBOX",
    ) -> list[DraftAttachment]:
        _, _, _, raw_bytes = self._fetch_single_raw(message_id, folder)
        parsed = parse_raw_email(raw_bytes, include_attachment_bytes=True)
        attachments = parsed["attachments"]
        payloads = parsed["attachment_payloads"]
        assert isinstance(attachments, list)
        assert isinstance(payloads, dict)
        result: list[DraftAttachment] = []
        for att in attachments:
            if att.is_inline:
                continue
            data = payloads.get(att.id, b"")
            result.append(
                DraftAttachment(
                    filename=att.filename,
                    content_type=att.content_type,
                    data=data,
                    size=len(data),
                )
            )
        return result

    def download_attachments(
        self,
        message_id: str,
        save_dir: Path,
        *,
        folder: str = "INBOX",
    ) -> list[dict[str, Any]]:
        _, _, _, raw_bytes = self._fetch_single_raw(message_id, folder)
        parsed = parse_raw_email(raw_bytes, include_attachment_bytes=True)
        attachments = parsed["attachments"]
        payloads = parsed["attachment_payloads"]
        assert isinstance(attachments, list)
        assert isinstance(payloads, dict)

        save_dir.mkdir(parents=True, exist_ok=True)
        saved: list[dict[str, Any]] = []
        for att in attachments:
            data = payloads.get(att.id, b"")
            dest = resolve_unique_path(save_dir, att.filename)
            dest.write_bytes(data)
            saved.append(
                {
                    "id": att.id,
                    "filename": att.filename,
                    "content_type": att.content_type,
                    "size": len(data),
                    "saved_path": str(dest),
                }
            )
        return saved

    # ------------------------------------------------------------------
    # Write operations (SMTP send + IMAP APPEND / STORE / MOVE / EXPUNGE)
    # ------------------------------------------------------------------

    def _append_message(
        self,
        client: Any,
        target_folder: str,
        raw_bytes: bytes,
        *,
        flags: str,
    ) -> dict[str, Any]:
        mailbox = _quote_imap_mailbox(target_folder)
        date_time = imaplib.Time2Internaldate(time.time())
        typ, data = client.append(mailbox, flags, date_time, raw_bytes)
        if typ != "OK":
            detail = data[0].decode("utf-8", errors="replace") if data and isinstance(data[0], bytes) else ""
            raise ProviderError(f"IMAP APPEND to {target_folder!r} failed: {detail or typ}")

        appended_uid: str | None = None
        if data:
            for entry in data:
                if isinstance(entry, bytes):
                    match = _APPENDUID_RE.search(entry)
                    if match:
                        appended_uid = match.group(2).decode("ascii")
                        break

        return {
            "folder": target_folder,
            "uid": appended_uid,
            "id": f"{target_folder}:{appended_uid}" if appended_uid else None,
            "bytes": len(raw_bytes),
        }

    def send_message(
        self,
        msg: OutgoingMessage,
        *,
        save_sent: bool = False,
    ) -> dict[str, Any]:
        username, password = self._get_credentials()
        smtp = SmtpClient(
            self.account,
            smtp_factory=self._smtp_factory,
            timeout=self.timeout,
        )
        mime_msg, smtp_meta = smtp.send(msg, username=username, password=password)

        saved_sent: dict[str, Any] | None = None
        if save_sent:
            raw_bytes = mime_msg.as_bytes()
            with self._connect() as client:
                sent_folder = self._resolve_special_folder_on_client(client, "sent")
                saved_sent = self._append_message(client, sent_folder, raw_bytes, flags="(\\Seen)")

        return {
            "status": "sent",
            "account": self.account.name,
            "from": msg.sender,
            "to": list(msg.to),
            "cc": list(msg.cc),
            "bcc": list(msg.bcc),
            "subject": msg.subject,
            "attachments": [att.to_preview_dict() for att in msg.attachments],
            "smtp": smtp_meta,
            "saved_sent": saved_sent,
        }

    def save_draft(
        self,
        msg: OutgoingMessage,
        *,
        folder: str | None = None,
    ) -> dict[str, Any]:
        mime_msg = build_mime_message(msg)
        raw_bytes = mime_msg.as_bytes()
        with self._connect() as client:
            drafts_folder = self._resolve_special_folder_on_client(client, "drafts", override=folder)
            appended = self._append_message(client, drafts_folder, raw_bytes, flags="(\\Draft \\Seen)")
        return {
            "status": "draft_saved",
            "account": self.account.name,
            "folder": drafts_folder,
            "id": appended["id"],
            "uid": appended["uid"],
            "bytes": appended["bytes"],
            "subject": msg.subject,
            "to": list(msg.to),
            "cc": list(msg.cc),
            "bcc": list(msg.bcc),
            "attachments": [att.to_preview_dict() for att in msg.attachments],
        }

    def _expunge_uids(self, client: Any, uid_set: str) -> str:
        caps = _client_capabilities(client)
        if "UIDPLUS" in caps:
            typ, _ = client.uid("expunge", uid_set)
            if typ == "OK":
                return f"UID EXPUNGE {uid_set}"
        typ, _ = client.expunge()
        if typ != "OK":
            raise ProviderError("IMAP EXPUNGE failed.")
        return "EXPUNGE"

    def mark_messages(
        self,
        message_ids: list[str],
        *,
        folder: str = "INBOX",
        read: bool | None = None,
        starred: bool | None = None,
    ) -> dict[str, Any]:
        if read is None and starred is None:
            raise ConfigError("Specify at least one flag action: --read, --unread, --star, or --unstar.")

        add_flags: list[str] = []
        remove_flags: list[str] = []
        if read is True:
            add_flags.append("\\Seen")
        elif read is False:
            remove_flags.append("\\Seen")
        if starred is True:
            add_flags.append("\\Flagged")
        elif starred is False:
            remove_flags.append("\\Flagged")

        grouped = _group_message_ids(message_ids, folder)
        operations: list[dict[str, Any]] = []

        with self._connect() as client:
            for src_folder, uids in grouped.items():
                self._select_readwrite(client, src_folder)
                uid_set = ",".join(uids)
                cmds: list[str] = []
                if add_flags:
                    flag_expr = f"({' '.join(add_flags)})"
                    typ, _ = client.uid("store", uid_set, "+FLAGS.SILENT", flag_expr)
                    if typ != "OK":
                        typ, _ = client.uid("store", uid_set, "+FLAGS", flag_expr)
                    if typ != "OK":
                        raise ProviderError(f"IMAP UID STORE +FLAGS {flag_expr} failed in {src_folder!r}.")
                    cmds.append(f"UID STORE {uid_set} +FLAGS {flag_expr}")
                if remove_flags:
                    flag_expr = f"({' '.join(remove_flags)})"
                    typ, _ = client.uid("store", uid_set, "-FLAGS.SILENT", flag_expr)
                    if typ != "OK":
                        typ, _ = client.uid("store", uid_set, "-FLAGS", flag_expr)
                    if typ != "OK":
                        raise ProviderError(f"IMAP UID STORE -FLAGS {flag_expr} failed in {src_folder!r}.")
                    cmds.append(f"UID STORE {uid_set} -FLAGS {flag_expr}")
                operations.append(
                    {
                        "folder": src_folder,
                        "uids": uids,
                        "ids": [f"{src_folder}:{u}" for u in uids],
                        "commands": cmds,
                    }
                )

        return {
            "status": "marked",
            "account": self.account.name,
            "added_flags": add_flags,
            "removed_flags": remove_flags,
            "count": sum(len(u) for u in grouped.values()),
            "operations": operations,
        }

    def _move_grouped_on_client(
        self,
        client: Any,
        grouped: dict[str, list[str]],
        target_folder: str,
    ) -> list[dict[str, Any]]:
        caps = _client_capabilities(client)
        supports_move = "MOVE" in caps
        quoted_target = _quote_imap_mailbox(target_folder)
        operations: list[dict[str, Any]] = []

        for src_folder, uids in grouped.items():
            if src_folder == target_folder:
                operations.append(
                    {
                        "source_folder": src_folder,
                        "target_folder": target_folder,
                        "uids": uids,
                        "ids": [f"{src_folder}:{u}" for u in uids],
                        "method": "noop_same_folder",
                        "commands": [],
                    }
                )
                continue

            self._select_readwrite(client, src_folder)
            uid_set = ",".join(uids)
            cmds: list[str] = []
            method = "copy_delete_expunge"

            moved = False
            if supports_move:
                typ, _ = client.uid("move", uid_set, quoted_target)
                if typ == "OK":
                    moved = True
                    method = "uid_move"
                    cmds.append(f"UID MOVE {uid_set} {quoted_target}")

            if not moved:
                typ, _ = client.uid("copy", uid_set, quoted_target)
                if typ != "OK":
                    raise ProviderError(
                        f"IMAP UID COPY from {src_folder!r} to {target_folder!r} failed."
                    )
                cmds.append(f"UID COPY {uid_set} {quoted_target}")

                typ, _ = client.uid("store", uid_set, "+FLAGS.SILENT", "(\\Deleted)")
                if typ != "OK":
                    typ, _ = client.uid("store", uid_set, "+FLAGS", "(\\Deleted)")
                if typ != "OK":
                    raise ProviderError(
                        f"IMAP UID STORE +FLAGS (\\Deleted) failed in {src_folder!r} after COPY."
                    )
                cmds.append(f"UID STORE {uid_set} +FLAGS (\\Deleted)")
                cmds.append(self._expunge_uids(client, uid_set))

            operations.append(
                {
                    "source_folder": src_folder,
                    "target_folder": target_folder,
                    "uids": uids,
                    "ids": [f"{src_folder}:{u}" for u in uids],
                    "method": method,
                    "commands": cmds,
                }
            )

        return operations

    def move_messages(
        self,
        message_ids: list[str],
        target_folder: str,
        *,
        folder: str = "INBOX",
    ) -> dict[str, Any]:
        if not target_folder.strip():
            raise ConfigError("Target folder (--to) cannot be empty.")
        grouped = _group_message_ids(message_ids, folder)
        with self._connect() as client:
            operations = self._move_grouped_on_client(client, grouped, target_folder.strip())
        return {
            "status": "moved",
            "account": self.account.name,
            "target_folder": target_folder.strip(),
            "count": sum(len(u) for u in grouped.values()),
            "operations": operations,
        }

    def archive_messages(
        self,
        message_ids: list[str],
        *,
        folder: str = "INBOX",
        target_folder: str | None = None,
    ) -> dict[str, Any]:
        grouped = _group_message_ids(message_ids, folder)
        with self._connect() as client:
            resolved_target = self._resolve_special_folder_on_client(
                client, "archive", override=target_folder
            )
            operations = self._move_grouped_on_client(client, grouped, resolved_target)
        return {
            "status": "archived",
            "account": self.account.name,
            "target_folder": resolved_target,
            "count": sum(len(u) for u in grouped.values()),
            "operations": operations,
        }

    def delete_messages(
        self,
        message_ids: list[str],
        *,
        folder: str = "INBOX",
        expunge: bool = False,
        trash_folder: str | None = None,
    ) -> dict[str, Any]:
        grouped = _group_message_ids(message_ids, folder)

        with self._connect() as client:
            if not expunge:
                resolved_trash = self._resolve_special_folder_on_client(
                    client, "trash", override=trash_folder
                )
                operations = self._move_grouped_on_client(client, grouped, resolved_trash)
                return {
                    "status": "moved_to_trash",
                    "account": self.account.name,
                    "expunged": False,
                    "target_folder": resolved_trash,
                    "count": sum(len(u) for u in grouped.values()),
                    "operations": operations,
                }

            operations: list[dict[str, Any]] = []
            for src_folder, uids in grouped.items():
                self._select_readwrite(client, src_folder)
                uid_set = ",".join(uids)
                typ, _ = client.uid("store", uid_set, "+FLAGS.SILENT", "(\\Deleted)")
                if typ != "OK":
                    typ, _ = client.uid("store", uid_set, "+FLAGS", "(\\Deleted)")
                if typ != "OK":
                    raise ProviderError(f"IMAP UID STORE +FLAGS (\\Deleted) failed in {src_folder!r}.")
                expunge_cmd = self._expunge_uids(client, uid_set)
                operations.append(
                    {
                        "source_folder": src_folder,
                        "uids": uids,
                        "ids": [f"{src_folder}:{u}" for u in uids],
                        "commands": [
                            f"UID STORE {uid_set} +FLAGS (\\Deleted)",
                            expunge_cmd,
                        ],
                    }
                )

        return {
            "status": "expunged",
            "account": self.account.name,
            "expunged": True,
            "count": sum(len(u) for u in grouped.values()),
            "operations": operations,
        }
