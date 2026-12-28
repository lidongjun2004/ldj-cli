"""Synthetic tests for SMTP sending, IMAP write operations, presets, and --dry-run/--yes guardrails.

All network interactions use local mock TCP SMTP servers or in-memory IMAP/SMTP mocks;
no real mailbox is ever contacted or modified.
"""

from __future__ import annotations

import base64
import json
import socketserver
import threading
from email import message_from_bytes, policy
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from mail_cli.cli import main
from mail_cli.config import ConfigStore
from mail_cli.mime_utils import decode_imap_utf7, encode_imap_utf7
from mail_cli.models import AccountConfig, DraftAttachment, OutgoingMessage
from mail_cli.presets import resolve_smtp_settings
from mail_cli.providers.imap_provider import ImapProvider
from mail_cli.smtp_client import SmtpClient


def _sample_raw_email(
    subject: str = "实验周报通知",
    body: str = "请在周五前提交实验记录。",
    *,
    message_id: str = "<orig-001@example.edu>",
    references: str = "<root-000@example.edu>",
    reply_to: str | None = None,
    attachment_name: str | None = "模板.txt",
) -> bytes:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = "张老师 <teacher@example.edu>"
    msg["To"] = "Alice <alice@example.com>, Bob <bob@example.com>"
    msg["Cc"] = "Carol <carol@example.com>"
    if reply_to:
        msg["Reply-To"] = reply_to
    msg["Date"] = "Mon, 28 Dec 2026 09:00:00 +0800"
    msg["Message-ID"] = message_id
    if references:
        msg["References"] = references
    msg.set_content(body, subtype="plain", charset="utf-8")
    if attachment_name:
        msg.add_attachment(
            b"template-content-utf8",
            maintype="text",
            subtype="plain",
            filename=attachment_name,
        )
    return msg.as_bytes()


