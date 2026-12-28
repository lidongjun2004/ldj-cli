"""One-shot browser login: pop a real Chromium window and harvest Zhihu cookies.

Pure standard library. A locally installed Chromium-family browser is started
with an isolated profile directory and a loopback-only DevTools endpoint; a
minimal RFC 6455 WebSocket client then polls Storage.getCookies (falling back
to Network.getCookies) until the login cookie z_c0 shows up.

Cookie values never reach stdout/stderr: they are persisted through ConfigStore
(0600 file / 0700 directory) and only masked summaries plus the public account
name are returned to callers.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from zhihu_cli.client import ZhihuClient
from zhihu_cli.config import ConfigStore, Credentials, default_config_dir
from zhihu_cli.errors import (
    BrowserLoginError,
    BrowserNotFoundError,
    LoginTimeoutError,
    ZhihuCLIError,
)

ENV_BROWSER = "ZHIHU_CLI_BROWSER"
LOOPBACK_HOST = "127.0.0.1"
SIGNIN_URL = "https://www.zhihu.com/signin"
PROFILE_DIRNAME = "browser-profile"

DEFAULT_TIMEOUT = 180.0
POLL_INTERVAL = 1.5
HTTP_TIMEOUT = 3.0
SOCKET_TIMEOUT = 10.0
SHUTDOWN_TIMEOUT = 5.0

LOGIN_COOKIE = "z_c0"
DEVICE_COOKIE = "d_c0"
# Fixed whitelist: only these auxiliary risk-control cookies are stored.
EXTRA_COOKIE_KEYS = ("_xsrf", "SESSIONID", "JOID", "OSD", "q_c1")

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
WINDOWS_BROWSER_SUFFIXES = (
    "Google/Chrome/Application/chrome.exe",
    "Microsoft/Edge/Application/msedge.exe",
    "BraveSoftware/Brave-Browser/Application/brave.exe",
    "Chromium/Application/chrome.exe",
)

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OPCODE_CONTINUATION = 0x0
OPCODE_TEXT = 0x1
OPCODE_BINARY = 0x2
OPCODE_CLOSE = 0x8
OPCODE_PING = 0x9
OPCODE_PONG = 0xA
MAX_CONTROL_PAYLOAD = 125


class CDPError(BrowserLoginError):
    """A DevTools method replied with an error payload."""


# --- RFC 6455 framing ------------------------------------------------------


def apply_mask(payload: bytes, mask: bytes) -> bytes:
    """XOR a payload with a 4-byte WebSocket mask."""
    if len(mask) != 4:
        raise ValueError("WebSocket 掩码必须是 4 字节。")
    return bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))


def encode_frame(
    payload: bytes, *, opcode: int = OPCODE_TEXT, mask: bytes | None = None
) -> bytes:
    """Serialize one WebSocket frame with FIN set; client frames must be masked."""
    if opcode >= 0x8 and len(payload) > MAX_CONTROL_PAYLOAD:
        raise ValueError("控制帧负载不能超过 125 字节。")

    header = bytearray([0x80 | opcode])
    length = len(payload)
    mask_bit = 0x80 if mask is not None else 0x00
    if length < 126:
        header.append(mask_bit | length)
    elif length < 1 << 16:
        header.append(mask_bit | 126)
        header += struct.pack("!H", length)
    else:
        header.append(mask_bit | 127)
        header += struct.pack("!Q", length)

    if mask is None:
        return bytes(header) + payload
    header += mask
    return bytes(header) + apply_mask(payload, mask)


@dataclass(slots=True)
class Frame:
    """One decoded WebSocket frame."""

    fin: bool
    opcode: int
    payload: bytes


class FrameReader:
    """Buffered reader that turns a socket byte stream into WebSocket frames."""

    def __init__(self, sock: Any) -> None:
        self._sock = sock
        self._buffer = bytearray()

    def _fill(self) -> None:
        chunk = self._sock.recv(65536)
        if not chunk:
            raise BrowserLoginError("本机调试连接被对端关闭。")
        self._buffer += chunk

    def read_exact(self, size: int) -> bytes:
        while len(self._buffer) < size:
            self._fill()
        data = bytes(self._buffer[:size])
        del self._buffer[:size]
        return data

    def read_until(self, marker: bytes) -> bytes:
        while True:
            index = self._buffer.find(marker)
            if index != -1:
                end = index + len(marker)
                data = bytes(self._buffer[:end])
                del self._buffer[:end]
                return data
            self._fill()

    def read_frame(self) -> Frame:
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
            payload = apply_mask(payload, mask)
        return Frame(fin=fin, opcode=opcode, payload=payload)


class WebSocketClient:
    """Minimal RFC 6455 client restricted to ws://127.0.0.1 endpoints."""

    def __init__(self, url: str, *, timeout: float = SOCKET_TIMEOUT) -> None:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "ws":
            raise BrowserLoginError(f"只支持本机 ws:// 调试地址：{url}")
        host = (parsed.hostname or "").lower()
        if host != LOOPBACK_HOST:
            raise BrowserLoginError(f"只允许连接本机 {LOOPBACK_HOST} 调试端口：{host or url}")

        self._port = parsed.port or 80
        path = parsed.path or "/"
        self._path = f"{path}?{parsed.query}" if parsed.query else path
        self._timeout = timeout
        self._socket: Any = None
        self._reader: FrameReader | None = None

    def connect(self) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        try:
            sock = socket.create_connection((LOOPBACK_HOST, self._port), timeout=self._timeout)
        except OSError as exc:
            raise BrowserLoginError(f"无法连接本机调试端口 {self._port}：{exc}") from exc
        sock.settimeout(self._timeout)
        self._socket = sock
        reader = FrameReader(sock)
        self._reader = reader

        request = (
            f"GET {self._path} HTTP/1.1\r\n"
            f"Host: {LOOPBACK_HOST}:{self._port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        try:
            sock.sendall(request.encode("ascii"))
            head = reader.read_until(b"\r\n\r\n").decode("latin-1")
        except OSError as exc:
            self.close()
            raise BrowserLoginError(f"WebSocket 握手失败：{exc}") from exc

        lines = head.split("\r\n")
        status = lines[0].split(" ", 2)
        if len(status) < 2 or status[1] != "101":
            self.close()
            raise BrowserLoginError(f"调试端口拒绝了 WebSocket 握手（{lines[0]}）。")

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
            raise BrowserLoginError("调试端口返回的 Sec-WebSocket-Accept 校验失败。")

    def send_text(self, text: str) -> None:
        sock = self._socket
        if sock is None:
            raise BrowserLoginError("WebSocket 尚未连接。")
        try:
            sock.sendall(encode_frame(text.encode("utf-8"), mask=os.urandom(4)))
        except OSError as exc:
            raise BrowserLoginError(f"发送调试消息失败：{exc}") from exc

    def recv_text(self) -> str:
        reader = self._reader
        if reader is None:
            raise BrowserLoginError("WebSocket 尚未连接。")

        chunks: list[bytes] = []
        while True:
            try:
                frame = reader.read_frame()
            except OSError as exc:
                raise BrowserLoginError(f"读取调试消息失败：{exc}") from exc
            if frame.opcode == OPCODE_CLOSE:
                raise BrowserLoginError("调试连接已关闭。")
            if frame.opcode == OPCODE_PING:
                self._send_control(OPCODE_PONG, frame.payload)
                continue
            if frame.opcode == OPCODE_PONG:
                continue
            if frame.opcode == OPCODE_BINARY:
                raise BrowserLoginError("收到非预期的二进制调试消息。")
            chunks.append(frame.payload)
            if frame.fin:
                return b"".join(chunks).decode("utf-8", errors="replace")

    def _send_control(self, opcode: int, payload: bytes) -> None:
        sock = self._socket
        if sock is None:
            return
        frame = encode_frame(payload[:MAX_CONTROL_PAYLOAD], opcode=opcode, mask=os.urandom(4))
        try:
            sock.sendall(frame)
        except OSError:
            pass

    def close(self) -> None:
        sock = self._socket
        self._socket = None
        self._reader = None
        if sock is None:
            return
        try:
            sock.sendall(encode_frame(b"", opcode=OPCODE_CLOSE, mask=os.urandom(4)))
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass


# --- Chrome DevTools Protocol ---------------------------------------------


class CDPSession:
    """Send one DevTools method and wait for the reply with the same id."""

    def __init__(self, websocket: WebSocketClient) -> None:
        self._ws = websocket
        self._next_id = 0

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._next_id += 1
        message_id = self._next_id
        self._ws.send_text(
            json.dumps({"id": message_id, "method": method, "params": params or {}})
        )

        while True:
            raw = self._ws.recv_text()
            try:
                message = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise BrowserLoginError(f"调试端口返回了非 JSON 消息：{exc}") from exc
            if not isinstance(message, dict) or message.get("id") != message_id:
                continue  # events and stale replies are ignored
            error = message.get("error")
            if isinstance(error, dict):
                raise CDPError(f"{method} 调用失败：{error.get('message') or error}")
            result = message.get("result")
            return result if isinstance(result, dict) else {}


def fetch_cookies(session: CDPSession) -> list[Any]:
    """Read the browser cookie jar, falling back to the Network domain."""
    try:
        result = session.call("Storage.getCookies")
    except CDPError:
        result = session.call("Network.getCookies")
    cookies = result.get("cookies")
    return cookies if isinstance(cookies, list) else []


# --- cookie selection ------------------------------------------------------


def is_zhihu_domain(domain: str) -> bool:
    """True when a cookie domain belongs to zhihu.com (leading dot tolerated)."""
    host = (domain or "").strip().lstrip(".").lower()
    return host == "zhihu.com" or host.endswith(".zhihu.com")


def _is_safe_value(value: str) -> bool:
    """Cookie values must survive ConfigStore validation (no whitespace or ';')."""
    return bool(value) and not any(char.isspace() or char == ";" for char in value)


def select_login_cookies(cookies: Iterable[Any]) -> dict[str, str] | None:
    """Pick the login cookie set out of a CDP cookie list.

    Returns None while z_c0 is still missing or empty. Otherwise the mapping
    holds z_c0, an optional d_c0 and a whitelisted cookie_extra string;
    third-party tracking cookies are dropped.
    """
    found: dict[str, str] = {}
    for item in cookies:
        if not isinstance(item, dict):
            continue
        if not is_zhihu_domain(str(item.get("domain") or "")):
            continue
        name = str(item.get("name") or "")
        value = str(item.get("value") or "")
        if not name or name in found or not _is_safe_value(value):
            continue
        if name in (LOGIN_COOKIE, DEVICE_COOKIE) or name in EXTRA_COOKIE_KEYS:
            found[name] = value

    if not found.get(LOGIN_COOKIE):
        return None

    selected = {LOGIN_COOKIE: found[LOGIN_COOKIE]}
    if DEVICE_COOKIE in found:
        selected[DEVICE_COOKIE] = found[DEVICE_COOKIE]
    extra = "; ".join(f"{key}={found[key]}" for key in EXTRA_COOKIE_KEYS if key in found)
    if extra:
        selected["cookie_extra"] = extra
    return selected


# --- browser discovery, profile and process --------------------------------


def _is_executable(path: str) -> bool:
    candidate = Path(path).expanduser()
    return candidate.is_file() and os.access(candidate, os.X_OK)


def browser_candidates() -> list[str]:
    """Ordered Chromium-family browser locations for the current platform."""
    candidates: list[str] = []
    if sys.platform == "darwin":
        candidates.extend(MAC_BROWSER_PATHS)
        home_apps = Path.home() / "Applications"
        candidates.extend(
            str(home_apps / path.removeprefix("/Applications/")) for path in MAC_BROWSER_PATHS
        )
    elif sys.platform == "win32":
        roots = [
            os.environ.get(name, "")
            for name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")
        ]
        for root in roots:
            if root:
                candidates.extend(str(Path(root) / suffix) for suffix in WINDOWS_BROWSER_SUFFIXES)

    found = (shutil.which(name) for name in LINUX_BROWSER_COMMANDS)
    candidates.extend(path for path in found if path)
    return candidates


def detect_browser(override: str | None = None) -> str:
    """Resolve a Chromium-family browser executable, honouring explicit overrides."""
    explicit = (override or os.environ.get(ENV_BROWSER, "")).strip()
    if explicit:
        if _is_executable(explicit):
            return str(Path(explicit).expanduser())
        raise BrowserNotFoundError(
            f"指定的浏览器不可用：{explicit}",
            hint=f"请确认路径存在且可执行，或去掉 --browser / {ENV_BROWSER} 让 zhihu-cli 自动检测。",
        )

    for candidate in browser_candidates():
        if _is_executable(candidate):
            return candidate
    raise BrowserNotFoundError(
        "未找到 Chrome / Chromium / Edge / Brave 浏览器。",
        hint=f"请安装其中之一，或用 --browser PATH / 环境变量 {ENV_BROWSER} 指定可执行文件。",
    )


def allocate_port() -> int:
    """Reserve a free loopback TCP port (released before the browser binds it)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((LOOPBACK_HOST, 0))
        return int(sock.getsockname()[1])


def default_profile_dir() -> Path:
    """Isolated browser profile, kept out of the user's daily Chrome profile."""
    return default_config_dir() / PROFILE_DIRNAME


def ensure_profile_dir(path: Path | str | None = None) -> Path:
    """Create or reuse the isolated profile directory with 0700 permissions."""
    profile = Path(path).expanduser() if path else default_profile_dir()
    profile.mkdir(parents=True, exist_ok=True)
    os.chmod(profile, 0o700)
    return profile


def launch_browser(
    browser: str,
    *,
    port: int,
    profile_dir: Path,
    url: str = SIGNIN_URL,
    headless: bool = False,
) -> subprocess.Popen[bytes]:
    """Open a controlled Chromium window (visible by default) on the target URL."""
    args = [
        browser,
        f"--remote-debugging-port={port}",
        f"--remote-debugging-address={LOOPBACK_HOST}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if headless:
        args.append("--headless=new")
    else:
        args.append("--new-window")
    args.append(url)
    try:
        return subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        raise BrowserLoginError(f"无法启动浏览器 {browser}：{exc}") from exc


def close_browser(process: Any) -> None:
    """Terminate the temporary browser window, escalating to kill when needed."""
    if process is None:
        return
    try:
        if process.poll() is not None:
            return
    except OSError:
        return

    try:
        process.terminate()
    except OSError:
        pass
    try:
        process.wait(timeout=SHUTDOWN_TIMEOUT)
        return
    except subprocess.TimeoutExpired:
        pass
    except OSError:
        return

    try:
        process.kill()
    except OSError:
        pass
    try:
        process.wait(timeout=SHUTDOWN_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError):
        pass


# --- DevTools target discovery --------------------------------------------


def _http_json(url: str, *, method: str = "GET") -> Any:
    request = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
        raw = response.read()
    return json.loads(raw.decode("utf-8", errors="replace"))


def list_targets(port: int) -> list[dict[str, Any]]:
    """Return DevTools targets, or an empty list while the port is not ready."""
    try:
        payload = _http_json(f"http://{LOOPBACK_HOST}:{port}/json/list")
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        return []
    if not isinstance(payload, list):
        return []
    return [item for item in payload if isinstance(item, dict)]


def wait_for_target(
    port: int,
    *,
    deadline: float,
    interval: float = POLL_INTERVAL,
    alive: Callable[[], bool] | None = None,
) -> str:
    """Wait until the browser exposes a page target with a WebSocket endpoint."""
    while True:
        for target in list_targets(port):
            if target.get("type") == "page" and target.get("webSocketDebuggerUrl"):
                return str(target["webSocketDebuggerUrl"])
        if alive is not None and not alive():
            raise BrowserLoginError(
                "浏览器在建立调试连接前已退出。",
                hint="请重新执行 zhihu-cli auth login。",
            )
        if time.monotonic() >= deadline:
            raise BrowserLoginError(
                f"浏览器未在本机调试端口 {port} 上暴露页面。",
                hint="请确认浏览器窗口已打开，或升级浏览器版本后重试。",
            )
        time.sleep(interval)


def wait_for_login_cookies(
    session: CDPSession,
    *,
    deadline: float,
    interval: float = POLL_INTERVAL,
    alive: Callable[[], bool] | None = None,
) -> dict[str, str]:
    """Poll cookies until z_c0 appears, the browser exits or the deadline hits."""
    while True:
        selected = select_login_cookies(fetch_cookies(session))
        if selected is not None:
            return selected
        if alive is not None and not alive():
            raise BrowserLoginError(
                "浏览器在登录完成前已退出。",
                hint="请重新执行 zhihu-cli auth login。",
            )
        if time.monotonic() >= deadline:
            raise LoginTimeoutError(
                "等待登录超时：未检测到 z_c0。",
                hint="请重新执行 zhihu-cli auth login，并在浏览器窗口中完成扫码或一键登录。",
            )
        time.sleep(interval)


# --- orchestration ---------------------------------------------------------


def default_verify(credentials: Credentials) -> dict[str, Any]:
    """Read-only login check against /api/v4/me; returns the public account view."""
    payload = ZhihuClient(credentials).fetch_me()
    if not isinstance(payload, dict):
        raise BrowserLoginError("登录态校验返回了非预期响应。")
    return {
        "name": str(payload.get("name") or "") or None,
        "url_token": str(payload.get("url_token") or "") or None,
    }


@dataclass(slots=True)
class LoginResult:
    """Outcome of one browser login run; never carries plaintext cookies."""

    saved: bool
    config_file: str
    credentials: dict[str, Any]
    browser: str
    profile_dir: str
    elapsed_seconds: float
    verified: bool = False
    account: dict[str, Any] | None = None
    verify_error: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "saved": self.saved,
            "config_file": self.config_file,
            "credentials": self.credentials,
            "browser": self.browser,
            "profile_dir": self.profile_dir,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "verified": self.verified,
            "account": self.account,
            "verify_error": self.verify_error,
        }


def run_login(
    *,
    store: ConfigStore,
    browser: str | None = None,
    profile_dir: Path | str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    poll_interval: float | None = None,
    do_verify: bool = True,
    verify: Callable[[Credentials], dict[str, Any]] | None = None,
    progress: Callable[[str], None] | None = None,
) -> LoginResult:
    """Run the full login flow: launch, wait for z_c0, persist, close, verify."""
    started = time.monotonic()
    deadline = started + max(timeout, 0.0)
    interval = POLL_INTERVAL if poll_interval is None else poll_interval
    say = progress or (lambda message: None)

    browser_path = detect_browser(browser)
    profile = ensure_profile_dir(profile_dir)
    port = allocate_port()

    say(f"正在启动浏览器：{browser_path}")
    process = launch_browser(browser_path, port=port, profile_dir=profile, url=SIGNIN_URL)
    say(f"请在弹出的浏览器窗口中扫码或一键登录知乎：{SIGNIN_URL}")

    def alive() -> bool:
        return process.poll() is None

    websocket: WebSocketClient | None = None
    try:
        ws_url = wait_for_target(port, deadline=deadline, interval=interval, alive=alive)
        websocket = WebSocketClient(ws_url)
        websocket.connect()
        selected = wait_for_login_cookies(
            CDPSession(websocket), deadline=deadline, interval=interval, alive=alive
        )
        config_file = store.save(
            z_c0=selected[LOGIN_COOKIE],
            d_c0=selected.get(DEVICE_COOKIE),
            cookie_extra=selected.get("cookie_extra"),
        )
    finally:
        if websocket is not None:
            websocket.close()
        close_browser(process)

    say("已检测到登录 Cookie 并写入本地配置。")
    credentials = store.load()
    result = LoginResult(
        saved=True,
        config_file=str(config_file),
        credentials=credentials.masked(),
        browser=browser_path,
        profile_dir=str(profile),
        elapsed_seconds=time.monotonic() - started,
    )

    if do_verify:
        checker = verify or default_verify
        try:
            result.account = checker(credentials)
            result.verified = True
        except ZhihuCLIError as exc:
            result.verify_error = exc.to_dict()
    return result
