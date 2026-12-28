"""Command-line entry point for mail-cli."""

from __future__ import annotations

import argparse
import getpass
import inspect
import json
import mimetypes
import os
import re
import sys
import time
import webbrowser
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mail_cli import __version__
from mail_cli.config import ConfigStore
from mail_cli.errors import (
    AuthError,
    ConfigError,
    ConfirmationRequiredError,
    MailCLIError,
)
from mail_cli.formatting import (
    format_short_date,
    format_size,
    parse_since,
    render_table,
)
from mail_cli.models import AccountConfig, DraftAttachment, MessageDetail, OutgoingMessage
from mail_cli.presets import (
    IMAP_PRESETS,
    SMTP_SECURITIES,
    get_imap_preset,
    get_preset_for_account,
    resolve_smtp_settings,
)
from mail_cli.providers import create_provider
from mail_cli.providers.base import MailProvider
from mail_cli.providers.imap_provider import _group_message_ids, sanitize_imap_secret
from mail_cli.providers.msgraph_provider import DEFAULT_SCOPES, MsGraphProvider

ProviderFactory = Callable[[AccountConfig, ConfigStore], MailProvider]
BrowserOpener = Callable[[str], bool]
InputFn = Callable[[str], str]
PasswordPromptFn = Callable[[str], str]

_URL_RE = re.compile(r"https?://[^\s<>\"']+")


def _emit_json(data: Any, *, stream: Any = None) -> None:
    target = stream or sys.stdout
    target.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _parse_recipients(values: list[str] | None) -> list[str]:
    if not values:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in values:
        for part in re.split(r"[,;]", raw):
            addr = part.strip()
            key = addr.lower()
            if addr and key not in seen:
                seen.add(key)
                out.append(addr)
    return out


def _load_body(body: str | None, body_file: Path | None) -> str:
    if body is not None and body_file is not None:
        raise ConfigError("Pass either --body or --body-file, not both.")
    if body_file is not None:
        if str(body_file) == "-":
            return sys.stdin.read()
        if not body_file.exists() or not body_file.is_file():
            raise ConfigError(f"Body file not found: {body_file}")
        return body_file.read_text(encoding="utf-8")
    return body or ""


def _load_attachments(paths: list[Path] | None) -> list[DraftAttachment]:
    if not paths:
        return []
    attachments: list[DraftAttachment] = []
    for raw_path in paths:
        p = raw_path.expanduser()
        if not p.exists() or not p.is_file():
            raise ConfigError(f"Attachment file not found: {raw_path}")
        guessed, _ = mimetypes.guess_type(p.name)
        attachments.append(
            DraftAttachment(
                filename=p.name,
                content_type=guessed or "application/octet-stream",
                path=p.resolve(),
                size=p.stat().st_size,
            )
        )
    return attachments


def _quote_original_body(detail: MessageDetail) -> str:
    header = f"On {detail.date or 'unknown date'}, {detail.sender.format()} wrote:"
    quoted_lines = [f"> {line}" if line else ">" for line in detail.body_text.splitlines()]
    return "\n".join([header, *quoted_lines])


def _format_forwarded_body(detail: MessageDetail, intro: str) -> str:
    header_lines = [
        "---------- Forwarded message ----------",
        f"From: {detail.sender.format()}",
        f"Date: {detail.date}",
        f"Subject: {detail.subject}",
    ]
    if detail.to:
        header_lines.append(f"To: {', '.join(a.format() for a in detail.to)}")
    if detail.cc:
        header_lines.append(f"Cc: {', '.join(a.format() for a in detail.cc)}")
    forwarded_block = "\n".join(header_lines) + "\n\n" + detail.body_text
    if intro.strip():
        return f"{intro.rstrip()}\n\n{forwarded_block}"
    return forwarded_block


def _print_preview_human(action: str, preview: dict[str, Any]) -> None:
    print(f"[DRY-RUN / 预览] 操作: {action}")
    for key, value in preview.items():
        if isinstance(value, (dict, list)):
            rendered = json.dumps(value, ensure_ascii=False)
            print(f"  {key}: {rendered}")
        else:
            print(f"  {key}: {value}")