class _MockSmtpServer:
    """Minimal local RFC 5321 TCP SMTP server for end-to-end smtplib verification."""

    def __init__(self) -> None:
        self.received: list[dict[str, Any]] = []
        self.auth_users: list[tuple[str, str]] = []
        parent = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                self.wfile.write(b"220 mock.smtp.local ESMTP Ready\r\n")
                self.wfile.flush()
                mail_from = ""
                rcpt_to: list[str] = []
                while True:
                    line = self.rfile.readline()
                    if not line:
                        break
                    text = line.decode("utf-8", errors="replace").strip()
                    upper = text.upper()
                    if upper.startswith("EHLO") or upper.startswith("HELO"):
                        self.wfile.write(b"250-mock.smtp.local\r\n250 AUTH PLAIN LOGIN\r\n")
                    elif upper.startswith("AUTH PLAIN"):
                        parts = text.split(None, 2)
                        if len(parts) == 3:
                            decoded = base64.b64decode(parts[2]).decode("utf-8", errors="replace").split("\x00")
                            if len(decoded) >= 3:
                                parent.auth_users.append((decoded[1], decoded[2]))
                        self.wfile.write(b"235 2.7.0 Authentication successful\r\n")
                    elif upper.startswith("AUTH LOGIN"):
                        self.wfile.write(b"334 VXNlcm5hbWU6\r\n")
                        self.wfile.flush()
                        u = base64.b64decode(self.rfile.readline().strip()).decode("utf-8")
                        self.wfile.write(b"334 UGFzc3dvcmQ6\r\n")
                        self.wfile.flush()
                        p = base64.b64decode(self.rfile.readline().strip()).decode("utf-8")
                        parent.auth_users.append((u, p))
                        self.wfile.write(b"235 2.7.0 Authentication successful\r\n")
                    elif upper.startswith("MAIL FROM:"):
                        mail_from = text.split(":", 1)[1].strip().strip("<>")
                        rcpt_to = []
                        self.wfile.write(b"250 OK\r\n")
                    elif upper.startswith("RCPT TO:"):
                        rcpt_to.append(text.split(":", 1)[1].strip().strip("<>"))
                        self.wfile.write(b"250 OK\r\n")
                    elif upper == "DATA":
                        self.wfile.write(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                        self.wfile.flush()
                        data_lines: list[bytes] = []
                        while True:
                            dl = self.rfile.readline()
                            if not dl or dl in (b".\r\n", b".\n"):
                                break
                            if dl.startswith(b".."):
                                dl = dl[1:]
                            data_lines.append(dl)
                        raw = b"".join(data_lines)
                        parent.received.append(
                            {"mail_from": mail_from, "rcpt_to": list(rcpt_to), "raw": raw}
                        )
                        self.wfile.write(b"250 OK queued\r\n")
                    elif upper == "QUIT":
                        self.wfile.write(b"221 Bye\r\n")
                        self.wfile.flush()
                        break
                    else:
                        self.wfile.write(b"250 OK\r\n")
                    self.wfile.flush()

        self._server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _MockSmtpServer:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._server.shutdown()
        self._server.server_close()


class FakeWriteImapClient:
    """In-memory mock IMAP server supporting LIST flags, APPEND, STORE, MOVE, COPY, EXPUNGE."""

    def __init__(
        self,
        *,
        messages: dict[str, tuple[bytes, bytes]] | None = None,
        capabilities: tuple[str, ...] = ("IMAP4REV1", "UIDPLUS", "MOVE", "SPECIAL-USE"),
        folders: list[tuple[str, str]] | None = None,
    ) -> None:
        self.messages = dict(messages or {"101": (b"", _sample_raw_email())})
        self.capabilities = capabilities
        self.folders = folders or [
            ("\\HasNoChildren", "INBOX"),
            ("\\HasNoChildren \\Drafts", "草稿箱"),
            ("\\HasNoChildren \\Sent", "已发送"),
            ("\\HasNoChildren \\Trash", "已删除"),
            ("\\HasNoChildren \\Archive", "归档"),
        ]
        self.select_calls: list[tuple[str, bool]] = []
        self.appended: list[tuple[str, str, bytes]] = []
        self.uid_calls: list[tuple[str, tuple[Any, ...]]] = []
        self.expunge_called = 0

    def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
        assert user
        assert password
        return "OK", [b"LOGIN ok"]

    def _simple_command(self, name: str, *args: str) -> tuple[str, list[bytes]]:
        del name, args
        return "OK", [b"OK"]

    def noop(self) -> tuple[str, list[bytes]]:
        return "OK", [b"OK"]

    def list(self) -> tuple[str, list[bytes]]:
        out: list[bytes] = []
        for flags, name in self.folders:
            wire = encode_imap_utf7(name)
            out.append(f'({flags}) "/" "{wire}"'.encode("ascii"))
        return "OK", out

    def status(self, mailbox: str, query: str) -> tuple[str, list[bytes]]:
        del mailbox, query
        return "OK", [b'"INBOX" (MESSAGES 1 UNSEEN 1)']

    def select(self, mailbox: str = "INBOX", readonly: bool = False) -> tuple[str, list[bytes]]:
        self.select_calls.append((decode_imap_utf7(mailbox.strip('"')), readonly))
        return "OK", [str(len(self.messages)).encode("ascii")]

    def append(self, mailbox: str, flags: str, date_time: Any, message: bytes) -> tuple[str, list[bytes]]:
        del date_time
        folder_name = decode_imap_utf7(mailbox.strip('"'))
        self.appended.append((folder_name, flags, message))
        return "OK", [b"[APPENDUID 1 777] APPEND completed"]

    def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]:
        cmd = command.lower()
        self.uid_calls.append((cmd, args))
        if cmd == "fetch":
            uid_set = str(args[0])
            out: list[Any] = []
            for uid in [u.strip() for u in uid_set.split(",") if u.strip()]:
                if uid in self.messages:
                    flags, raw = self.messages[uid]
                    meta = f"1 (UID {uid} FLAGS ({flags.decode('ascii')}) BODY[] {{{len(raw)}}})".encode("ascii")
                    out.append((meta, raw))
                    out.append(b")")
            return "OK", out
        if cmd in {"store", "move", "copy", "expunge"}:
            return "OK", [b"OK"]
        return "NO", []

    def expunge(self) -> tuple[str, list[bytes]]:
        self.expunge_called += 1
        return "OK", [b"EXPUNGE ok"]

    def logout(self) -> tuple[str, list[bytes]]:
        return "BYE", [b"LOGOUT"]


