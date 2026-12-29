"""Dual-mode authentication for BUAA CAS SSO + Wengine WebVPN.

Mode 1 (default recommended):
    Zero-password Chromium DevTools (CDP) popup login using pure Python stdlib
    (RFC 6455 WebSocket + `Storage.getCookies` to capture HttpOnly `CASTGC` and
    `wengine_vpn_ticketd_buaa_edu_cn`).

Mode 2 (headless personal automation):
    Direct CAS SSO username/password login (`--username` + `--password-stdin`),
    parsing `execution` hidden form field, detecting captcha challenges, and
    optionally saving credentials to macOS Keychain or 0600 local store for
    automatic silent ticket renewal when `CASTGC` expires.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from buaa_cli.config import (
    DIR_MODE,
    ConfigStore,
    CookieRecord,
    DualSlotSession,
    SavedCredentials,
    default_config_dir,
)
from buaa_cli.errors import (
    AuthExpiredError,
    BrowserLoginError,
    BrowserNotFoundError,
    LoginTimeoutError,
    RiskControlError,
)
from buaa_cli.transport import (
    SSO_LOGIN_URL,
    WEBVPN_LOGIN_URL,
    BuaaTransport,
    build_ssl_context,
)

ENV_BROWSER = "BUAA_CLI_BROWSER"
LOOPBACK_HOST = "127.0.0.1"
PROFILE_DIRNAME = "browser-profile"

DEFAULT_TIMEOUT = 180.0
POLL_INTERVAL = 1.5
HTTP_TIMEOUT = 3.0
SOCKET_TIMEOUT = 10.0
SHUTDOWN_TIMEOUT = 5.0

CASTGC_COOKIE = "CASTGC"
WEBVPN_TICKET_COOKIE = "wengine_vpn_ticketd_buaa_edu_cn"
WEBVPN_TICKET_PREFIX = "wengine_vpn_ticket"
ALLOWED_COOKIE_SUFFIX = ".buaa.edu.cn"
EXCLUDED_COOKIE_HOSTS = frozenset({"iclass.buaa.edu.cn"})

# Open CAS SSO directly with WebVPN as the service target so the browser first
# sets HttpOnly CASTGC on sso.buaa.edu.cn and then redirects back to
# d.buaa.edu.cn/login?cas_login=true&ticket=... to activate WebVPN in one flow.
SSO_WEBVPN_LOGIN_URL = (
    f"{SSO_LOGIN_URL}?service={urllib.parse.quote(WEBVPN_LOGIN_URL, safe='')}"
)
WEBVPN_GRACE_SECONDS = 8.0
PROGRESS_HEARTBEAT_SECONDS = 10.0


class CDPError(BrowserLoginError):
    """A DevTools method returned a protocol-level error payload."""


class WebSocketClosedError(BrowserLoginError):
    """The underlying loopback WebSocket disconnected or hit a socket error."""

MAC_BROWSER_PATHS = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)
LINUX_BROWSER_COMMANDS = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "microsoft-edge",
    "brave-browser",
)

WINDOWS_BROWSER_RELPATHS = (
    ("Google", "Chrome", "Application", "chrome.exe"),
    ("Microsoft", "Edge", "Application", "msedge.exe"),
    ("BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
    ("Chromium", "Application", "chrome.exe"),
)

WINDOWS_BROWSER_COMMANDS = (
    "chrome",
    "msedge",
    "brave",
)

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OPCODE_CONTINUATION = 0x0
OPCODE_TEXT = 0x1
OPCODE_CLOSE = 0x8
OPCODE_PING = 0x9
OPCODE_PONG = 0xA
MAX_CONTROL_PAYLOAD = 125

_EXECUTION_RE = re.compile(r'name=["\']execution["\'][^>]*value=["\']([^"\']+)["\']', re.I)
_EXECUTION_ALT_RE = re.compile(r'value=["\']([^"\']+)["\'][^>]*name=["\']execution["\']', re.I)
_ERROR_MSG_RE = re.compile(
    r'id=["\'](?:errorDiv|msg|showErrorTip)["\'][^>]*>(.*?)</',
    re.I | re.S,
)
_CAPTCHA_VISIBLE_RE = re.compile(
    r'(?:id=["\']captchaDiv["\'](?![^>]*display\s*:\s*none)|name=["\']captcha["\']|getCaptcha)',
    re.I,
)


# ---------------------------------------------------------------------------
# CAS HTML form parsing (headless SSO login)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class CasFormInfo:
    execution: str
    needs_captcha: bool = False
    error_message: str | None = None


def parse_cas_login_page(html: str) -> CasFormInfo:
    """Extract CAS `execution` token and detect visible captcha/error banners."""
    match = _EXECUTION_RE.search(html) or _EXECUTION_ALT_RE.search(html)
    execution = match.group(1).strip() if match else ""

    # Detect whether captcha is actively required on this login page.
    captcha_div_hidden = bool(
        re.search(r'id=["\']captchaDiv["\'][^>]*display\s*:\s*none', html, re.I)
    )
    has_captcha_input = bool(re.search(r'name=["\']captcha["\']', html, re.I))
    needs_captcha = False
    if has_captcha_input and not captcha_div_hidden:
        needs_captcha = True
    elif re.search(r"needCaptcha\s*=\s*true", html, re.I):
        needs_captcha = True

    err_msg: str | None = None
    err_m = _ERROR_MSG_RE.search(html)
    if err_m:
        cleaned = re.sub(r"<[^>]+>", " ", err_m.group(1))
        cleaned = " ".join(cleaned.split()).strip()
        if cleaned:
            err_msg = cleaned

    return CasFormInfo(execution=execution, needs_captcha=needs_captcha, error_message=err_msg)


def headless_sso_login(
    *,
    store: ConfigStore,
    username: str,
    password: str,
    activate_webvpn: bool = True,
    save_credentials: bool = False,
    credential_backend: str = "auto",
    timeout: float = 20.0,
    transport: BuaaTransport | None = None,
) -> dict[str, Any]:
    """Authenticate directly via CAS SSO form POST and persist DualSlotSession."""
    user = username.strip()
    if not user or not password:
        raise AuthExpiredError("学号/统一认证账号与密码均不能为空。")

    existing_session = store.load_session()
    tr = transport or BuaaTransport(store=store, session=existing_session, route="direct", timeout=timeout)

    # 1. Fetch CAS login page
    page = tr.request("GET", SSO_LOGIN_URL, route="direct", follow_redirects=True)
    form = parse_cas_login_page(page.text)
    if form.needs_captcha:
        raise RiskControlError(
            "北航统一身份认证要求图形验证码，无头账密登录已暂停。",
            hint="请改用 `buaa-cli auth login` 弹出浏览器窗口亲自完成验证码或扫码登录。",
        )
    if not form.execution:
        # Maybe already logged in?
        if not tr.session.has_castgc():
            raise AuthExpiredError(
                "未能在 SSO 登录页找到 execution 隐藏字段，可能页面结构已变更或被风控拦截。",
                hint="请尝试使用 `buaa-cli auth login` 浏览器弹窗登录。",
            )
    else:
        payload = {
            "username": user,
            "password": password,
            "submit": "登录",
            "type": "username_password",
            "execution": form.execution,
            "_eventId": "submit",
        }
        resp = tr.request(
            "POST",
            page.url or SSO_LOGIN_URL,
            route="direct",
            form=payload,
            headers={"Referer": SSO_LOGIN_URL},
            follow_redirects=True,
        )
        if not tr.session.has_castgc():
            after_form = parse_cas_login_page(resp.text)
            if after_form.needs_captcha:
                raise RiskControlError(
                    "提交登录时触发北航 SSO 图形验证码。",
                    hint="请运行 `buaa-cli auth login` 在浏览器窗口中完成登录。",
                )
            msg = after_form.error_message or f"SSO 账密登录失败（HTTP {resp.status}），请检查账号密码。"
            raise AuthExpiredError(msg, hint="请核对统一认证账号密码，或改用 `buaa-cli auth login`。")

    # 2. Optionally activate WebVPN slot with the fresh CASTGC
    webvpn_activated = False
    if activate_webvpn:
        try:
            # Copy CASTGC into webvpn slot for CAS ticket exchange on d.buaa.edu.cn
            for rec in tr.session.direct:
                if rec.name == CASTGC_COOKIE and rec.domain.endswith("buaa.edu.cn"):
                    tr.session.upsert("webvpn", CookieRecord(
                        name=rec.name,
                        value=rec.value,
                        domain=rec.domain,
                        path=rec.path,
                        secure=rec.secure,
                        http_only=rec.http_only,
                        expires=rec.expires,
                    ))
            tr.request("GET", WEBVPN_LOGIN_URL, route="webvpn", follow_redirects=True)
            webvpn_activated = tr.session.has_webvpn_ticket()
        except Exception:
            webvpn_activated = False

    tr.session.username = user
    tr.session.auth_mode = "sso_password"
    tr.session.updated_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    session_file = store.save_session(tr.session)

    saved_backend: str | None = None
    if save_credentials:
        saved_backend = store.save_credentials(
            SavedCredentials(username=user, password=password),
            backend=credential_backend,
        )

    return {
        "authenticated": True,
        "auth_mode": "sso_password",
        "username_masked": _mask_username(user),
        "session_file": str(session_file),
        "has_castgc": tr.session.has_castgc(),
        "webvpn_activated": webvpn_activated,
        "credentials_saved": save_credentials,
        "credential_backend": saved_backend,
        "session": tr.session.masked(),
    }


def make_auto_reauth_callback(store: ConfigStore) -> Callable[[BuaaTransport], bool]:
    """Return a callback that silently refreshes CASTGC using saved credentials."""

    def _reauth(tr: BuaaTransport) -> bool:
        creds = store.load_credentials()
        if creds is None:
            return False
        try:
            headless_sso_login(
                store=store,
                username=creds.username,
                password=creds.password,
                activate_webvpn=True,
                save_credentials=False,
                transport=tr,
            )
            return tr.session.has_castgc()
        except Exception:
            return False

    return _reauth


def _mask_username(username: str) -> str:
    u = username.strip()
    if len(u) <= 4:
        return "***"
    return f"{u[:2]}***{u[-3:]}"


# ---------------------------------------------------------------------------
# Pure-stdlib Chromium DevTools Protocol (CDP) popup login
# ---------------------------------------------------------------------------


def apply_ws_mask(payload: bytes, mask: bytes) -> bytes:
    if len(mask) != 4:
        raise ValueError("WebSocket 掩码必须是 4 字节。")
    return bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))


def encode_ws_frame(
    payload: bytes,
    *,
    opcode: int = OPCODE_TEXT,
    mask: bytes | None = None,
) -> bytes:
    if opcode >= 0x8 and len(payload) > MAX_CONTROL_PAYLOAD:
        raise ValueError("控制帧负载不能超过 125 字节。")
    header = bytearray([0x80 | opcode])
    length = len(payload)
    mask_bit = 0x80 if mask is not None else 0x00
    if length < 126:
        header.append(mask_bit | length)
    elif length < (1 << 16):
        header.append(mask_bit | 126)
        header += struct.pack("!H", length)
    else:
        header.append(mask_bit | 127)
        header += struct.pack("!Q", length)
    if mask is None:
        return bytes(header) + payload
    header += mask
    return bytes(header) + apply_ws_mask(payload, mask)


@dataclass(slots=True)
class WSFrame:
    fin: bool
    opcode: int
    payload: bytes


class WSFrameReader:
    def __init__(self, sock: Any) -> None:
        self._sock = sock
        self._buf = bytearray()

    def _fill(self) -> None:
        try:
            chunk = self._sock.recv(65536)
        except OSError as exc:
            raise WebSocketClosedError(f"本机调试连接读取失败：{exc}") from exc
        if not chunk:
            raise WebSocketClosedError("本机调试连接被对端关闭。")
        self._buf += chunk

    def read_exact(self, size: int) -> bytes:
        while len(self._buf) < size:
            self._fill()
        data = bytes(self._buf[:size])
        del self._buf[:size]
        return data

    def read_until(self, marker: bytes) -> bytes:
        while True:
            idx = self._buf.find(marker)
            if idx != -1:
                end = idx + len(marker)
                data = bytes(self._buf[:end])
                del self._buf[:end]
                return data
            self._fill()

    def read_frame(self) -> WSFrame:
        first, second = self.read_exact(2)
        fin = bool(first & 0x80)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        if length == 126:
            (length,) = struct.unpack("!H", self.read_exact(2))
        elif length == 127:
            (length,) = struct.unpack("!Q", self.read_exact(8))
        mask = self.read_exact(4) if masked else b""
        payload = self.read_exact(length) if length else b""
        if masked:
            payload = apply_ws_mask(payload, mask)
        return WSFrame(fin=fin, opcode=opcode, payload=payload)


class LoopbackWebSocket:
    """Minimal RFC 6455 client restricted strictly to ws://127.0.0.1."""

    def __init__(self, url: str, *, timeout: float = SOCKET_TIMEOUT) -> None:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "ws" or (parsed.hostname or "").lower() != LOOPBACK_HOST:
            raise BrowserLoginError(f"只允许连接本机 127.0.0.1 的 ws:// 调试端口：{url}")
        self._port = parsed.port or 80
        path = parsed.path or "/"
        self._path = f"{path}?{parsed.query}" if parsed.query else path
        self._timeout = timeout
        self._sock: Any = None
        self._reader: WSFrameReader | None = None

    def connect(self) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        try:
            sock = socket.create_connection((LOOPBACK_HOST, self._port), timeout=self._timeout)
        except OSError as exc:
            raise BrowserLoginError(f"无法连接本机调试端口 {self._port}：{exc}") from exc
        sock.settimeout(self._timeout)
        self._sock = sock
        reader = WSFrameReader(sock)
        self._reader = reader

        req = (
            f"GET {self._path} HTTP/1.1\r\n"
            f"Host: {LOOPBACK_HOST}:{self._port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        try:
            sock.sendall(req.encode("ascii"))
            head = reader.read_until(b"\r\n\r\n").decode("latin-1")
        except OSError as exc:
            self.close()
            raise BrowserLoginError(f"WebSocket 握手失败：{exc}") from exc

        lines = head.split("\r\n")
        status = lines[0].split(" ", 2)
        if len(status) < 2 or status[1] != "101":
            self.close()
            raise BrowserLoginError(f"调试端口拒绝 WebSocket 握手：{lines[0]}")

        headers: dict[str, str] = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            if name:
                headers[name.strip().lower()] = value.strip()
        expected = base64.b64encode(
            hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        if headers.get("sec-websocket-accept") != expected:
            self.close()
            raise BrowserLoginError("Sec-WebSocket-Accept 校验失败。")

    def send_text(self, text: str) -> None:
        if self._sock is None:
            raise WebSocketClosedError("WebSocket 尚未连接。")
        try:
            self._sock.sendall(encode_ws_frame(text.encode("utf-8"), mask=os.urandom(4)))
        except OSError as exc:
            self.close()
            raise WebSocketClosedError(f"本机调试连接已断开（发送失败）：{exc}") from exc

    def recv_text(self) -> str:
        if self._reader is None or self._sock is None:
            raise WebSocketClosedError("WebSocket 尚未连接。")
        chunks: list[bytes] = []
        while True:
            frame = self._reader.read_frame()
            if frame.opcode == OPCODE_CLOSE:
                self.close()
                raise WebSocketClosedError("调试连接已关闭。")
            if frame.opcode == OPCODE_PING:
                try:
                    self._sock.sendall(encode_ws_frame(frame.payload, opcode=OPCODE_PONG, mask=os.urandom(4)))
                except OSError as exc:
                    self.close()
                    raise WebSocketClosedError(f"本机调试连接响应心跳失败：{exc}") from exc
                continue
            if frame.opcode == OPCODE_PONG:
                continue
            chunks.append(frame.payload)
            if frame.fin:
                return b"".join(chunks).decode("utf-8", errors="replace")

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._reader = None


class CDPSession:
    """Thin request/response wrapper on top of LoopbackWebSocket."""

    def __init__(self, ws: LoopbackWebSocket) -> None:
        self._ws = ws
        self._next_id = 0

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._next_id += 1
        req_id = self._next_id
        self._ws.send_text(json.dumps({"id": req_id, "method": method, "params": params or {}}))
        while True:
            raw = self._ws.recv_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise BrowserLoginError(f"调试端口返回了非 JSON 消息：{exc}") from exc
            if not isinstance(msg, dict) or msg.get("id") != req_id:
                continue
            if "error" in msg:
                raise CDPError(f"CDP {method} 失败：{msg['error']}")
            result = msg.get("result")
            return result if isinstance(result, dict) else {}


def detect_browser(explicit: str | None = None) -> str:
    """Locate an installed Chromium-family browser executable."""
    target = (explicit or os.environ.get(ENV_BROWSER, "")).strip()
    if target:
        expanded = Path(target).expanduser()
        if expanded.is_file() and os.access(expanded, os.X_OK):
            return str(expanded)
        resolved = shutil.which(target)
        if resolved:
            return resolved
        raise BrowserNotFoundError(
            f"指定的浏览器不可用：{target}",
            hint=f"请确认路径存在且可执行，或去掉 --browser / {ENV_BROWSER} 让 buaa-cli 自动检测。",
        )

    if sys.platform == "darwin":
        for path in MAC_BROWSER_PATHS:
            if os.path.isfile(path) and os.access(path, os.X_OK):
                return path
    elif sys.platform == "win32":
        roots = [
            os.environ.get("PROGRAMFILES", ""),
            os.environ.get("PROGRAMFILES(X86)", ""),
            os.environ.get("LOCALAPPDATA", ""),
        ]
        for root in roots:
            if not root:
                continue
            for parts in WINDOWS_BROWSER_RELPATHS:
                candidate = Path(root).joinpath(*parts)
                if candidate.is_file():
                    return str(candidate)
        for cmd in WINDOWS_BROWSER_COMMANDS:
            resolved = shutil.which(cmd)
            if resolved:
                return resolved
    for cmd in LINUX_BROWSER_COMMANDS:
        resolved = shutil.which(cmd)
        if resolved:
            return resolved
    raise BrowserNotFoundError(
        "未找到 Chrome / Edge / Brave / Chromium 浏览器。",
        hint="请安装 Chrome/Edge，或通过 --browser 指定浏览器路径，或使用 --username/--password-stdin 无头登录。",
    )


def _is_webvpn_ticket_name(name: str) -> bool:
    return name == WEBVPN_TICKET_COOKIE or name.startswith(WEBVPN_TICKET_PREFIX)


def extract_buaa_cookies(
    raw_cookies: list[dict[str, Any]],
    *,
    require_webvpn: bool = True,
) -> DualSlotSession | None:
    """Filter CDP cookies into an isolated DualSlotSession once CASTGC appears.

    Only cookies under *.buaa.edu.cn (excluding iclass.buaa.edu.cn) are kept.
    """
    direct_recs: list[CookieRecord] = []
    webvpn_recs: list[CookieRecord] = []
    has_castgc = False
    has_vpn = False

    for item in raw_cookies:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        value = str(item.get("value") or "")
        domain = str(item.get("domain") or "").strip().lower()
        host = domain.lstrip(".")
        if not name or not host:
            continue
        if not (host == "buaa.edu.cn" or host.endswith(ALLOWED_COOKIE_SUFFIX)):
            continue
        if host in EXCLUDED_COOKIE_HOSTS:
            continue

        rec = CookieRecord(
            name=name,
            value=value,
            domain=domain,
            path=str(item.get("path") or "/"),
            secure=bool(item.get("secure", True)),
            http_only=bool(item.get("httpOnly", False)),
            expires=float(item["expires"]) if isinstance(item.get("expires"), int | float) and float(item["expires"]) > 0 else None,
        )
        if name == CASTGC_COOKIE and value:
            has_castgc = True
            direct_recs.append(rec)
            webvpn_recs.append(CookieRecord(**rec.to_dict()))
        elif host == "d.buaa.edu.cn":
            if _is_webvpn_ticket_name(name) and value:
                has_vpn = True
            webvpn_recs.append(rec)
        else:
            direct_recs.append(rec)

    if not has_castgc:
        return None
    if require_webvpn and not has_vpn:
        return None

    return DualSlotSession(
        direct=direct_recs,
        webvpn=webvpn_recs,
        auth_mode="browser_cdp",
        updated_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    )


def _allocate_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((LOOPBACK_HOST, 0))
        return int(sock.getsockname()[1])


def _http_get_json(url: str) -> Any:
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _get_browser_ws_url(port: int) -> str | None:
    """Fetch the browser-level WebSocket debugger URL from /json/version."""
    try:
        data = _http_get_json(f"http://{LOOPBACK_HOST}:{port}/json/version")
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        return None
    if isinstance(data, dict) and data.get("webSocketDebuggerUrl"):
        return str(data["webSocketDebuggerUrl"])
    return None


def _list_cdp_targets(port: int) -> list[dict[str, Any]]:
    try:
        data = _http_get_json(f"http://{LOOPBACK_HOST}:{port}/json/list")
        return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        return []


def _list_page_targets(port: int) -> list[dict[str, Any]]:
    return [t for t in _list_cdp_targets(port) if t.get("type") == "page"]


def _resolve_cdp_ws_url(port: int) -> tuple[str | None, bool]:
    """Return (ws_url, is_browser_level). Prefer browser-level WS to survive cross-site navigation."""
    browser_ws = _get_browser_ws_url(port)
    if browser_ws:
        return browser_ws, True
    for t in _list_page_targets(port):
        if t.get("webSocketDebuggerUrl"):
            return str(t["webSocketDebuggerUrl"]), False
    return None, False


def _fetch_cdp_cookies(cdp: CDPSession) -> list[dict[str, Any]]:
    """Fetch all cookies from CDP; only fall back on protocol-level CDPError."""
    methods = ("Storage.getCookies", "Network.getAllCookies", "Network.getCookies")
    last_err: CDPError | None = None
    for method in methods:
        try:
            res = cdp.call(method)
        except CDPError as exc:
            last_err = exc
            continue
        cookies = res.get("cookies", [])
        return [c for c in cookies if isinstance(c, dict)] if isinstance(cookies, list) else []
    if last_err is not None:
        raise last_err
    return []


def _extract_vpn_ticket_value(raw_cookies: list[dict[str, Any]]) -> str | None:
    for item in raw_cookies:
        if not isinstance(item, dict):
            continue
        host = str(item.get("domain") or "").strip().lower().lstrip(".")
        name = str(item.get("name") or "").strip()
        value = str(item.get("value") or "")
        if host == "d.buaa.edu.cn" and _is_webvpn_ticket_name(name) and value:
            return value
    return None


def _is_webvpn_portal_page(page_targets: list[dict[str, Any]]) -> bool:
    """Return True if any open page has landed on d.buaa.edu.cn outside /login."""
    for target in page_targets:
        raw_url = str(target.get("url") or "")
        if not raw_url:
            continue
        parsed = urllib.parse.urlsplit(raw_url)
        host = (parsed.hostname or "").lower()
        path = parsed.path or "/"
        if host == "d.buaa.edu.cn" and not path.startswith("/login") and "/login" not in path:
            return True
    return False


def _summarize_poll_state(
    raw_cookies: list[dict[str, Any]],
    page_targets: list[dict[str, Any]],
) -> str:
    """Build a secret-free status summary for terminal progress updates."""
    hosts: list[str] = []
    for t in page_targets:
        raw_url = str(t.get("url") or "")
        if raw_url.startswith(("http://", "https://")):
            h = (urllib.parse.urlsplit(raw_url).hostname or "").lower()
            if h and h not in hosts:
                hosts.append(h)
    has_castgc = any(
        isinstance(c, dict)
        and str(c.get("name") or "").strip() == CASTGC_COOKIE
        and bool(c.get("value"))
        and (
            str(c.get("domain") or "").strip().lower().lstrip(".") == "buaa.edu.cn"
            or str(c.get("domain") or "").strip().lower().lstrip(".").endswith(ALLOWED_COOKIE_SUFFIX)
        )
        for c in raw_cookies
    )
    has_vpn = _extract_vpn_ticket_value(raw_cookies) is not None
    tickets: list[str] = []
    if has_castgc:
        tickets.append("CASTGC")
    if has_vpn:
        tickets.append("WebVPN")
    host_text = ", ".join(hosts[:2]) if hosts else "加载中"
    ticket_text = "+".join(tickets) if tickets else "无"
    return f"页面：{host_text} | 已捕获票据：{ticket_text}"


def _activate_webvpn_with_castgc(store: ConfigStore, session: DualSlotSession) -> bool:
    """Exchange an already-captured CASTGC for a WebVPN ticket via BuaaTransport."""
    if not session.has_castgc():
        return False
    try:
        tr = BuaaTransport(store=store, session=session, route="webvpn", timeout=15.0)
        tr.request("GET", WEBVPN_LOGIN_URL, route="webvpn", follow_redirects=True)
        return tr.session.has_webvpn_ticket()
    except Exception:
        return False


def _close_process(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=SHUTDOWN_TIMEOUT)
        return
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        proc.kill()
        proc.wait(timeout=SHUTDOWN_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        pass


def browser_cdp_login(
    *,
    store: ConfigStore,
    browser: str | None = None,
    profile_dir: Path | str | None = None,
    direct_only: bool = False,
    timeout: float = DEFAULT_TIMEOUT,
    poll_interval: float = POLL_INTERVAL,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Launch isolated browser window to BUAA SSO/WebVPN and harvest HttpOnly cookies."""
    say = progress or (lambda _msg: None)
    started = time.monotonic()
    deadline = started + max(timeout, 1.0)

    browser_path = detect_browser(browser)
    profile = Path(profile_dir).expanduser() if profile_dir else (default_config_dir() / PROFILE_DIRNAME)
    profile.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(profile, DIR_MODE)

    port = _allocate_port()
    start_url = SSO_LOGIN_URL if direct_only else SSO_WEBVPN_LOGIN_URL

    say(f"正在启动浏览器：{browser_path}")
    args = [
        browser_path,
        f"--remote-debugging-port={port}",
        f"--remote-debugging-address={LOOPBACK_HOST}",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--new-window",
        start_url,
    ]
    try:
        proc = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        raise BrowserLoginError(f"无法启动浏览器 {browser_path}：{exc}") from exc

    say(f"请在弹出的北航官方页面完成登录（扫码或账密）：{start_url}")

    ws: LoopbackWebSocket | None = None
    cdp: CDPSession | None = None
    captured: DualSlotSession | None = None
    best_castgc_session: DualSlotSession | None = None
    castgc_seen_at: float | None = None
    initial_vpn_ticket: str | None = None
    initial_cookie_sampled = False
    saw_page_target = False
    empty_page_polls = 0
    last_status_summary = ""
    last_status_at = started

    def _connect_cdp() -> tuple[LoopbackWebSocket, CDPSession, bool]:
        ws_url, is_browser = _resolve_cdp_ws_url(port)
        if not ws_url:
            raise WebSocketClosedError(f"调试端口 {port} 当前不可达。")
        sock_ws = LoopbackWebSocket(ws_url)
        sock_ws.connect()
        return sock_ws, CDPSession(sock_ws), is_browser

    def _try_final_harvest() -> DualSlotSession | None:
        nonlocal captured
        if captured is not None:
            return captured
        if best_castgc_session is not None:
            if not direct_only and not best_castgc_session.has_webvpn_ticket():
                _activate_webvpn_with_castgc(store, best_castgc_session)
            return best_castgc_session
        # Last-chance browser-level cookie pull (e.g. user closed tab right after login on macOS)
        browser_ws = _get_browser_ws_url(port)
        if not browser_ws:
            return None
        tmp_ws: LoopbackWebSocket | None = None
        try:
            tmp_ws = LoopbackWebSocket(browser_ws, timeout=3.0)
            tmp_ws.connect()
            final_cookies = _fetch_cdp_cookies(CDPSession(tmp_ws))
            sess = extract_buaa_cookies(final_cookies, require_webvpn=not direct_only)
            if sess is not None:
                return sess
            castgc_only = extract_buaa_cookies(final_cookies, require_webvpn=False)
            if castgc_only is not None:
                if not direct_only:
                    _activate_webvpn_with_castgc(store, castgc_only)
                return castgc_only
        except (BrowserLoginError, OSError):
            return None
        finally:
            if tmp_ws is not None:
                tmp_ws.close()
        return None

    try:
        # Wait for DevTools endpoint (prefer browser-level WS)
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise BrowserLoginError(
                    "浏览器在完成登录前已关闭。",
                    hint="请重新执行 `buaa-cli auth login`，在终端提示保存成功前不要关闭窗口。",
                )
            pages = _list_page_targets(port)
            if pages:
                saw_page_target = True
            ws_url, _is_browser = _resolve_cdp_ws_url(port)
            if ws_url:
                try:
                    ws = LoopbackWebSocket(ws_url)
                    ws.connect()
                    cdp = CDPSession(ws)
                    break
                except BrowserLoginError:
                    if ws is not None:
                        ws.close()
                        ws = None
            time.sleep(poll_interval)

        if cdp is None:
            raise BrowserLoginError(
                f"浏览器未在端口 {port} 暴露 DevTools 调试接口。",
                hint="请确认没有残留的同名 Chrome 进程占用该配置目录，然后重试 `buaa-cli auth login`。",
            )

        while time.monotonic() < deadline:
            if proc.poll() is not None:
                captured = _try_final_harvest()
                if captured is not None:
                    break
                raise BrowserLoginError(
                    "浏览器登录窗口已关闭，未检测到已完成的北航统一身份认证。",
                    hint="请重新执行 `buaa-cli auth login`，完成登录后等待终端自动关闭浏览器。",
                )

            pages = _list_page_targets(port)
            if pages:
                saw_page_target = True
                empty_page_polls = 0
            elif saw_page_target:
                # On macOS closing the last Chrome window keeps the process alive with 0 page targets.
                empty_page_polls += 1
                if empty_page_polls >= 2:
                    captured = _try_final_harvest()
                    if captured is not None:
                        break
                    raise BrowserLoginError(
                        "浏览器登录窗口已关闭，尚未完成北航统一身份认证。",
                        hint="请重新执行 `buaa-cli auth login`，在终端提示保存成功前不要关闭窗口。",
                    )

            try:
                cookies = _fetch_cdp_cookies(cdp)
            except WebSocketClosedError:
                if ws is not None:
                    ws.close()
                    ws = None
                cdp = None
                if proc.poll() is not None:
                    captured = _try_final_harvest()
                    if captured is not None:
                        break
                    raise BrowserLoginError(
                        "浏览器在登录完成前已关闭。",
                        hint="请重新执行 `buaa-cli auth login`。",
                    ) from None
                # Reconnect once (handles cross-origin renderer swap on page-level fallback)
                try:
                    ws, cdp, _ = _connect_cdp()
                    cookies = _fetch_cdp_cookies(cdp)
                except BrowserLoginError:
                    captured = _try_final_harvest()
                    if captured is not None:
                        break
                    if not _list_page_targets(port):
                        raise BrowserLoginError(
                            "浏览器登录窗口已关闭，未完成北航认证。",
                            hint="请重新执行 `buaa-cli auth login`，完成登录后等待终端自动关闭浏览器。",
                        ) from None
                    time.sleep(poll_interval)
                    continue
            except BrowserLoginError:
                # Non-fatal transient CDP error while page is navigating
                time.sleep(poll_interval)
                continue

            if not initial_cookie_sampled:
                initial_vpn_ticket = _extract_vpn_ticket_value(cookies)
                initial_cookie_sampled = True

            now = time.monotonic()
            summary = _summarize_poll_state(cookies, pages)
            if summary != last_status_summary or (now - last_status_at) >= PROGRESS_HEARTBEAT_SECONDS:
                say(f"等待登录（{summary}）")
                last_status_summary = summary
                last_status_at = now

            castgc_session = extract_buaa_cookies(cookies, require_webvpn=False)
            if castgc_session is not None:
                best_castgc_session = castgc_session
                if direct_only:
                    captured = castgc_session
                    break

                full_session = extract_buaa_cookies(cookies, require_webvpn=True)
                cur_vpn_ticket = _extract_vpn_ticket_value(cookies)
                vpn_is_fresh = bool(cur_vpn_ticket) and (
                    cur_vpn_ticket != initial_vpn_ticket or _is_webvpn_portal_page(pages)
                )
                if full_session is not None and vpn_is_fresh:
                    captured = full_session
                    break

                if castgc_seen_at is None:
                    castgc_seen_at = now
                    say("已检测到北航统一认证会话（CASTGC），正在等待 WebVPN 票据激活…")
                elif (now - castgc_seen_at) >= WEBVPN_GRACE_SECONDS:
                    say("WebVPN 页面跳转超时，正在使用 CASTGC 后台激活 WebVPN 票据…")
                    _activate_webvpn_with_castgc(store, castgc_session)
                    captured = castgc_session
                    break

            time.sleep(poll_interval)

        if captured is None:
            if best_castgc_session is not None:
                if not direct_only and not best_castgc_session.has_webvpn_ticket():
                    _activate_webvpn_with_castgc(store, best_castgc_session)
                captured = best_castgc_session
            else:
                raise LoginTimeoutError(
                    "等待登录超时：未检测到 CASTGC 会话 Cookie。",
                    hint="请重新运行 `buaa-cli auth login` 并在弹出的统一身份认证页面完成登录。",
                )
    finally:
        if ws is not None:
            ws.close()
        _close_process(proc)

    session_file = store.save_session(captured)
    say(
        f"已安全捕获北航会话 Cookie（0600 原子落盘 | "
        f"CASTGC: {captured.has_castgc()} | WebVPN: {captured.has_webvpn_ticket()}）。"
    )

    return {
        "authenticated": True,
        "auth_mode": "browser_cdp",
        "session_file": str(session_file),
        "browser": browser_path,
        "profile_dir": str(profile),
        "has_castgc": captured.has_castgc(),
        "has_webvpn_ticket": captured.has_webvpn_ticket(),
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "session": captured.masked(),
    }


def probe_sso_endpoint(timeout: float = 8.0) -> dict[str, Any]:
    """Read-only unauthenticated probe against sso.buaa.edu.cn/login."""
    ctx = build_ssl_context()
    req = urllib.request.Request(SSO_LOGIN_URL, headers={"User-Agent": "buaa-cli/0.1"})
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            body = resp.read(65536).decode("utf-8", errors="replace")
            form = parse_cas_login_page(body)
            return {
                "reachable": True,
                "status": resp.status,
                "has_execution_field": bool(form.execution),
                "latency_ms": round((time.monotonic() - started) * 1000, 1),
            }
    except Exception as exc:
        return {
            "reachable": False,
            "error": str(exc),
            "latency_ms": round((time.monotonic() - started) * 1000, 1),
        }