def _require_write_confirmation(
    action: str,
    account: AccountConfig,
    preview: dict[str, Any],
    *,
    dry_run: bool,
    yes: bool,
    as_json: bool,
) -> bool:
    """Enforce universal --dry-run / --yes safety guardrails on all write commands."""
    if dry_run:
        payload = {
            "dry_run": True,
            "executed": False,
            "action": action,
            "account": account.name,
            "preview": preview,
        }
        if as_json:
            _emit_json(payload)
        else:
            _print_preview_human(action, preview)
            print("（未执行任何远端写入；确认无误后移除 --dry-run 并传入 --yes 执行。）")
        return False

    if not yes:
        raise ConfirmationRequiredError(
            f"写操作 {action!r} 需要显式确认。请先用 --dry-run 核对预览，确认无误后传入 --yes 执行。",
            preview=preview,
        )

    return True


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mail-cli",
        description="Unified CLI for Microsoft Graph (Outlook.com / M365) and IMAP/SMTP mailboxes.",
    )
    parser.add_argument("--version", action="version", version=f"mail-cli {__version__}")
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit machine-readable JSON output.",
    )
    parser.add_argument(
        "--config-dir",
        type=Path,
        default=None,
        help="Override config directory (default: ~/.config/mail-cli or $MAIL_CLI_CONFIG_DIR).",
    )

    # Shared flags accepted after any subcommand too
    json_parent = argparse.ArgumentParser(add_help=False)
    json_parent.add_argument(
        "--json",
        dest="sub_json",
        action="store_true",
        default=False,
        help="Emit machine-readable JSON output.",
    )

    account_parent = argparse.ArgumentParser(add_help=False)
    account_parent.add_argument(
        "--account",
        "-a",
        default=None,
        help="Account name (defaults to the default or sole configured account).",
    )

    write_guard_parent = argparse.ArgumentParser(add_help=False)
    write_guard_parent.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Preview full envelope/IMAP operations without executing any remote write.",
    )
    write_guard_parent.add_argument(
        "--yes",
        "-y",
        action="store_true",
        default=False,
        help="Explicitly confirm execution of this write operation.",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # doctor
    p_doctor = subparsers.add_parser(
        "doctor",
        parents=[json_parent],
        help="Check config permissions, account status, and remote connectivity.",
    )
    p_doctor.add_argument("--account", "-a", default=None, help="Inspect only one account.")
    p_doctor.add_argument(
        "--offline",
        action="store_true",
        default=False,
        help="Skip remote network connectivity checks.",
    )

    # account
    p_account = subparsers.add_parser(
        "account",
        parents=[json_parent],
        help="Manage local mail accounts (add, list, remove).",
    )
    account_sub = p_account.add_subparsers(dest="account_cmd", required=True)

    p_acc_add = account_sub.add_parser(
        "add",
        parents=[json_parent],
        help="Add a new msgraph or imap account.",
    )
    p_acc_add.add_argument("name", help="Short local identifier (e.g. outlook, 163, gmail, buaa).")
    p_acc_add.add_argument(
        "--provider",
        required=True,
        choices=["msgraph", "imap"],
        help="Mailbox backend provider.",
    )
    p_acc_add.add_argument("--email", required=True, help="Mailbox email address.")
    p_acc_add.add_argument(
        "--preset",
        choices=sorted(IMAP_PRESETS.keys()),
        default=None,
        help="Built-in IMAP/SMTP server preset (for --provider imap).",
    )
    p_acc_add.add_argument("--imap-host", default=None, help="IMAP server hostname.")
    p_acc_add.add_argument("--imap-port", type=int, default=None, help="IMAP server port (default: 993).")
    p_acc_add.add_argument(
        "--no-ssl",
        action="store_true",
        default=False,
        help="Disable TLS/SSL for IMAP (not recommended).",
    )
    p_acc_add.add_argument(
        "--imap-send-id",
        action="store_true",
        default=False,
        help="Force RFC 2971 IMAP ID command (auto-enabled for 163/126/buaa).",
    )
    p_acc_add.add_argument("--smtp-host", default=None, help="Optional SMTP server hostname (auto-derived from preset if omitted).")
    p_acc_add.add_argument("--smtp-port", type=int, default=None, help="Optional SMTP server port (465 for ssl, 587 for starttls).")
    p_acc_add.add_argument(
        "--smtp-security",
        choices=list(SMTP_SECURITIES),
        default=None,
        help="Optional SMTP transport security (ssl, starttls, none).",
    )
    p_acc_add.add_argument(
        "--client-id",
        default=None,
        help="Microsoft Entra / Azure AD Application (client) ID for msgraph (or set MAIL_CLI_MSGRAPH_CLIENT_ID).",
    )
    p_acc_add.add_argument(
        "--tenant",
        default="common",
        help="Microsoft OAuth2 tenant (default: common; use consumers for personal Outlook.com only).",
    )
    p_acc_add.add_argument(
        "--default",
        action="store_true",
        default=False,
        help="Mark this account as default.",
    )
    p_acc_add.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Overwrite an existing account with the same name.",
    )
    p_acc_add.add_argument(
        "--password-env",
        default=None,
        help="Optional environment variable holding IMAP/SMTP authorization code to save immediately.",
    )

    account_sub.add_parser("list", parents=[json_parent], help="List configured accounts.")

    p_acc_rm = account_sub.add_parser("remove", parents=[json_parent], help="Remove an account and its local credentials.")
    p_acc_rm.add_argument("name", help="Account name to remove.")

    # auth
    p_auth = subparsers.add_parser(
        "auth",
        parents=[json_parent],
        help="Authenticate an account (OAuth2 login or IMAP credential verification).",
    )
    auth_sub = p_auth.add_subparsers(dest="auth_cmd", required=True)
    p_auth_login = auth_sub.add_parser(
        "login",
        parents=[json_parent],
        help="Run MS Graph OAuth2 login or store/verify IMAP authorization code.",
    )
    p_auth_login.add_argument("account", help="Account name to authenticate.")
    p_auth_login.add_argument(
        "--flow",
        choices=["device-code", "pkce"],
        default="device-code",
        help="OAuth2 flow for msgraph accounts (default: device-code).",
    )
    p_auth_login.add_argument(
        "--client-id",
        default=None,
        help="Microsoft Entra / Azure AD Application (client) ID for msgraph (saved to accounts.json before login).",
    )
    p_auth_login.add_argument(
        "--open-web",
        action="store_true",
        default=False,
        help="Open the mailbox IMAP/app-password settings page (or OAuth2 login URL) in your browser.",
    )
    p_auth_login.add_argument(
        "--check-only",
        action="store_true",
        default=False,
        help="Verify already-saved IMAP credentials without prompting for a new password.",
    )
    p_auth_login.add_argument(
        "--password-stdin",
        action="store_true",
        default=False,
        help="Read IMAP authorization code from stdin.",
    )
    p_auth_login.add_argument(
        "--password-env",
        default=None,
        help="Read IMAP authorization code from the named environment variable.",
    )
    p_auth_login.add_argument(
        "--update-password",
        action="store_true",
        default=False,
        help="Prompt for a new IMAP authorization code (default behavior in interactive terminal).",
    )

    # folders
    subparsers.add_parser(
        "folders",
        parents=[json_parent, account_parent],
        help="List folders in a mailbox.",
    )

    # list
    p_list = subparsers.add_parser(
        "list",
        parents=[json_parent, account_parent],
        help="List messages in a folder.",
    )
    p_list.add_argument("--folder", default="INBOX", help="Folder name or ID (default: INBOX).")
    p_list.add_argument("--unread", action="store_true", default=False, help="Show unread messages only.")
    p_list.add_argument("--since", default=None, help="Filter messages since relative duration (e.g. 7d, 24h) or ISO date.")
    p_list.add_argument("--limit", type=int, default=20, help="Maximum messages to return (default: 20).")

    # search
    p_search = subparsers.add_parser(
        "search",
        parents=[json_parent, account_parent],
        help="Search messages by keyword.",
    )
    p_search.add_argument("query", help="Search query text.")
    p_search.add_argument("--folder", default=None, help="Optional folder to restrict search.")
    p_search.add_argument("--since", default=None, help="Filter messages since relative duration (e.g. 7d) or ISO date.")
    p_search.add_argument("--limit", type=int, default=20, help="Maximum messages to return (default: 20).")

    # read
    p_read = subparsers.add_parser(
        "read",
        parents=[json_parent, account_parent],
        help="Read one message (read-only; does not mark unread messages as read).",
    )
    p_read.add_argument("message_id", help="Message ID returned by `list` or `search`.")
    p_read.add_argument("--folder", default="INBOX", help="Folder name (used for bare IMAP UIDs).")
    p_read.add_argument(
        "--body-format",
        choices=["text", "markdown"],
        default="text",
        help="Body output format (default: text).",
    )

    # attachments
    p_att = subparsers.add_parser(
        "attachments",
        parents=[json_parent, account_parent],
        help="List or download attachments for one message.",
    )
    p_att.add_argument("message_id", help="Message ID returned by `list` or `search`.")
    p_att.add_argument("--folder", default="INBOX", help="Folder name (used for bare IMAP UIDs).")
    p_att.add_argument(
        "--save-dir",
        type=Path,
        default=None,
        help="Directory to download attachments into (lists metadata only if omitted).",
    )

    # send
    p_send = subparsers.add_parser(
        "send",
        parents=[json_parent, account_parent, write_guard_parent],
        help="Send an email via SMTP (requires --dry-run or --yes).",
    )
    p_send.add_argument("--to", action="append", required=True, help="Recipient email address (repeatable or comma-separated).")
    p_send.add_argument("--cc", action="append", default=None, help="CC recipient (repeatable or comma-separated).")
    p_send.add_argument("--bcc", action="append", default=None, help="BCC recipient (repeatable or comma-separated).")
    p_send.add_argument("--subject", required=True, help="Email subject.")
    p_send.add_argument("--body", default=None, help="Plain-text body.")
    p_send.add_argument("--body-file", type=Path, default=None, help="Read plain-text body from file path (or '-' for stdin).")
    p_send.add_argument("--attach", action="append", type=Path, default=None, help="Local file path to attach (repeatable).")
    p_send.add_argument(
        "--save-sent",
        action="store_true",
        default=False,
        help="Also APPEND a copy to the IMAP Sent folder after SMTP send.",
    )

    # reply
    p_reply = subparsers.add_parser(
        "reply",
        parents=[json_parent, account_parent, write_guard_parent],
        help="Reply to an existing email via SMTP (requires --dry-run or --yes).",
    )
    p_reply.add_argument("uid", help="Original message ID (e.g. INBOX:123 or bare UID).")
    p_reply.add_argument("--folder", default="INBOX", help="Folder name when uid has no folder prefix.")
    p_reply.add_argument("--subject", default=None, help="Override reply subject (default: Re: <original>).")
    p_reply.add_argument("--body", default=None, help="Reply text.")
    p_reply.add_argument("--body-file", type=Path, default=None, help="Read reply text from file path (or '-' for stdin).")
    p_reply.add_argument("--cc", action="append", default=None, help="Additional CC recipients.")
    p_reply.add_argument("--bcc", action="append", default=None, help="Additional BCC recipients.")
    p_reply.add_argument("--attach", action="append", type=Path, default=None, help="Local file path to attach (repeatable).")
    p_reply.add_argument("--reply-all", action="store_true", default=False, help="Include original To/Cc recipients.")
    p_reply.add_argument("--no-quote", action="store_true", default=False, help="Do not append quoted original message.")
    p_reply.add_argument("--save-sent", action="store_true", default=False, help="Also APPEND to Sent folder.")

    # forward
    p_fwd = subparsers.add_parser(
        "forward",
        parents=[json_parent, account_parent, write_guard_parent],
        help="Forward an existing email via SMTP (requires --dry-run or --yes).",
    )
    p_fwd.add_argument("uid", help="Original message ID (e.g. INBOX:123 or bare UID).")
    p_fwd.add_argument("--to", action="append", required=True, help="Forward recipient(s).")
    p_fwd.add_argument("--folder", default="INBOX", help="Folder name when uid has no folder prefix.")
    p_fwd.add_argument("--subject", default=None, help="Override forward subject (default: Fwd: <original>).")
    p_fwd.add_argument("--body", default=None, help="Optional introductory note before forwarded message.")
    p_fwd.add_argument("--body-file", type=Path, default=None, help="Read introductory note from file path (or '-' for stdin).")
    p_fwd.add_argument("--cc", action="append", default=None, help="CC recipients.")
    p_fwd.add_argument("--bcc", action="append", default=None, help="BCC recipients.")
    p_fwd.add_argument("--attach", action="append", type=Path, default=None, help="Extra local file attachment(s).")
    p_fwd.add_argument(
        "--no-original-attachments",
        action="store_true",
        default=False,
        help="Do not include attachments from the original message.",
    )
    p_fwd.add_argument("--save-sent", action="store_true", default=False, help="Also APPEND to Sent folder.")

    # draft
    p_draft = subparsers.add_parser(
        "draft",
        parents=[json_parent],
        help="Manage mailbox drafts (save).",
    )
    draft_sub = p_draft.add_subparsers(dest="draft_cmd", required=True)
    p_draft_save = draft_sub.add_parser(
        "save",
        parents=[json_parent, account_parent, write_guard_parent],
        help="Save a draft into the mailbox Drafts folder via IMAP APPEND (requires --dry-run or --yes).",
    )
    p_draft_save.add_argument("--to", action="append", default=None, help="Draft recipient(s).")
    p_draft_save.add_argument("--cc", action="append", default=None, help="Draft CC recipient(s).")
    p_draft_save.add_argument("--bcc", action="append", default=None, help="Draft BCC recipient(s).")
    p_draft_save.add_argument("--subject", default="", help="Draft subject.")
    p_draft_save.add_argument("--body", default=None, help="Draft plain-text body.")
    p_draft_save.add_argument("--body-file", type=Path, default=None, help="Read draft body from file path (or '-' for stdin).")
    p_draft_save.add_argument("--attach", action="append", type=Path, default=None, help="Local file attachment(s).")
    p_draft_save.add_argument("--folder", default=None, help="Explicit Drafts folder override (auto-detected by default).")

    # mark
    p_mark = subparsers.add_parser(
        "mark",
        parents=[json_parent, account_parent, write_guard_parent],
        help="Mark messages read/unread/starred/unstarred (requires --dry-run or --yes).",
    )
    p_mark.add_argument("uids", nargs="+", help="One or more message IDs (e.g. INBOX:101 or bare UID).")
    p_mark.add_argument("--folder", default="INBOX", help="Folder name for bare numeric UIDs.")
    p_mark.add_argument("--read", action="store_true", default=False, help="Add \\Seen flag.")
    p_mark.add_argument("--unread", action="store_true", default=False, help="Remove \\Seen flag.")
    p_mark.add_argument("--star", action="store_true", default=False, help="Add \\Flagged flag.")
    p_mark.add_argument("--unstar", action="store_true", default=False, help="Remove \\Flagged flag.")

    # move
    p_move = subparsers.add_parser(
        "move",
        parents=[json_parent, account_parent, write_guard_parent],
        help="Move messages to another folder (requires --dry-run or --yes).",
    )
    p_move.add_argument("uids", nargs="+", help="One or more message IDs.")
    p_move.add_argument("--to", required=True, dest="target_folder", help="Destination folder name.")
    p_move.add_argument("--folder", default="INBOX", help="Source folder for bare numeric UIDs.")

    # archive
    p_archive = subparsers.add_parser(
        "archive",
        parents=[json_parent, account_parent, write_guard_parent],
        help="Archive messages into the Archive folder (requires --dry-run or --yes).",
    )
    p_archive.add_argument("uids", nargs="+", help="One or more message IDs.")
    p_archive.add_argument("--folder", default="INBOX", help="Source folder for bare numeric UIDs.")
    p_archive.add_argument("--to", default=None, dest="target_folder", help="Override detected Archive folder.")

    # delete
    p_delete = subparsers.add_parser(
        "delete",
        parents=[json_parent, account_parent, write_guard_parent],
        help="Move messages to Trash, or permanently expunge with --expunge (requires --dry-run or --yes).",
    )
    p_delete.add_argument("uids", nargs="+", help="One or more message IDs.")
    p_delete.add_argument("--folder", default="INBOX", help="Source folder for bare numeric UIDs.")
    p_delete.add_argument("--to", default=None, dest="trash_folder", help="Override detected Trash folder.")
    p_delete.add_argument(
        "--expunge",
        action="store_true",
        default=False,
        help="Permanently delete (STORE \\Deleted + EXPUNGE) instead of moving to Trash.",
    )

    return parser