class FakeSmtpConnection:
    """In-memory fake smtplib client to test SSL / STARTTLS routing without network."""

    def __init__(self, host: str, port: int, security: str) -> None:
        self.host = host
        self.port = port
        self.security = security
        self.events: list[str] = []
        self.sent: list[tuple[str, list[str], EmailMessage]] = []

    def ehlo(self) -> tuple[int, bytes]:
        self.events.append("ehlo")
        return 250, b"ok"

    def starttls(self, *, context: Any = None) -> tuple[int, bytes]:
        del context
        self.events.append("starttls")
        return 220, b"ready"

    def login(self, user: str, password: str) -> tuple[int, bytes]:
        self.events.append(f"login:{user}")
        assert password
        return 235, b"ok"

    def send_message(self, msg: EmailMessage, from_addr: str, to_addrs: list[str]) -> dict[str, Any]:
        self.events.append("send_message")
        self.sent.append((from_addr, list(to_addrs), msg))
        return {}

    def quit(self) -> tuple[int, bytes]:
        self.events.append("quit")
        return 221, b"bye"


def test_smtp_preset_resolution_and_legacy_accounts_compatibility(tmp_path: Path) -> None:
    # Legacy accounts.json without smtp_* fields must load cleanly and auto-derive SMTP settings
    store = ConfigStore(config_dir=tmp_path / "cfg")
    store.ensure_dirs()
    legacy_payload = {
        "version": 1,
        "accounts": [
            {
                "name": "buaa",
                "provider": "imap",
                "email": "student@example.edu",
                "default": True,
                "preset": "buaa",
                "imap_host": "mail.buaa.edu.cn",
                "imap_port": 993,
                "imap_use_ssl": True,
                "imap_send_id": True,
            },
            {
                "name": "163",
                "provider": "imap",
                "email": "alice@example.com",
                "default": False,
                "preset": "163",
                "imap_host": "imap.163.com",
                "imap_port": 993,
                "imap_use_ssl": True,
                "imap_send_id": True,
            },
            {
                "name": "gmail",
                "provider": "imap",
                "email": "alice@example.org",
                "default": False,
                "preset": "gmail",
                "imap_host": "imap.gmail.com",
                "imap_port": 993,
                "imap_use_ssl": True,
                "imap_send_id": False,
            },
        ],
    }
    store.accounts_file.write_text(json.dumps(legacy_payload), encoding="utf-8")

    buaa = store.get_account("buaa")
    box163 = store.get_account("163")
    gmail = store.get_account("gmail")
    assert resolve_smtp_settings(buaa) == ("mail.buaa.edu.cn", 465, "ssl")
    assert resolve_smtp_settings(box163) == ("smtp.163.com", 465, "ssl")
    assert resolve_smtp_settings(gmail) == ("smtp.gmail.com", 465, "ssl")

    # Outlook & QQ presets and explicit override
    outlook_acc = AccountConfig(name="outlook", provider="imap", email="o@example.com", preset="outlook", imap_host="outlook.office365.com")
    qq_acc = AccountConfig(name="qq", provider="imap", email="q@example.com", preset="qq", imap_host="imap.qq.com")
    custom_acc = AccountConfig(
        name="custom",
        provider="imap",
        email="c@example.com",
        preset="custom",
        imap_host="imap.custom.example",
        smtp_host="relay.custom.example",
        smtp_port=587,
        smtp_security="starttls",
    )
    assert resolve_smtp_settings(outlook_acc) == ("smtp.office365.com", 587, "starttls")
    assert resolve_smtp_settings(qq_acc) == ("smtp.qq.com", 465, "ssl")
    assert resolve_smtp_settings(custom_acc) == ("relay.custom.example", 587, "starttls")


