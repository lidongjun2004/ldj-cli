"""Minimal Chrome DevTools Protocol bridge built on the Python standard library.

Design rules enforced here:

* only loopback endpoints (127.0.0.1 / localhost / ::1) are accepted;
* only the read-only CDP methods in READ_ONLY_METHODS may be sent;
* only https://www.xiaohongshu.com pages may be opened;
* the WebSocket client is a small RFC 6455 implementation (handshake, masking,
  text frames, ping/pong, close, fragmentation, 16/64-bit payload lengths).
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import socket
import struct
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from xhs_cli.config import ENV_BROWSER, LOOPBACK_HOSTS, normalize_cdp_url
from xhs_cli.errors import (
    BlockedDomainError,
    CDPProtocolError,
    CDPUnavailableError,
    InvalidArgumentError,
    NotFoundError,
    ReadOnlyViolationError,
    XhsCliError,
)

XHS_HOST = "www.xiaohongshu.com"
CREATOR_HOST = "creator.xiaohongshu.com"
ALLOWED_HOSTS = frozenset({XHS_HOST})
WRITE_ALLOWED_HOSTS = frozenset({XHS_HOST, CREATOR_HOST})
BASE_URL = f"https://{XHS_HOST}"
CREATOR_BASE_URL = f"https://{CREATOR_HOST}"

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OP_CONTINUATION = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA
MAX_MESSAGE_BYTES = 32 * 1024 * 1024
POLL_INTERVAL = 0.2

READ_ONLY_METHODS = frozenset(
    {
        "Page.navigate",
        "Page.enable",
        "Page.disable",
        "Page.getFrameTree",
        "Runtime.evaluate",
        "Runtime.callFunctionOn",
        "Input.dispatchKeyEvent",
        "Input.dispatchMouseEvent",
        "Target.createTarget",
        "Target.closeTarget",
        "Target.getTargets",
        "Target.attachToTarget",
        "Target.activateTarget",
    }
)

WRITE_EXTRA_METHODS = frozenset(
    {
        "Input.insertText",
        "DOM.enable",
        "DOM.getDocument",
        "DOM.querySelector",
        "DOM.setFileInputFiles",
    }
)

WRITE_METHODS = READ_ONLY_METHODS | WRITE_EXTRA_METHODS

JS_READY_STATE = "/*xhs-cli:ready*/(() => document.readyState)()"

CDP_HINT = (
    "请先启动带调试端口的 Chrome（macOS）：\n"
    '  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" '
    '--remote-debugging-port=9222 --user-data-dir="$HOME/.config/xhs-cli/chrome-profile"\n'
    "也可以直接执行 'xhs-cli auth login'，由 xhs-cli 拉起浏览器并等你扫码登录。\n"
    "端口可用 --cdp-url、环境变量 XHS_CLI_CDP_URL 或 'xhs-cli config set --cdp-url' 修改"
    "（仅限本机 loopback）。\n"
    "在 MCode 内置浏览器中：先在该浏览器登录小红书，再让 xhs-cli 通过 --cdp-url 复用同一实例的调试端口。"
)

MAC_BROWSER_CANDIDATES: tuple[str, ...] = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
)
LINUX_BROWSER_CANDIDATES: tuple[str, ...] = (
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/microsoft-edge",
    "/snap/bin/chromium",
)
BROWSER_CANDIDATES: tuple[str, ...] = MAC_BROWSER_CANDIDATES + LINUX_BROWSER_CANDIDATES


# --------------------------------------------------------------------- helpers


def ensure_allowed_url(url: str, *, allow_creator: bool = False) -> str:
    """Return url when it is an allowed Xiaohongshu HTTPS page, else refuse."""
    raw = (url or "").strip()
    parsed = urllib.parse.urlsplit(raw)
    hosts = WRITE_ALLOWED_HOSTS if allow_creator else ALLOWED_HOSTS
    if parsed.scheme != "https" or (parsed.hostname or "").lower() not in hosts:
        allowed_desc = (
            f"https://{XHS_HOST} / https://{CREATOR_HOST}"
            if allow_creator
            else f"https://{XHS_HOST}"
        )
        raise BlockedDomainError(
            f"仅允许访问 {allowed_desc} 域下页面，已拒绝：{raw!r}",
            hint="xhs-cli 只访问小红书官方网页，拒绝其他域名。",
        )
    if parsed.username or parsed.password:
        raise BlockedDomainError(f"拒绝带凭证的地址：{raw!r}")
    return urllib.parse.urlunsplit(parsed)


def is_allowed_url(url: str, *, allow_creator: bool = False) -> bool:
    """Non-raising variant of ensure_allowed_url."""
    try:
        ensure_allowed_url(url, allow_creator=allow_creator)
    except BlockedDomainError:
        return False
    return True


# ------------------------------------------------------------------- websocket


class WebSocketError(Exception):
    """RFC 6455 framing or handshake failure."""


@dataclass(frozen=True)
class Frame:
    """One decoded WebSocket frame."""

    fin: bool
    opcode: int
    payload: bytes
    masked: bool = False


def encode_frame(
    opcode: int,
    payload: bytes,
    *,
    fin: bool = True,
    mask: bool = True,
    mask_key: bytes | None = None,
) -> bytes:
    """Encode one frame; client-to-server frames must be masked."""
    body = bytes(payload)
    header = bytearray()
    header.append((0x80 if fin else 0x00) | (opcode & 0x0F))
    mask_bit = 0x80 if mask else 0x00
    length = len(body)
    if length < 126:
        header.append(mask_bit | length)
    elif length <= 0xFFFF:
        header.append(mask_bit | 126)
        header += struct.pack("!H", length)
    else:
        header.append(mask_bit | 127)
        header += struct.pack("!Q", length)
    if mask:
        key = mask_key if mask_key is not None else os.urandom(4)
        if len(key) != 4:
            raise ValueError("mask key must be 4 bytes")
        header += key
        body = bytes(byte ^ key[index % 4] for index, byte in enumerate(body))
    return bytes(header) + body


def decode_frame(data: bytes) -> tuple[Frame, int]:
    """Decode the first frame in data; returns (frame, bytes consumed)."""
    if len(data) < 2:
        raise WebSocketError("frame header truncated")
    first, second = data[0], data[1]
    if first & 0x70:
        raise WebSocketError("RSV bits must be 0")
    fin = bool(first & 0x80)
    opcode = first & 0x0F
    masked = bool(second & 0x80)
    length = second & 0x7F
    offset = 2
    if length == 126:
        if len(data) < offset + 2:
            raise WebSocketError("16-bit length truncated")
        (length,) = struct.unpack("!H", data[offset : offset + 2])
        offset += 2
    elif length == 127:
        if len(data) < offset + 8:
            raise WebSocketError("64-bit length truncated")
        (length,) = struct.unpack("!Q", data[offset : offset + 8])
        offset += 8
        if length >> 63:
            raise WebSocketError("invalid 64-bit length")
    key = b""
    if masked:
        if len(data) < offset + 4:
            raise WebSocketError("mask key truncated")
        key = data[offset : offset + 4]
        offset += 4
    end = offset + length
    if len(data) < end:
        raise WebSocketError("payload truncated")
    body = data[offset:end]
    if masked:
        body = bytes(byte ^ key[index % 4] for index, byte in enumerate(body))
    return Frame(fin=fin, opcode=opcode, payload=body, masked=masked), end


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    chunks: list[bytes] = []
    received = 0
    while received < size:
        chunk = sock.recv(size - received)
        if not chunk:
            raise WebSocketError("connection closed while reading a frame")
        chunks.append(chunk)
        received += len(chunk)
    return b"".join(chunks)


def read_frame(sock: socket.socket) -> Frame:
    """Read exactly one frame from a socket."""
    head = _recv_exact(sock, 2)
    second = head[1]
    extra = 0
    if (second & 0x7F) == 126:
        extra += 2
    elif (second & 0x7F) == 127:
        extra += 8
    if second & 0x80:
        extra += 4
    header = head + (_recv_exact(sock, extra) if extra else b"")
    length = second & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", header[2:4])
    elif length == 127:
        (length,) = struct.unpack("!Q", header[2:10])
    frame, consumed = decode_frame(header + _recv_exact(sock, length))
    if consumed != len(header) + length:
        raise WebSocketError("frame length mismatch")
    return frame


class WebSocketClient:
    """Small loopback-only RFC 6455 client (text messages only)."""

    def __init__(self, url: str, *, timeout: float = 30.0) -> None:
        self.url = url
        self.timeout = timeout
        self.sock: socket.socket | None = None
        self.closed = False

    # ------------------------------------------------------------- lifecycle

    def connect(self) -> None:
        parsed = urllib.parse.urlsplit(self.url)
        if parsed.scheme != "ws":
            raise WebSocketError(f"only ws:// endpoints are supported: {self.url!r}")
        host = (parsed.hostname or "").lower()
        if host not in LOOPBACK_HOSTS:
            raise WebSocketError(f"refusing non-loopback WebSocket host: {host!r}")
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        try:
            sock = socket.create_connection((host, port), timeout=self.timeout)
        except OSError as exc:
            raise WebSocketError(f"cannot connect to {host}:{port}: {exc}") from exc
        sock.settimeout(self.timeout)
        try:
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            request = (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                "\r\n"
            )
            sock.sendall(request.encode("ascii"))
            response = self._read_headers(sock)
            status_line = response.split("\r\n", 1)[0]
            if " 101 " not in f"{status_line} ":
                raise WebSocketError(f"handshake rejected: {status_line!r}")
            expected = base64.b64encode(
                hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
            ).decode("ascii")
            accept = ""
            for line in response.split("\r\n")[1:]:
                name, _, value = line.partition(":")
                if name.strip().lower() == "sec-websocket-accept":
                    accept = value.strip()
            if accept != expected:
                raise WebSocketError("Sec-WebSocket-Accept mismatch")
        except Exception:
            sock.close()
            raise
        self.sock = sock

    @staticmethod
    def _read_headers(sock: socket.socket) -> str:
        data = bytearray()
        while not data.endswith(b"\r\n\r\n"):
            chunk = sock.recv(1)
            if not chunk:
                raise WebSocketError("connection closed during handshake")
            data += chunk
            if len(data) > 65536:
                raise WebSocketError("handshake headers too large")
        return data.decode("latin-1")

    def close(self) -> None:
        sock = self.sock
        self.closed = True
        self.sock = None
        if sock is None:
            return
        with contextlib.suppress(OSError, WebSocketError):
            sock.sendall(encode_frame(OP_CLOSE, b"\x03\xe8", mask=True))
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)
        with contextlib.suppress(OSError):
            sock.close()

    # ----------------------------------------------------------------- frames

    def _send(self, opcode: int, payload: bytes) -> None:
        if self.sock is None:
            raise WebSocketError("WebSocket is not connected")
        self.sock.sendall(encode_frame(opcode, payload, mask=True))

    def send_text(self, text: str) -> None:
        self._send(OP_TEXT, text.encode("utf-8"))

    def send_ping(self, payload: bytes = b"") -> None:
        self._send(OP_PING, payload)

    def recv_frame(self) -> Frame:
        if self.sock is None:
            raise WebSocketError("WebSocket is not connected")
        return read_frame(self.sock)

    def recv_text(self) -> str:
        """Next complete text message; control frames are handled transparently."""
        buffer = bytearray()
        message_opcode: int | None = None
        while True:
            frame = self.recv_frame()
            if frame.opcode == OP_PING:
                self._send(OP_PONG, frame.payload)
                continue
            if frame.opcode == OP_PONG:
                continue
            if frame.opcode == OP_CLOSE:
                self.closed = True
                with contextlib.suppress(OSError, WebSocketError):
                    self._send(OP_CLOSE, frame.payload[:2] if frame.payload else b"")
                raise WebSocketError("connection closed by peer")
            if frame.opcode == OP_CONTINUATION:
                if message_opcode is None:
                    raise WebSocketError("continuation frame without a start frame")
            elif frame.opcode in (OP_TEXT, OP_BINARY):
                if message_opcode is not None:
                    raise WebSocketError("new data frame before the message ended")
                message_opcode = frame.opcode
            else:
                raise WebSocketError(f"unsupported opcode {frame.opcode}")
            buffer += frame.payload
            if len(buffer) > MAX_MESSAGE_BYTES:
                raise WebSocketError("message too large")
            if frame.fin:
                if message_opcode != OP_TEXT:
                    raise WebSocketError("binary messages are not supported")
                try:
                    return bytes(buffer).decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise WebSocketError(f"invalid UTF-8 text frame: {exc}") from exc


# ------------------------------------------------------------------ CDP layer


@dataclass
class Target:
    """One browser target (tab) as reported by /json/list."""

    id: str
    type: str
    title: str
    url: str
    ws_url: str

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Target:
        return cls(
            id=str(raw.get("id") or ""),
            type=str(raw.get("type") or ""),
            title=str(raw.get("title") or ""),
            url=str(raw.get("url") or ""),
            ws_url=str(raw.get("webSocketDebuggerUrl") or ""),
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "id": self.id,
            "type": self.type,
            "title": self.title,
            "url": self.url,
            "webSocketDebuggerUrl": self.ws_url,
        }


class CDPSession:
    """One attached page: request/response over a page WebSocket.

    Defaults to READ_ONLY_METHODS; explicit write commands opt into WRITE_METHODS
    (still blocking cookie, network mutation or screenshot commands).
    """

    def __init__(
        self, ws: WebSocketClient, *, timeout: float = 30.0, allow_write: bool = False
    ) -> None:
        self._ws = ws
        self.timeout = timeout
        self.allow_write = allow_write
        self.poll_interval = POLL_INTERVAL
        self.events: list[dict[str, Any]] = []
        self._next_id = 0

    def send(
        self, method: str, params: dict[str, Any] | None = None, *, timeout: float | None = None
    ) -> dict[str, Any]:
        """Send one CDP command and wait for its reply."""
        allowed = WRITE_METHODS if self.allow_write else READ_ONLY_METHODS
        if method not in allowed:
            raise ReadOnlyViolationError(
                f"拒绝执行未授权的 CDP 方法：{method}",
                hint="xhs-cli 默认只读；显式写操作也仅开放最小输入/DOM 白名单方法。",
            )
        self._next_id += 1
        message_id = self._next_id
        payload = {"id": message_id, "method": method, "params": params or {}}
        try:
            self._ws.send_text(json.dumps(payload))
        except (OSError, WebSocketError) as exc:
            raise CDPProtocolError(f"发送 CDP 命令 {method} 失败：{exc}") from exc
        deadline = time.monotonic() + (timeout or self.timeout)
        while True:
            if time.monotonic() > deadline:
                raise CDPProtocolError(f"等待 CDP 响应超时：{method}")
            try:
                raw = self._ws.recv_text()
            except (OSError, WebSocketError) as exc:
                raise CDPProtocolError(f"读取 CDP 响应失败：{exc}") from exc
            try:
                message = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(message, dict):
                continue
            if message.get("id") == message_id:
                if "error" in message:
                    error = message.get("error") or {}
                    raise CDPProtocolError(f"CDP 命令 {method} 出错：{error.get('message', error)}")
                result = message.get("result")
                return result if isinstance(result, dict) else {}
            if "method" in message:
                self.events.append(message)
                if len(self.events) > 200:
                    del self.events[:100]

    # ---------------------------------------------------------- convenience

    def evaluate(self, expression: str, *, await_promise: bool = True) -> Any:
        """Evaluate JavaScript in the page and return the value by value."""
        result = self.send(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": await_promise},
        )
        details = result.get("exceptionDetails")
        if details:
            text = details.get("exception", {}).get("description") or details.get("text") or ""
            raise CDPProtocolError(f"页面脚本执行失败：{text}")
        return (result.get("result") or {}).get("value")

    def evaluate_json(self, expression: str) -> Any:
        """Evaluate a script that returns JSON.stringify(...) and decode it."""
        raw = self.evaluate(expression)
        if raw in (None, ""):
            return None
        if not isinstance(raw, str):
            return raw
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise CDPProtocolError(f"页面脚本返回的不是合法 JSON：{exc}") from exc

    def navigate(self, url: str, *, allow_creator: bool = False) -> None:
        """Navigate to an allowed Xiaohongshu URL and wait until the document is usable."""
        self.send("Page.navigate", {"url": ensure_allowed_url(url, allow_creator=allow_creator)})
        self.wait_ready()

    def wait_ready(self, *, timeout: float | None = None) -> None:
        """Poll document.readyState until the document is interactive or complete."""
        deadline = time.monotonic() + (timeout or self.timeout)
        while True:
            state = self.evaluate(JS_READY_STATE)
            if str(state) in ("complete", "interactive"):
                return
            if time.monotonic() >= deadline:
                return
            time.sleep(self.poll_interval)

    def press_escape(self) -> None:
        """Close overlays (login modal, note layer) without touching page data."""
        for event_type in ("keyDown", "keyUp"):
            self.send(
                "Input.dispatchKeyEvent",
                {
                    "type": event_type,
                    "key": "Escape",
                    "code": "Escape",
                    "windowsVirtualKeyCode": 27,
                    "nativeVirtualKeyCode": 27,
                },
            )

    def wheel(self, x: int, y: int, delta_y: int) -> None:
        """Dispatch one gentle mouse-wheel scroll at viewport coordinates."""
        self.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseWheel", "x": int(x), "y": int(y), "deltaX": 0, "deltaY": int(delta_y)},
        )

    def click(self, x: int, y: int) -> None:
        """Dispatch a human-like left mouse click at viewport coordinates."""
        ix, iy = int(x), int(y)
        self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": ix, "y": iy})
        self.send(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": ix, "y": iy, "button": "left", "clickCount": 1},
        )
        self.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": ix, "y": iy, "button": "left", "clickCount": 1},
        )

    def insert_text(self, text: str) -> None:
        """Insert Unicode text into the currently focused element (write session only)."""
        self.send("Input.insertText", {"text": str(text)})

    def set_file_input_files(self, selector: str, files: list[str]) -> None:
        """Attach local files to a page <input type='file'> (write session only)."""
        self.send("DOM.enable")
        doc = self.send("DOM.getDocument", {"depth": 1})
        root = doc.get("root") or {}
        root_id = int(root.get("nodeId") or 0)
        if not root_id:
            raise CDPProtocolError("未能获取页面 DOM 根节点，无法附加图片文件。")
        found = self.send("DOM.querySelector", {"nodeId": root_id, "selector": selector})
        node_id = int(found.get("nodeId") or 0)
        if not node_id:
            raise NotFoundError(
                f"未找到文件上传控件（{selector}）。",
                hint="请确认创作者中心图文发布页已完整加载。",
            )
        self.send("DOM.setFileInputFiles", {"nodeId": node_id, "files": list(files)})

    def close(self) -> None:
        self._ws.close()


class CDPClient:
    """HTTP discovery plus temporary tabs on a local Chrome DevTools endpoint."""

    def __init__(self, cdp_url: str = "http://127.0.0.1:9222", *, timeout: float = 30.0) -> None:
        self.base_url = normalize_cdp_url(cdp_url)
        self.timeout = timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    # ------------------------------------------------------------------ HTTP

    def _http(self, path: str, *, method: str = "GET", allow_http_error: bool = False) -> Any:
        url = f"{self.base_url}{path}"
        request = urllib.request.Request(url, method=method)
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            if allow_http_error:
                raise
            raise CDPProtocolError(f"CDP HTTP {exc.code}: {path}") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise CDPUnavailableError(
                f"无法连接 Chrome CDP：{self.base_url}（{exc}）", hint=CDP_HINT
            ) from exc
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            return body

    def version(self) -> dict[str, Any]:
        """GET /json/version: browser version and browser-level WebSocket URL."""
        payload = self._http("/json/version")
        if not isinstance(payload, dict):
            raise CDPProtocolError("/json/version 返回结构异常")
        return payload

    def list_targets(self) -> list[Target]:
        """GET /json/list: currently open targets."""
        payload = self._http("/json/list")
        if not isinstance(payload, list):
            raise CDPProtocolError("/json/list 返回结构异常")
        return [Target.from_dict(item) for item in payload if isinstance(item, dict)]

    def new_target(self, url: str, *, allow_creator: bool = False) -> Target:
        """Open a temporary tab for an allowed URL (HTTP first, browser WebSocket fallback)."""
        allowed = ensure_allowed_url(url, allow_creator=allow_creator)
        quoted = urllib.parse.quote(allowed, safe="")
        for method in ("PUT", "GET"):
            try:
                payload = self._http(f"/json/new?{quoted}", method=method, allow_http_error=True)
            except urllib.error.HTTPError:
                continue
            if isinstance(payload, dict) and payload.get("id"):
                return Target.from_dict(payload)
        return self._create_target_via_browser(allowed)

    def _create_target_via_browser(self, url: str) -> Target:
        info = self.version()
        ws_url = str(info.get("webSocketDebuggerUrl") or "")
        if not ws_url:
            raise CDPProtocolError("浏览器未提供 webSocketDebuggerUrl")
        ws = WebSocketClient(ws_url, timeout=self.timeout)
        try:
            ws.connect()
        except (OSError, WebSocketError) as exc:
            raise CDPUnavailableError(f"无法连接浏览器 WebSocket：{exc}", hint=CDP_HINT) from exc
        session = CDPSession(ws, timeout=self.timeout)
        try:
            result = session.send("Target.createTarget", {"url": url})
        finally:
            session.close()
        target_id = str(result.get("targetId") or "")
        if not target_id:
            raise CDPProtocolError("Target.createTarget 未返回 targetId")
        for target in self.list_targets():
            if target.id == target_id:
                return target
        raise CDPProtocolError(f"新建标签页 {target_id} 未出现在 /json/list 中")

    def close_target(self, target_id: str) -> bool:
        """Close a tab; failures are reported as False, never raised into the caller."""
        if not target_id:
            return False
        try:
            self._http(f"/json/close/{target_id}", allow_http_error=True)
        except (urllib.error.HTTPError, XhsCliError, OSError):
            return False
        return True

    # -------------------------------------------------------------- sessions

    def connect(self, target: Target | str, *, allow_write: bool = False) -> CDPSession:
        """Attach to a page target (or a raw ws:// URL)."""
        ws_url = target.ws_url if isinstance(target, Target) else str(target)
        if not ws_url:
            raise CDPProtocolError("目标没有 webSocketDebuggerUrl")
        ws = WebSocketClient(ws_url, timeout=self.timeout)
        try:
            ws.connect()
        except (OSError, WebSocketError) as exc:
            raise CDPUnavailableError(f"无法连接页面 WebSocket：{exc}", hint=CDP_HINT) from exc
        return CDPSession(ws, timeout=self.timeout, allow_write=allow_write)

    @contextlib.contextmanager
    def open_page(
        self,
        url: str,
        *,
        wait_ready: bool = True,
        allow_write: bool = False,
        allow_creator: bool = False,
    ) -> Iterator[CDPSession]:
        """Open a temporary tab, yield its session, then close it."""
        target = self.new_target(url, allow_creator=allow_creator)
        session: CDPSession | None = None
        try:
            session = self.connect(target, allow_write=allow_write)
            if wait_ready:
                session.wait_ready()
            yield session
        finally:
            if session is not None:
                with contextlib.suppress(Exception):
                    session.close()
            self.close_target(target.id)

    def wait_until_ready(self, *, timeout: float = 30.0, interval: float = 0.5) -> dict[str, Any]:
        """Poll /json/version until the browser answers or the timeout expires."""
        deadline = time.monotonic() + timeout
        last: Exception | None = None
        while True:
            try:
                return self.version()
            except CDPUnavailableError as exc:
                last = exc
            if time.monotonic() >= deadline:
                raise CDPUnavailableError(
                    f"等待 Chrome CDP 就绪超时：{self.base_url}（{last}）", hint=CDP_HINT
                ) from last
            time.sleep(interval)


# ------------------------------------------------------------- browser launch


def detect_browser(explicit: str | None = None) -> Path:
    """Resolve a Chrome / Chromium / Edge binary: explicit path, env, then candidates."""
    raw = (explicit or os.environ.get(ENV_BROWSER, "") or "").strip()
    if raw:
        path = Path(raw).expanduser()
        if not path.exists():
            raise InvalidArgumentError(
                f"指定的浏览器不存在：{path}",
                hint="用 --browser 传入 Chrome / Chromium / Edge 可执行文件的完整路径。",
            )
        if not os.access(path, os.X_OK):
            raise InvalidArgumentError(f"指定的浏览器不可执行：{path}")
        return path
    for candidate in BROWSER_CANDIDATES:
        path = Path(candidate)
        if path.exists() and os.access(path, os.X_OK):
            return path
    raise NotFoundError(
        "未在本机找到 Chrome / Chromium / Edge。",
        hint="请用 --browser 指定可执行文件，例如 "
        '"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"。',
    )


def launch_browser(
    browser: Path,
    *,
    port: int,
    profile_dir: Path,
    url: str,
    headless: bool = False,
) -> subprocess.Popen[bytes]:
    """Start a visible browser with an isolated profile and a DevTools port."""
    if not 1 <= int(port) <= 65535:
        raise InvalidArgumentError(f"调试端口无效：{port}")
    profile_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(profile_dir, 0o700)
    args = [
        str(browser),
        f"--remote-debugging-port={int(port)}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
    ]
    if headless:
        args.append("--headless=new")
    args.append(ensure_allowed_url(url))
    try:
        return subprocess.Popen(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        raise CDPUnavailableError(f"无法启动浏览器 {browser}：{exc}", hint=CDP_HINT) from exc


def stop_browser(process: subprocess.Popen[bytes], *, timeout: float = 10.0) -> bool:
    """Terminate a launched browser; returns False when it had already exited."""
    if process.poll() is not None:
        return False
    process.terminate()
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=timeout)
    return True