def _handle_account_add(args: argparse.Namespace, store: ConfigStore, as_json: bool) -> int:
    if args.provider == "imap":
        preset_key = args.preset or ("custom" if args.imap_host else None)
        if not preset_key:
            raise ConfigError(
                "For --provider imap, specify --preset (163|126|gmail|qq|buaa|outlook|custom) or --imap-host."
            )
        preset = get_imap_preset(preset_key)
        host = args.imap_host or preset.host
        if not host:
            raise ConfigError("IMAP hostname is required. Pass --imap-host <host>.")
        port = args.imap_port if args.imap_port is not None else preset.port
        use_ssl = not args.no_ssl if args.no_ssl else preset.use_ssl
        send_id = bool(args.imap_send_id or preset.send_id)
        smtp_host = args.smtp_host or preset.smtp_host or None
        smtp_security = args.smtp_security or (preset.smtp_security if smtp_host else None)
        smtp_port = args.smtp_port
        if smtp_port is None and smtp_host:
            if preset.smtp_host and smtp_security == preset.smtp_security:
                smtp_port = preset.smtp_port
            else:
                smtp_port = 465 if smtp_security == "ssl" else (587 if smtp_security == "starttls" else 25)

        account = AccountConfig(
            name=args.name,
            provider="imap",
            email=args.email,
            default=args.default,
            preset=preset.name,
            imap_host=host,
            imap_port=port,
            imap_use_ssl=use_ssl,
            imap_send_id=send_id,
            smtp_host=smtp_host,
            smtp_port=smtp_port,
            smtp_security=smtp_security,
        )
    else:
        client_id = (args.client_id or os.environ.get("MAIL_CLI_MSGRAPH_CLIENT_ID", "")).strip() or None
        account = AccountConfig(
            name=args.name,
            provider="msgraph",
            email=args.email,
            default=args.default,
            smtp_host=args.smtp_host,
            smtp_port=args.smtp_port,
            smtp_security=args.smtp_security,
            msgraph_client_id=client_id,
            msgraph_tenant=args.tenant,
            msgraph_scopes=list(DEFAULT_SCOPES),
        )

    saved = store.add_account(account, replace=args.force)

    saved_password = False
    if saved.provider == "imap" and args.password_env:
        secret = os.environ.get(args.password_env, "")
        if not secret:
            raise ConfigError(f"Environment variable {args.password_env!r} is empty or unset.")
        preset_meta = get_preset_for_account(saved.preset, saved.imap_host)
        cleaned = sanitize_imap_secret(
            secret,
            strip_internal_spaces=bool(preset_meta and preset_meta.strip_internal_spaces),
        )
        store.save_credentials(saved.name, {"username": saved.email, "password": cleaned})
        saved_password = True

    if saved.provider == "msgraph" and not saved.msgraph_client_id:
        next_step = f"mail-cli auth login {saved.name} --client-id <azure-app-client-id> --open-web"
    else:
        next_step = f"mail-cli auth login {saved.name}"
    result = {
        "status": "added",
        "account": saved.to_dict(),
        "credentials_saved": saved_password,
        "next_step": next_step,
    }
    if as_json:
        _emit_json(result)
    else:
        print(f"Added account '{saved.name}' ({saved.provider}: {saved.email}).")
        if saved_password:
            print(f"Credentials saved to {store.credential_path(saved.name)} (0600).")
        print(f"Next step: {next_step}")
    return 0