def test_real_local_mock_smtp_server_with_bcc_and_attachment(tmp_path: Path) -> None:
    attach_file = tmp_path / "周报附件.txt"
    attach_file.write_text("测试附件内容", encoding="utf-8")

    with _MockSmtpServer() as server:
        acc = AccountConfig(
            name="local",
            provider="imap",
            email="alice@example.com",
            imap_host="127.0.0.1",
            smtp_host="127.0.0.1",
            smtp_port=server.port,
            smtp_security="none",
        )
        msg = OutgoingMessage(
            sender="alice@example.com",
            to=["bob@example.com"],
            cc=["carol@example.com"],
            bcc=["secret-bcc@example.com"],
            subject="中文测试主题",
            body="正文第一行\n正文第二行",
            attachments=[
                DraftAttachment(
                    filename=attach_file.name,
                    content_type="text/plain",
                    path=attach_file,
                    size=attach_file.stat().st_size,
                )
            ],
        )
        client = SmtpClient(acc)
        _, meta = client.send(msg, username="alice@example.com", password="placeholder-password")

        assert meta["smtp_host"] == "127.0.0.1"
        assert meta["smtp_port"] == server.port
        assert len(server.received) == 1
        rec = server.received[0]
        assert rec["mail_from"] == "alice@example.com"
        assert set(rec["rcpt_to"]) == {"bob@example.com", "carol@example.com", "secret-bcc@example.com"}

        parsed = message_from_bytes(rec["raw"], policy=policy.default)
        assert parsed["Bcc"] is None  # Bcc must NEVER leak into MIME headers
        assert parsed["Cc"] == "carol@example.com"
        assert parsed["Subject"] == "中文测试主题"
        attachments = list(parsed.iter_attachments())
        assert len(attachments) == 1
        assert attachments[0].get_filename() == "周报附件.txt"


def test_starttls_flow_invoked_for_outlook_preset() -> None:
    created: list[FakeSmtpConnection] = []

    def fake_factory(host: str, port: int, security: str, timeout: float) -> FakeSmtpConnection:
        del timeout
        conn = FakeSmtpConnection(host, port, security)
        created.append(conn)
        return conn

    acc = AccountConfig(
        name="outlook",
        provider="imap",
        email="alice@example.com",
        preset="outlook",
        imap_host="outlook.office365.com",
    )
    smtp = SmtpClient(acc, smtp_factory=fake_factory)
    smtp.send(
        OutgoingMessage(sender="alice@example.com", to=["bob@example.com"], subject="hi", body="hello"),
        username="alice@example.com",
        password="placeholder-password",
    )
    assert len(created) == 1
    assert created[0].host == "smtp.office365.com"
    assert created[0].port == 587
    assert created[0].events == ["ehlo", "starttls", "ehlo", "login:alice@example.com", "send_message", "quit"]


def test_imap_write_operations_draft_mark_move_archive_delete_and_fallback(tmp_path: Path) -> None:
    store = ConfigStore(config_dir=tmp_path / "cfg")
    acc = AccountConfig(
        name="box163",
        provider="imap",
        email="alice@example.com",
        preset="163",
        imap_host="imap.163.com",
        imap_port=993,
        imap_send_id=True,
    )
    store.add_account(acc)
    store.save_credentials("box163", {"username": "alice@example.com", "password": "placeholder-code"})

    # 1. Server with MOVE + SPECIAL-USE (\Drafts -> 草稿箱, \Archive -> 归档, \Trash -> 已删除)
    fake_imap = FakeWriteImapClient()
    fake_smtp_conns: list[FakeSmtpConnection] = []

    def smtp_factory(host: str, port: int, security: str, timeout: float) -> FakeSmtpConnection:
        del timeout
        conn = FakeSmtpConnection(host, port, security)
        fake_smtp_conns.append(conn)
        return conn

    provider = ImapProvider(acc, store, imap_factory=lambda *_: fake_imap, smtp_factory=smtp_factory)

    # draft save -> auto-detects 草稿箱 via \Drafts
    draft_res = provider.save_draft(
        OutgoingMessage(sender="alice@example.com", to=["bob@example.com"], subject="草稿主题", body="草稿正文")
    )
    assert draft_res["status"] == "draft_saved"
    assert draft_res["folder"] == "草稿箱"
    assert draft_res["id"] == "草稿箱:777"
    assert fake_imap.appended[-1][0] == "草稿箱"
    assert "\\Draft" in fake_imap.appended[-1][1]

    # send with save_sent=True -> sends via smtp.163.com:465 ssl and appends to 已发送
    send_res = provider.send_message(
        OutgoingMessage(sender="alice@example.com", to=["bob@example.com"], subject="发信测试", body="正文"),
        save_sent=True,
    )
    assert send_res["status"] == "sent"
    assert send_res["saved_sent"]["folder"] == "已发送"
    assert fake_smtp_conns[0].host == "smtp.163.com"

    # mark read + star -> uses readonly=False + UID STORE +FLAGS
    mark_res = provider.mark_messages(["INBOX:101", "102"], folder="INBOX", read=True, starred=True)
    assert mark_res["count"] == 2
    assert ("INBOX", False) in fake_imap.select_calls
    assert any(cmd == "store" and "\\Seen" in str(args) and "\\Flagged" in str(args) for cmd, args in fake_imap.uid_calls)

    # move with MOVE capability -> UID MOVE
    move_res = provider.move_messages(["INBOX:101"], "Projects")
    assert move_res["operations"][0]["method"] == "uid_move"

    # archive -> auto-detects 归档 via \Archive
    arch_res = provider.archive_messages(["INBOX:101"])
    assert arch_res["target_folder"] == "归档"

    # delete default -> moves to 已删除 (\Trash) without expunge
    del_res = provider.delete_messages(["INBOX:101"], expunge=False)
    assert del_res["status"] == "moved_to_trash"
    assert del_res["expunged"] is False
    assert del_res["target_folder"] == "已删除"

    # delete --expunge -> STORE \Deleted + UID EXPUNGE
    exp_res = provider.delete_messages(["INBOX:101"], expunge=True)
    assert exp_res["status"] == "expunged"
    assert exp_res["expunged"] is True
    assert any(cmd == "expunge" for cmd, _ in fake_imap.uid_calls)

    # 2. Server WITHOUT MOVE and WITHOUT UIDPLUS -> falls back to COPY + STORE \Deleted + EXPUNGE
    legacy_imap = FakeWriteImapClient(capabilities=("IMAP4REV1",))
    legacy_provider = ImapProvider(acc, store, imap_factory=lambda *_: legacy_imap)
    fb_res = legacy_provider.move_messages(["INBOX:101"], "Archive")
    assert fb_res["operations"][0]["method"] == "copy_delete_expunge"
    assert any(cmd == "copy" for cmd, _ in legacy_imap.uid_calls)
    assert legacy_imap.expunge_called == 1