def _handle_account_list(store: ConfigStore, as_json: bool) -> int:
    accounts = store.load_accounts()
    rows_json = []
    rows_table = []
    for acc in accounts:
        creds = store.load_credentials(acc.name)
        has_creds = bool(creds)
        endpoint = (
            f"{acc.imap_host}:{acc.imap_port}"
            if acc.provider == "imap"
            else f"graph:{acc.msgraph_tenant}"
        )
        smtp_info: dict[str, Any] | None = None
        if acc.provider == "imap":
            try:
                sh, sp, ss = resolve_smtp_settings(acc)
                smtp_info = {"host": sh, "port": sp, "security": ss}
            except ConfigError:
                smtp_info = None
        rows_json.append(
            {
                **acc.to_dict(),
                "effective_smtp": smtp_info,
                "has_credentials": has_creds,
            }
        )
        rows_table.append(
            [
                f"{acc.name}{'*' if acc.default else ''}",
                acc.provider,
                acc.email,
                endpoint,
                "configured" if has_creds else "not logged in",
            ]
        )

    if as_json:
        _emit_json({"accounts": rows_json, "count": len(rows_json)})
    else:
        if not rows_table:
            print("No accounts configured. Run `mail-cli account add --help` to get started.")
        else:
            print(render_table(["NAME", "PROVIDER", "EMAIL", "ENDPOINT", "AUTH"], rows_table))
    return 0


def _handle_account_remove(args: argparse.Namespace, store: ConfigStore, as_json: bool) -> int:
    removed = store.remove_account(args.name)
    if as_json:
        _emit_json({"status": "removed", "account": removed.name})
    else:
        print(f"Removed account '{removed.name}' and its local credentials.")
    return 0


def _verify_imap_connection(
    provider: MailProvider,
    username: str,
    password: str,
) -> dict[str, Any]:
    """Verify IMAP credentials in memory before persisting to disk."""
    sig = inspect.signature(provider.check_connection)
    if "credentials_override" in sig.parameters:
        return provider.check_connection(credentials_override=(username, password))  # type: ignore[call-arg]
    return provider.check_connection()


def _open_url_safely(url: str, browser_opener: BrowserOpener) -> bool:
    try:
        return bool(browser_opener(url))
    except Exception:
        return False


def _handle_auth_login(
    args: argparse.Namespace,
    store: ConfigStore,
    provider_factory: ProviderFactory,
    as_json: bool,
    *,
    browser_opener: BrowserOpener = webbrowser.open,
    input_fn: InputFn = input,
    password_prompt_fn: PasswordPromptFn = getpass.getpass,
    is_tty: bool | None = None,
) -> int:
    account = store.get_account(args.account)
    if account.provider == "msgraph":
        override_cid = (getattr(args, "client_id", None) or os.environ.get("MAIL_CLI_MSGRAPH_CLIENT_ID", "")).strip()
        if override_cid and override_cid != account.msgraph_client_id:
            account.msgraph_client_id = override_cid
            store.add_account(account, replace=True)
    provider = provider_factory(account, store)
    tty_mode = sys.stdin.isatty() if is_tty is None else is_tty

    if account.provider == "msgraph":
        if not isinstance(provider, MsGraphProvider):
            raise ConfigError("Unexpected provider instance for msgraph account.")

        opened_once = [False]

        def _prompt(message: str) -> None:
            print(message, file=sys.stderr, flush=True)
            if args.open_web and not opened_once[0]:
                match = _URL_RE.search(message)
                if match:
                    opened_once[0] = True
                    url = match.group(0).rstrip(".,)")
                    if _open_url_safely(url, browser_opener):
                        print(f"已在浏览器打开授权页: {url}", file=sys.stderr, flush=True)

        if args.flow == "pkce":
            info = provider.login_pkce(on_prompt=_prompt)
        else:
            info = provider.login_device_code(on_prompt=_prompt)

        check = provider.check_connection()
        payload = {
            "status": "authenticated",
            "account": account.name,
            "provider": "msgraph",
            "auth": info,
            "connection": check,
        }
        if as_json:
            _emit_json(payload)
        else:
            print(f"Authenticated '{account.name}' via Microsoft Graph ({args.flow}).")
            print(f"Token saved to {store.credential_path(account.name)} (0600).")
        return 0

    # IMAP login flow
    preset = get_preset_for_account(account.preset, account.imap_host)
    strip_spaces = bool(preset and preset.strip_internal_spaces)
    web_url = preset.web_url if preset else ""
    secret_label = preset.secret_label if preset else "IMAP 客户端授权码 / 专用密码"

    if args.check_only:
        check = provider.check_connection()
        payload = {
            "status": "authenticated",
            "account": account.name,
            "provider": "imap",
            "connection": check,
        }
        if as_json:
            _emit_json(payload)
        else:
            print(f"Verified saved IMAP credentials for '{account.name}' ({account.imap_host}:{account.imap_port}).")
        return 0

    if args.open_web and web_url:
        opened = _open_url_safely(web_url, browser_opener)
        if not as_json:
            if opened:
                print(f"已在默认浏览器打开设置页: {web_url}", file=sys.stderr)
            else:
                print(f"请手动在浏览器打开设置页: {web_url}", file=sys.stderr)

    raw_password: str | None = None
    if args.password_env:
        raw_password = os.environ.get(args.password_env, "")
        if not raw_password:
            raise AuthError(f"Environment variable {args.password_env!r} is empty or unset.")
    elif args.password_stdin:
        raw_password = sys.stdin.read()
        if not raw_password.strip():
            raise AuthError("No password received on stdin.")
    else:
        if not tty_mode:
            existing = store.load_credentials(account.name)
            if existing and existing.get("password") and not args.update_password:
                check = provider.check_connection()
                payload = {
                    "status": "authenticated",
                    "account": account.name,
                    "provider": "imap",
                    "connection": check,
                }
                if as_json:
                    _emit_json(payload)
                else:
                    print(f"Verified IMAP login for '{account.name}' ({account.imap_host}:{account.imap_port}).")
                return 0
            raise AuthError(
                "No IMAP authorization code saved and stdin is non-interactive. "
                "Use --password-env VAR or --password-stdin."
            )

        if not as_json:
            print(
                f"正在配置 IMAP 账号 '{account.name}' ({account.email} -> {account.imap_host}:{account.imap_port})",
                file=sys.stderr,
            )
            print(f"需要填写: {secret_label}", file=sys.stderr)
            if preset and preset.auth_steps:
                for step in preset.auth_steps:
                    print(f"  {step}", file=sys.stderr)
            if web_url and not args.open_web:
                try:
                    answer = input_fn(f"是否现在用浏览器打开 {web_url} 获取授权码？[y/N]: ").strip().lower()
                except EOFError:
                    answer = ""
                if answer in {"y", "yes"}:
                    if _open_url_safely(web_url, browser_opener):
                        print(f"已打开浏览器: {web_url}", file=sys.stderr)
                    else:
                        print(f"无法自动唤起浏览器，请手动访问: {web_url}", file=sys.stderr)

        raw_password = password_prompt_fn(f"请输入 {secret_label} ({account.email}): ")

    password = sanitize_imap_secret(raw_password, strip_internal_spaces=strip_spaces)
    if not password:
        raise AuthError("输入的授权码 / 密码为空，已取消保存。")

    # Verify credentials BEFORE writing them to disk so failed attempts never pollute credentials/<name>.json.
    check = _verify_imap_connection(provider, account.email, password)
    store.save_credentials(account.name, {"username": account.email, "password": password})

    payload = {
        "status": "authenticated",
        "account": account.name,
        "provider": "imap",
        "connection": check,
    }
    if as_json:
        _emit_json(payload)
    else:
        print(f"Verified IMAP login for '{account.name}' ({account.imap_host}:{account.imap_port}).")
        print(f"Credentials stored at {store.credential_path(account.name)} (0600).")
    return 0