def test_cli_write_guardrails_dry_run_and_yes_for_all_commands(tmp_path: Path, capsys) -> None:
    cfg = tmp_path / "cfg"
    store = ConfigStore(config_dir=cfg)
    acc = AccountConfig(
        name="buaa",
        provider="imap",
        email="alice@example.com",
        preset="buaa",
        imap_host="mail.buaa.edu.cn",
        imap_port=993,
        imap_send_id=True,
    )
    store.add_account(acc)
    store.save_credentials("buaa", {"username": "alice@example.com", "password": "placeholder-code"})

    attach = tmp_path / "note.txt"
    attach.write_text("attachment-body", encoding="utf-8")

    fake_imap = FakeWriteImapClient()
    smtp_conns: list[FakeSmtpConnection] = []

    def provider_factory(account: AccountConfig, st: ConfigStore) -> ImapProvider:
        return ImapProvider(
            account,
            st,
            imap_factory=lambda *_: fake_imap,
            smtp_factory=lambda h, p, s, _t: (smtp_conns.append(c := FakeSmtpConnection(h, p, s)) or c),
        )

    write_cases: list[tuple[str, list[str]]] = [
        ("send", ["send", "--to", "bob@example.com", "--subject", "测试", "--body", "你好", "--attach", str(attach)]),
        ("reply", ["reply", "INBOX:101", "--body", "收到", "--reply-all"]),
        ("forward", ["forward", "INBOX:101", "--to", "dave@example.com", "--body", "转发给你"]),
        ("draft save", ["draft", "save", "--to", "bob@example.com", "--subject", "草稿", "--body", "待发"]),
        ("mark", ["mark", "INBOX:101", "--read", "--star"]),
        ("move", ["move", "INBOX:101", "--to", "Archive"]),
        ("archive", ["archive", "INBOX:101"]),
        ("delete", ["delete", "INBOX:101"]),
        ("delete --expunge", ["delete", "INBOX:101", "--expunge"]),
    ]

    # Step 1: Without --dry-run and without --yes -> MUST fail with CONFIRMATION_REQUIRED and perform ZERO writes
    for label, cmd in write_cases:
        rc = main(["--config-dir", str(cfg), *cmd, "--json"], provider_factory=provider_factory)
        assert rc == 1, f"{label} should refuse without --yes"
        err = json.loads(capsys.readouterr().err)
        assert err["error"]["code"] == "CONFIRMATION_REQUIRED", label
        assert "preview" in err["error"], label

    assert len(smtp_conns) == 0
    assert len(fake_imap.appended) == 0
    assert not any(c in {"store", "move", "copy", "expunge"} for c, _ in fake_imap.uid_calls)

    # Step 2: With --dry-run -> MUST succeed (exit 0), return dry_run=true, executed=false, and perform ZERO writes
    for label, cmd in write_cases:
        rc = main(["--config-dir", str(cfg), *cmd, "--dry-run", "--json"], provider_factory=provider_factory)
        assert rc == 0, f"{label} --dry-run should succeed"
        out = json.loads(capsys.readouterr().out)
        assert out["dry_run"] is True
        assert out["executed"] is False
        assert out["preview"]
        if label == "send":
            assert out["preview"]["smtp"] == {"host": "mail.buaa.edu.cn", "port": 465, "security": "ssl"}
            assert out["preview"]["attachments"][0]["filename"] == "note.txt"
        if label == "reply":
            assert out["preview"]["to"] == ["teacher@example.edu"]
            # --reply-all includes bob & carol, excludes self (alice@example.com)
            assert "bob@example.com" in out["preview"]["cc"]
            assert "carol@example.com" in out["preview"]["cc"]
            assert "alice@example.com" not in out["preview"]["cc"]
            assert out["preview"]["in_reply_to"] == "<orig-001@example.edu>"
        if label == "forward":
            assert out["preview"]["subject"] == "Fwd: 实验周报通知"
            assert out["preview"]["attachments"][0]["filename"] == "模板.txt"

    assert len(smtp_conns) == 0
    assert len(fake_imap.appended) == 0
    assert not any(c in {"store", "move", "copy", "expunge"} for c, _ in fake_imap.uid_calls)

    # Step 3: With --yes -> MUST execute cleanly and emit valid JSON
    for label, cmd in write_cases:
        rc = main(["--config-dir", str(cfg), *cmd, "--yes", "--json"], provider_factory=provider_factory)
        assert rc == 0, f"{label} --yes should succeed"
        out = json.loads(capsys.readouterr().out)
        assert out["status"] in {"sent", "draft_saved", "marked", "moved", "archived", "moved_to_trash", "expunged"}

    # Verify 3 SMTP sends happened (send + reply + forward) and 1 draft APPEND happened
    assert len(smtp_conns) == 3
    assert len(fake_imap.appended) == 1
    # Verify forwarded email actually carried the original attachment bytes
    fwd_mime = smtp_conns[2].sent[0][2]
    fwd_atts = list(fwd_mime.iter_attachments())
    assert len(fwd_atts) == 1
    assert fwd_atts[0].get_filename() == "模板.txt"
    assert fwd_atts[0].get_content().strip() == "template-content-utf8"


def test_mark_conflicting_flags_rejected(tmp_path: Path, capsys) -> None:
    cfg = tmp_path / "cfg"
    store = ConfigStore(config_dir=cfg)
    store.add_account(AccountConfig(name="buaa", provider="imap", email="a@example.com", preset="buaa", imap_host="mail.buaa.edu.cn"))

    rc = main(["--config-dir", str(cfg), "mark", "INBOX:1", "--read", "--unread", "--dry-run", "--json"])
    assert rc == 1
    err = json.loads(capsys.readouterr().err)
    assert err["error"]["code"] == "CONFIG_ERROR"