def _handle_doctor(
    args: argparse.Namespace,
    store: ConfigStore,
    provider_factory: ProviderFactory,
    as_json: bool,
) -> int:
    perm_checks = store.check_permissions()
    all_accounts = store.load_accounts()
    if args.account:
        accounts = [store.get_account(args.account)]
    else:
        accounts = all_accounts

    account_reports: list[dict[str, Any]] = []
    overall_ok = all(item["ok"] for item in perm_checks)

    for acc in accounts:
        creds = store.load_credentials(acc.name)
        report: dict[str, Any] = {
            "name": acc.name,
            "provider": acc.provider,
            "email": acc.email,
            "default": acc.default,
            "credentials_present": bool(creds),
            "ok": True,
        }
        if acc.provider == "imap":
            try:
                sh, sp, ss = resolve_smtp_settings(acc)
                report["smtp"] = {"host": sh, "port": sp, "security": ss}
            except ConfigError:
                report["smtp"] = None
        if not creds:
            report["ok"] = False
            if acc.provider == "msgraph" and not acc.msgraph_client_id:
                report["status"] = "missing_client_id"
                report["detail"] = (
                    f"Run `mail-cli auth login {acc.name} --client-id <azure-app-client-id> --open-web` "
                    "(after creating a free Microsoft Entra public client app with Mail.ReadWrite & Mail.Send)."
                )
            else:
                report["status"] = "missing_credentials"
                report["detail"] = f"Run `mail-cli auth login {acc.name}` to configure credentials."
            overall_ok = False
        elif acc.provider == "msgraph":
            expires_at = float(creds.get("expires_at") or 0)
            has_refresh = bool(creds.get("refresh_token"))
            expired = expires_at > 0 and time.time() >= expires_at
            report["token_expired"] = expired
            report["has_refresh_token"] = has_refresh
            if expired and not has_refresh:
                report["ok"] = False
                report["status"] = "token_expired"
                overall_ok = False
            elif args.offline:
                report["status"] = "credentials_ok_offline"
            else:
                try:
                    conn = provider_factory(acc, store).check_connection()
                    report["status"] = "connected"
                    report["connection"] = conn
                except MailCLIError as exc:
                    report["ok"] = False
                    report["status"] = "connection_failed"
                    report["detail"] = str(exc)
                    overall_ok = False
        else:
            if not creds.get("password"):
                report["ok"] = False
                report["status"] = "missing_password"
                overall_ok = False
            elif args.offline:
                report["status"] = "credentials_ok_offline"
            else:
                try:
                    conn = provider_factory(acc, store).check_connection()
                    report["status"] = "connected"
                    report["connection"] = conn
                except MailCLIError as exc:
                    report["ok"] = False
                    report["status"] = "connection_failed"
                    report["detail"] = str(exc)
                    overall_ok = False

        account_reports.append(report)

    result = {
        "ok": overall_ok,
        "version": __version__,
        "config_dir": str(store.config_dir),
        "permissions": perm_checks,
        "accounts": account_reports,
    }

    if as_json:
        _emit_json(result)
    else:
        print(f"mail-cli {__version__} doctor ({'OK' if overall_ok else 'ISSUES FOUND'})")
        print(f"Config directory: {store.config_dir}")
        for item in perm_checks:
            state = "OK" if item["ok"] else "WARN"
            actual = item["actual"] or "not created yet"
            print(f"  [{state}] {item['kind']}: {item['path']} (mode={actual}, expected={item['expected']})")
        if not account_reports:
            print("Accounts: none configured yet.")
        else:
            print("Accounts:")
            for rep in account_reports:
                state = "OK" if rep["ok"] else "FAIL"
                extra = f" - {rep['detail']}" if rep.get("detail") else ""
                print(f"  [{state}] {rep['name']} ({rep['provider']}, {rep['email']}): {rep['status']}{extra}")

    return 0 if overall_ok else 1


def _handle_folders(
    args: argparse.Namespace,
    store: ConfigStore,
    provider_factory: ProviderFactory,
    as_json: bool,
) -> int:
    account = store.get_account(args.account)
    folders = provider_factory(account, store).list_folders()

    if as_json:
        _emit_json({"account": account.name, "folders": [f.to_dict() for f in folders]})
    else:
        if not folders:
            print("No folders found.")
        else:
            rows = [
                [
                    f.name,
                    f.display_name,
                    "-" if f.total_count is None else str(f.total_count),
                    "-" if f.unread_count is None else str(f.unread_count),
                ]
                for f in folders
            ]
            print(render_table(["NAME", "DISPLAY", "TOTAL", "UNREAD"], rows))
    return 0


def _handle_list(
    args: argparse.Namespace,
    store: ConfigStore,
    provider_factory: ProviderFactory,
    as_json: bool,
) -> int:
    account = store.get_account(args.account)
    since_dt = parse_since(args.since) if args.since else None
    if args.limit <= 0:
        raise ConfigError("--limit must be a positive integer.")

    messages = provider_factory(account, store).list_messages(
        folder=args.folder,
        unread=args.unread,
        since=since_dt,
        limit=args.limit,
    )

    if as_json:
        _emit_json(
            {
                "account": account.name,
                "folder": args.folder,
                "count": len(messages),
                "messages": [m.to_dict() for m in messages],
            }
        )
    else:
        if not messages:
            print(f"No messages found in {args.folder}.")
        else:
            rows = [
                [
                    m.id,
                    "U" if not m.is_read else " ",
                    format_short_date(m.date),
                    m.sender.name or m.sender.address,
                    m.subject or "(no subject)",
                ]
                for m in messages
            ]
            print(render_table(["ID", "ST", "DATE", "FROM", "SUBJECT"], rows, max_widths=[24, 2, 16, 24, 52]))
    return 0


def _handle_search(
    args: argparse.Namespace,
    store: ConfigStore,
    provider_factory: ProviderFactory,
    as_json: bool,
) -> int:
    account = store.get_account(args.account)
    since_dt = parse_since(args.since) if args.since else None
    if args.limit <= 0:
        raise ConfigError("--limit must be a positive integer.")

    messages = provider_factory(account, store).search_messages(
        args.query,
        folder=args.folder,
        since=since_dt,
        limit=args.limit,
    )

    if as_json:
        _emit_json(
            {
                "account": account.name,
                "query": args.query,
                "folder": args.folder,
                "count": len(messages),
                "messages": [m.to_dict() for m in messages],
            }
        )
    else:
        if not messages:
            print(f"No messages matched {args.query!r}.")
        else:
            rows = [
                [
                    m.id,
                    "U" if not m.is_read else " ",
                    format_short_date(m.date),
                    m.sender.name or m.sender.address,
                    m.subject or "(no subject)",
                ]
                for m in messages
            ]
            print(render_table(["ID", "ST", "DATE", "FROM", "SUBJECT"], rows, max_widths=[24, 2, 16, 24, 52]))
    return 0


def _handle_read(
    args: argparse.Namespace,
    store: ConfigStore,
    provider_factory: ProviderFactory,
    as_json: bool,
) -> int:
    account = store.get_account(args.account)
    detail = provider_factory(account, store).read_message(args.message_id, folder=args.folder)

    if as_json:
        _emit_json(detail.to_dict(body_format=args.body_format))
    else:
        print(f"ID:      {detail.id}")
        print(f"Account: {detail.account} ({detail.folder})")
        print(f"From:    {detail.sender.format()}")
        if detail.to:
            print(f"To:      {', '.join(a.format() for a in detail.to)}")
        if detail.cc:
            print(f"Cc:      {', '.join(a.format() for a in detail.cc)}")
        print(f"Date:    {detail.date}")
        print(f"Subject: {detail.subject or '(no subject)'}")
        if detail.attachments:
            att_summary = ", ".join(f"{a.filename} ({format_size(a.size)})" for a in detail.attachments)
            print(f"Attach:  {att_summary}")
        print("-" * 72)
        body = detail.body_markdown if args.body_format == "markdown" else detail.body_text
        print(body)
    return 0


def _handle_attachments(
    args: argparse.Namespace,
    store: ConfigStore,
    provider_factory: ProviderFactory,
    as_json: bool,
) -> int:
    account = store.get_account(args.account)
    provider = provider_factory(account, store)

    if args.save_dir is not None:
        saved = provider.download_attachments(args.message_id, args.save_dir, folder=args.folder)
        if as_json:
            _emit_json(
                {
                    "account": account.name,
                    "message_id": args.message_id,
                    "save_dir": str(args.save_dir),
                    "saved": saved,
                }
            )
        else:
            if not saved:
                print("No downloadable attachments found.")
            else:
                for item in saved:
                    print(f"Saved: {item['saved_path']} ({format_size(item['size'])})")
        return 0

    attachments = provider.list_attachments(args.message_id, folder=args.folder)
    if as_json:
        _emit_json(
            {
                "account": account.name,
                "message_id": args.message_id,
                "count": len(attachments),
                "attachments": [a.to_dict() for a in attachments],
            }
        )
    else:
        if not attachments:
            print("No attachments.")
        else:
            rows = [
                [a.id, a.filename, a.content_type, format_size(a.size), "inline" if a.is_inline else "file"]
                for a in attachments
            ]
            print(render_table(["ID", "FILENAME", "TYPE", "SIZE", "KIND"], rows))
    return 0


# ------------------------------------------------------------------
# Write command handlers (all guarded by --dry-run / --yes)
# ------------------------------------------------------------------


def _build_smtp_preview(
    account: AccountConfig,
    msg: OutgoingMessage,
    *,
    save_sent: bool,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if account.provider == "msgraph":
        preview: dict[str, Any] = {
            **msg.to_preview_dict(),
            "transport": "msgraph",
            "graph_api": {
                "method": "POST",
                "endpoint": "https://graph.microsoft.com/v1.0/me/sendMail",
                "tenant": account.msgraph_tenant,
            },
            "save_sent": True,
        }
    else:
        smtp_host, smtp_port, smtp_security = resolve_smtp_settings(account)
        preview = {
            **msg.to_preview_dict(),
            "smtp": {
                "host": smtp_host,
                "port": smtp_port,
                "security": smtp_security,
            },
            "save_sent": save_sent,
        }
    if extra:
        preview.update(extra)
    return preview


def _handle_send(
    args: argparse.Namespace,
    store: ConfigStore,
    provider_factory: ProviderFactory,
    as_json: bool,
) -> int:
    account = store.get_account(args.account)
    to_list = _parse_recipients(args.to)
    cc_list = _parse_recipients(args.cc)
    bcc_list = _parse_recipients(args.bcc)
    if not to_list:
        raise ConfigError("At least one valid --to recipient is required.")
    body = _load_body(args.body, args.body_file)
    attachments = _load_attachments(args.attach)

    msg = OutgoingMessage(
        sender=account.email,
        to=to_list,
        cc=cc_list,
        bcc=bcc_list,
        subject=args.subject,
        body=body,
        attachments=attachments,
    )
    preview = _build_smtp_preview(account, msg, save_sent=args.save_sent)
    if not _require_write_confirmation(
        "send", account, preview, dry_run=args.dry_run, yes=args.yes, as_json=as_json
    ):
        return 0

    result = provider_factory(account, store).send_message(msg, save_sent=args.save_sent)
    if as_json:
        _emit_json(result)
    else:
        print(f"Sent email from '{account.name}' ({account.email}) to {', '.join(to_list)}.")
        print(f"Subject: {msg.subject}")
        if result.get("smtp", {}).get("message_id_header"):
            print(f"Message-ID: {result['smtp']['message_id_header']}")
    return 0


def _handle_reply(
    args: argparse.Namespace,
    store: ConfigStore,
    provider_factory: ProviderFactory,
    as_json: bool,
) -> int:
    account = store.get_account(args.account)
    provider = provider_factory(account, store)
    original = provider.read_message(args.uid, folder=args.folder)

    # Determine reply recipients (Reply-To preferred over From)
    primary_targets = original.reply_to if original.reply_to else [original.sender]
    to_addrs = [a.address for a in primary_targets if a.address]
    if not to_addrs:
        raise ConfigError(f"Original message {original.id!r} has no valid sender/Reply-To address.")

    cc_addrs = _parse_recipients(args.cc)
    if args.reply_all:
        own_lower = account.email.strip().lower()
        existing_lower = {a.lower() for a in [*to_addrs, *cc_addrs]}
        for addr in [*original.to, *original.cc]:
            if addr.address and addr.address.lower() not in existing_lower and addr.address.lower() != own_lower:
                cc_addrs.append(addr.address)
                existing_lower.add(addr.address.lower())

    bcc_addrs = _parse_recipients(args.bcc)
    subject = args.subject
    if subject is None:
        orig_subj = original.subject.strip()
        subject = orig_subj if orig_subj.lower().startswith("re:") else f"Re: {orig_subj or '(no subject)'}"

    reply_text = _load_body(args.body, args.body_file)
    if not args.no_quote:
        quoted = _quote_original_body(original)
        body = f"{reply_text.rstrip()}\n\n{quoted}" if reply_text.strip() else quoted
    else:
        body = reply_text

    refs_parts = [p for p in [original.references_header.strip(), original.message_id_header.strip()] if p]
    references = " ".join(refs_parts)
    attachments = _load_attachments(args.attach)

    msg = OutgoingMessage(
        sender=account.email,
        to=to_addrs,
        cc=cc_addrs,
        bcc=bcc_addrs,
        subject=subject,
        body=body,
        in_reply_to=original.message_id_header,
        references=references,
        attachments=attachments,
    )
    preview = _build_smtp_preview(
        account,
        msg,
        save_sent=args.save_sent,
        extra={"reply_to_message": original.id, "reply_all": args.reply_all},
    )
    if not _require_write_confirmation(
        "reply", account, preview, dry_run=args.dry_run, yes=args.yes, as_json=as_json
    ):
        return 0

    result = provider.send_message(msg, save_sent=args.save_sent)
    result["reply_to_message"] = original.id
    if as_json:
        _emit_json(result)
    else:
        print(f"Replied to {original.id} -> {', '.join(to_addrs)} (Subject: {subject}).")
    return 0


def _handle_forward(
    args: argparse.Namespace,
    store: ConfigStore,
    provider_factory: ProviderFactory,
    as_json: bool,
) -> int:
    account = store.get_account(args.account)
    provider = provider_factory(account, store)
    to_list = _parse_recipients(args.to)
    if not to_list:
        raise ConfigError("At least one valid --to recipient is required for forward.")
    cc_list = _parse_recipients(args.cc)
    bcc_list = _parse_recipients(args.bcc)

    original = provider.read_message(args.uid, folder=args.folder)
    subject = args.subject
    if subject is None:
        orig_subj = original.subject.strip()
        if orig_subj.lower().startswith(("fwd:", "fw:")):
            subject = orig_subj
        else:
            subject = f"Fwd: {orig_subj or '(no subject)'}"

    intro = _load_body(args.body, args.body_file)
    body = _format_forwarded_body(original, intro)

    attachments: list[DraftAttachment] = []
    if not args.no_original_attachments and original.attachments:
        if args.dry_run or not args.yes:
            for att in original.attachments:
                if not att.is_inline:
                    attachments.append(
                        DraftAttachment(
                            filename=att.filename,
                            content_type=att.content_type,
                            size=att.size,
                        )
                    )
        else:
            attachments.extend(provider.get_attachment_payloads(args.uid, folder=args.folder))

    attachments.extend(_load_attachments(args.attach))

    msg = OutgoingMessage(
        sender=account.email,
        to=to_list,
        cc=cc_list,
        bcc=bcc_list,
        subject=subject,
        body=body,
        attachments=attachments,
    )
    preview = _build_smtp_preview(
        account,
        msg,
        save_sent=args.save_sent,
        extra={
            "forwarded_message": original.id,
            "include_original_attachments": not args.no_original_attachments,
        },
    )
    if not _require_write_confirmation(
        "forward", account, preview, dry_run=args.dry_run, yes=args.yes, as_json=as_json
    ):
        return 0

    result = provider.send_message(msg, save_sent=args.save_sent)
    result["forwarded_message"] = original.id
    if as_json:
        _emit_json(result)
    else:
        print(f"Forwarded {original.id} -> {', '.join(to_list)} (Subject: {subject}).")
    return 0


def _handle_draft_save(
    args: argparse.Namespace,
    store: ConfigStore,
    provider_factory: ProviderFactory,
    as_json: bool,
) -> int:
    account = store.get_account(args.account)
    provider = provider_factory(account, store)
    to_list = _parse_recipients(args.to)
    cc_list = _parse_recipients(args.cc)
    bcc_list = _parse_recipients(args.bcc)
    body = _load_body(args.body, args.body_file)
    attachments = _load_attachments(args.attach)

    if not any([to_list, cc_list, bcc_list, args.subject.strip(), body.strip(), attachments]):
        raise ConfigError("Draft is empty. Provide at least one of --to, --subject, --body, --body-file, or --attach.")

    msg = OutgoingMessage(
        sender=account.email,
        to=to_list,
        cc=cc_list,
        bcc=bcc_list,
        subject=args.subject,
        body=body,
        attachments=attachments,
    )
    target_folder = provider.resolve_special_folder("drafts", override=args.folder, live=False)
    if account.provider == "msgraph":
        preview = {
            **msg.to_preview_dict(),
            "transport": "msgraph",
            "target_folder": target_folder,
            "graph_api": "POST https://graph.microsoft.com/v1.0/me/messages",
        }
    else:
        preview = {
            **msg.to_preview_dict(),
            "target_folder": target_folder,
            "folder_auto_detect": args.folder is None,
            "imap_command": f'APPEND "{target_folder}" (\\Draft \\Seen)',
        }
    if not _require_write_confirmation(
        "draft save", account, preview, dry_run=args.dry_run, yes=args.yes, as_json=as_json
    ):
        return 0

    result = provider.save_draft(msg, folder=args.folder)
    if as_json:
        _emit_json(result)
    else:
        uid_note = f" (ID: {result['id']})" if result.get("id") else ""
        print(f"Saved draft in '{result['folder']}'{uid_note} for account '{account.name}'.")
    return 0


def _handle_mark(
    args: argparse.Namespace,
    store: ConfigStore,
    provider_factory: ProviderFactory,
    as_json: bool,
) -> int:
    if args.read and args.unread:
        raise ConfigError("Cannot specify both --read and --unread.")
    if args.star and args.unstar:
        raise ConfigError("Cannot specify both --star and --unstar.")
    read_val: bool | None = True if args.read else (False if args.unread else None)
    star_val: bool | None = True if args.star else (False if args.unstar else None)
    if read_val is None and star_val is None:
        raise ConfigError("Specify at least one flag: --read, --unread, --star, or --unstar.")

    account = store.get_account(args.account)
    add_flags: list[str] = []
    remove_flags: list[str] = []
    if read_val is True:
        add_flags.append("\\Seen")
    elif read_val is False:
        remove_flags.append("\\Seen")
    if star_val is True:
        add_flags.append("\\Flagged")
    elif star_val is False:
        remove_flags.append("\\Flagged")

    if account.provider == "msgraph":
        preview = {
            "transport": "msgraph",
            "targets": list(args.uids),
            "add_flags": add_flags,
            "remove_flags": remove_flags,
            "graph_api": [f"PATCH /me/messages/{mid}" for mid in args.uids],
        }
    else:
        grouped = _group_message_ids(args.uids, args.folder)
        imap_commands: list[str] = []
        for src_folder, uids in grouped.items():
            uid_set = ",".join(uids)
            if add_flags:
                imap_commands.append(f'SELECT "{src_folder}" -> UID STORE {uid_set} +FLAGS ({" ".join(add_flags)})')
            if remove_flags:
                imap_commands.append(f'SELECT "{src_folder}" -> UID STORE {uid_set} -FLAGS ({" ".join(remove_flags)})')
        preview = {
            "targets": grouped,
            "add_flags": add_flags,
            "remove_flags": remove_flags,
            "imap_commands": imap_commands,
        }
    if not _require_write_confirmation(
        "mark", account, preview, dry_run=args.dry_run, yes=args.yes, as_json=as_json
    ):
        return 0

    result = provider_factory(account, store).mark_messages(
        args.uids,
        folder=args.folder,
        read=read_val,
        starred=star_val,
    )
    if as_json:
        _emit_json(result)
    else:
        print(
            f"Updated flags on {result['count']} message(s) in '{account.name}' "
            f"(+{result['added_flags']} -{result['removed_flags']})."
        )
    return 0


def _handle_move(
    args: argparse.Namespace,
    store: ConfigStore,
    provider_factory: ProviderFactory,
    as_json: bool,
) -> int:
    account = store.get_account(args.account)
    target = args.target_folder.strip()
    if not target:
        raise ConfigError("--to folder cannot be empty.")
    if account.provider == "msgraph":
        preview = {
            "transport": "msgraph",
            "targets": list(args.uids),
            "target_folder": target,
            "graph_api": [f"POST /me/messages/{mid}/move -> {target}" for mid in args.uids],
        }
    else:
        grouped = _group_message_ids(args.uids, args.folder)
        imap_commands = [
            f'SELECT "{src}" -> UID MOVE {",".join(uids)} "{target}" (fallback: COPY + STORE \\Deleted + EXPUNGE)'
            for src, uids in grouped.items()
        ]
        preview = {
            "targets": grouped,
            "target_folder": target,
            "imap_commands": imap_commands,
        }
    if not _require_write_confirmation(
        "move", account, preview, dry_run=args.dry_run, yes=args.yes, as_json=as_json
    ):
        return 0

    result = provider_factory(account, store).move_messages(
        args.uids, target, folder=args.folder
    )
    if as_json:
        _emit_json(result)
    else:
        print(f"Moved {result['count']} message(s) to '{result['target_folder']}' in '{account.name}'.")
    return 0


def _handle_archive(
    args: argparse.Namespace,
    store: ConfigStore,
    provider_factory: ProviderFactory,
    as_json: bool,
) -> int:
    account = store.get_account(args.account)
    provider = provider_factory(account, store)
    target = provider.resolve_special_folder("archive", override=args.target_folder, live=False)
    if account.provider == "msgraph":
        preview = {
            "transport": "msgraph",
            "targets": list(args.uids),
            "target_folder": target,
            "graph_api": [f"POST /me/messages/{mid}/move -> {target}" for mid in args.uids],
        }
    else:
        grouped = _group_message_ids(args.uids, args.folder)
        imap_commands = [
            f'SELECT "{src}" -> UID MOVE {",".join(uids)} "{target}" (fallback: COPY + STORE \\Deleted + EXPUNGE)'
            for src, uids in grouped.items()
        ]
        preview = {
            "targets": grouped,
            "target_folder": target,
            "folder_auto_detect": args.target_folder is None,
            "imap_commands": imap_commands,
        }
    if not _require_write_confirmation(
        "archive", account, preview, dry_run=args.dry_run, yes=args.yes, as_json=as_json
    ):
        return 0

    result = provider.archive_messages(
        args.uids, folder=args.folder, target_folder=args.target_folder
    )
    if as_json:
        _emit_json(result)
    else:
        print(f"Archived {result['count']} message(s) to '{result['target_folder']}' in '{account.name}'.")
    return 0


def _handle_delete(
    args: argparse.Namespace,
    store: ConfigStore,
    provider_factory: ProviderFactory,
    as_json: bool,
) -> int:
    account = store.get_account(args.account)
    provider = provider_factory(account, store)

    if args.expunge:
        if account.provider == "msgraph":
            preview: dict[str, Any] = {
                "transport": "msgraph",
                "targets": list(args.uids),
                "expunge": True,
                "warning": "彻底删除不可恢复（将直接执行 DELETE /me/messages/{id}）",
                "graph_api": [f"DELETE /me/messages/{mid}" for mid in args.uids],
            }
        else:
            grouped = _group_message_ids(args.uids, args.folder)
            imap_commands = [
                f'SELECT "{src}" -> UID STORE {",".join(uids)} +FLAGS (\\Deleted) + EXPUNGE (PERMANENT)'
                for src, uids in grouped.items()
            ]
            preview = {
                "targets": grouped,
                "expunge": True,
                "warning": "彻底删除不可恢复（将直接执行 STORE \\Deleted + EXPUNGE）",
                "imap_commands": imap_commands,
            }
    else:
        trash = provider.resolve_special_folder("trash", override=args.trash_folder, live=False)
        if account.provider == "msgraph":
            preview = {
                "transport": "msgraph",
                "targets": list(args.uids),
                "expunge": False,
                "target_folder": trash,
                "graph_api": [f"POST /me/messages/{mid}/move -> {trash}" for mid in args.uids],
            }
        else:
            grouped = _group_message_ids(args.uids, args.folder)
            imap_commands = [
                f'SELECT "{src}" -> UID MOVE {",".join(uids)} "{trash}" (fallback: COPY + STORE \\Deleted + EXPUNGE)'
                for src, uids in grouped.items()
            ]
            preview = {
                "targets": grouped,
                "expunge": False,
                "target_folder": trash,
                "folder_auto_detect": args.trash_folder is None,
                "imap_commands": imap_commands,
            }

    action_label = "delete --expunge" if args.expunge else "delete"
    if not _require_write_confirmation(
        action_label, account, preview, dry_run=args.dry_run, yes=args.yes, as_json=as_json
    ):
        return 0

    result = provider.delete_messages(
        args.uids,
        folder=args.folder,
        expunge=args.expunge,
        trash_folder=args.trash_folder,
    )
    if as_json:
        _emit_json(result)
    else:
        if result.get("expunged"):
            print(f"Permanently expunged {result['count']} message(s) in '{account.name}'.")
        else:
            print(
                f"Moved {result['count']} message(s) to Trash ('{result['target_folder']}') in '{account.name}'."
            )
    return 0


def main(
    argv: list[str] | None = None,
    *,
    provider_factory: ProviderFactory = create_provider,
    browser_opener: BrowserOpener = webbrowser.open,
    input_fn: InputFn = input,
    password_prompt_fn: PasswordPromptFn = getpass.getpass,
    is_tty: bool | None = None,
) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    as_json = bool(getattr(args, "json", False) or getattr(args, "sub_json", False))
    store = ConfigStore(config_dir=args.config_dir)

    try:
        if args.command == "doctor":
            return _handle_doctor(args, store, provider_factory, as_json)
        if args.command == "account":
            if args.account_cmd == "add":
                return _handle_account_add(args, store, as_json)
            if args.account_cmd == "list":
                return _handle_account_list(store, as_json)
            if args.account_cmd == "remove":
                return _handle_account_remove(args, store, as_json)
        if args.command == "auth" and args.auth_cmd == "login":
            return _handle_auth_login(
                args,
                store,
                provider_factory,
                as_json,
                browser_opener=browser_opener,
                input_fn=input_fn,
                password_prompt_fn=password_prompt_fn,
                is_tty=is_tty,
            )
        if args.command == "folders":
            return _handle_folders(args, store, provider_factory, as_json)
        if args.command == "list":
            return _handle_list(args, store, provider_factory, as_json)
        if args.command == "search":
            return _handle_search(args, store, provider_factory, as_json)
        if args.command == "read":
            return _handle_read(args, store, provider_factory, as_json)
        if args.command == "attachments":
            return _handle_attachments(args, store, provider_factory, as_json)
        if args.command == "send":
            return _handle_send(args, store, provider_factory, as_json)
        if args.command == "reply":
            return _handle_reply(args, store, provider_factory, as_json)
        if args.command == "forward":
            return _handle_forward(args, store, provider_factory, as_json)
        if args.command == "draft" and args.draft_cmd == "save":
            return _handle_draft_save(args, store, provider_factory, as_json)
        if args.command == "mark":
            return _handle_mark(args, store, provider_factory, as_json)
        if args.command == "move":
            return _handle_move(args, store, provider_factory, as_json)
        if args.command == "archive":
            return _handle_archive(args, store, provider_factory, as_json)
        if args.command == "delete":
            return _handle_delete(args, store, provider_factory, as_json)

        raise ConfigError(f"Unsupported command: {args.command}")
    except ConfirmationRequiredError as exc:
        if as_json:
            err_body: dict[str, Any] = {"code": exc.code, "message": str(exc)}
            if exc.preview is not None:
                err_body["preview"] = exc.preview
            _emit_json({"error": err_body}, stream=sys.stderr)
        else:
            if exc.preview is not None:
                print("待确认操作预览：", file=sys.stderr)
                for key, value in exc.preview.items():
                    rendered = json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else str(value)
                    print(f"  {key}: {rendered}", file=sys.stderr)
            print(f"Error [{exc.code}]: {exc}", file=sys.stderr)
        return 1
    except (MailCLIError, ValueError) as exc:
        code = getattr(exc, "code", "INVALID_ARGUMENT")
        if as_json:
            _emit_json({"error": {"code": code, "message": str(exc)}}, stream=sys.stderr)
        else:
            print(f"Error [{code}]: {exc}", file=sys.stderr)
        return 1
