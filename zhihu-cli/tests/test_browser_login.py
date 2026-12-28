"""Browser login: detection, RFC 6455 codec, mock CDP server end-to-end, CLI contract.

Every cookie value here is synthetic (prefixed with "fake-"). The mock DevTools
server runs on a real loopback TCP socket, so the WebSocket/CDP path under test
is the production code path.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import stat
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest

from zhihu_cli import browser_login
from zhihu_cli.browser_login import (
    LOOPBACK_HOST,
    OPCODE_CLOSE,
    OPCODE_PING,
    OPCODE_TEXT,
    WS_GUID,
    FrameReader,
    apply_mask,
    encode_frame,
    select_login_cookies,
)
from zhihu_cli.config import ConfigStore
from zhihu_cli.errors import (
    BrowserLoginError,
    BrowserNotFoundError,
    LoginTimeoutError,
    RiskControlError,
)

FAKE_COOKIES: list[dict[str, Any]] = [
    {"name": "z_c0", "value": "fake-z-c0", "domain": ".zhihu.com", "path": "/"},
    {"name": "d_c0", "value": "fake-d-c0", "domain": ".zhihu.com", "path": "/"},
    {"name": "_xsrf", "value": "fake-xsrf", "domain": ".zhihu.com", "path": "/"},
    {"name": "SESSIONID", "value": "fake-session", "domain": "www.zhihu.com", "path": "/"},
    {"name": "JOID", "value": "fake-jo", "domain": ".zhihu.com", "path": "/"},
    {"name": "OSD", "value": "fake-osd", "domain": ".zhihu.com", "path": "/"},
    {"name": "q_c1", "value": "fake-qc1", "domain": ".zhihu.com", "path": "/"},
    {"name": "_ga", "value": "fake-ga", "domain": ".zhihu.com", "path": "/"},
    {"name": "z_c0", "value": "fake-third-party", "domain": "tracker.example.com", "path": "/"},
]
PLAINTEXT_VALUES = [item["value"] for item in FAKE_COOKIES]


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _make_executable(tmp_path: Path, name: str = "fake-browser") -> Path:
    path = tmp_path / name
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(path, 0o755)
    return path


class FakeProcess:
    """Stand-in for subprocess.Popen of the temporary browser window."""

    def __init__(self, *, exit_code: int | None = None, ignore_terminate: bool = False) -> None:
        self.terminated = False
        self.killed = False
        self.waits = 0
        self._exit_code = exit_code
        self._ignore_terminate = ignore_terminate

    def poll(self) -> int | None:
        return self._exit_code

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True
        self._exit_code = -9

    def wait(self, timeout: float | None = None) -> int | None:
        self.waits += 1
        if self._ignore_terminate and not self.killed:
            raise subprocess.TimeoutExpired(cmd="fake-browser", timeout=timeout or 0)
        return self._exit_code


class MockCDPServer:
    """Loopback HTTP + RFC 6455 server answering CDP cookie calls."""

    def __init__(
        self,
        batches: list[list[dict[str, Any]]],
        *,
        storage_supported: bool = True,
        ping_before_reply: bool = False,
    ) -> None:
        self._batches = list(batches) or [[]]
        self._storage_supported = storage_supported
        self._ping_before_reply = ping_before_reply
        self._cookie_calls = 0
        self.methods: list[str] = []
        self._closed = threading.Event()
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._socket.bind((LOOPBACK_HOST, 0))
        self._socket.listen(8)
        self.port = int(self._socket.getsockname()[1])
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> MockCDPServer:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._closed.set()
        try:
            self._socket.close()
        except OSError:
            pass
        self._thread.join(timeout=5)

    def __enter__(self) -> MockCDPServer:
        return self.start()

    def __exit__(self, *exc: object) -> bool:
        self.stop()
        return False

    # --- server internals -------------------------------------------------

    def _serve(self) -> None:
        while not self._closed.is_set():
            try:
                conn, _ = self._socket.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(5)
            reader = FrameReader(conn)
            try:
                head = reader.read_until(b"\r\n\r\n").decode("latin-1")
            except (BrowserLoginError, OSError):
                return
            path = head.split("\r\n")[0].split(" ")[1]

            if "upgrade: websocket" not in head.lower():
                self._respond_http(conn, path)
                return

            key = ""
            for line in head.split("\r\n")[1:]:
                name, _, value = line.partition(":")
                if name.strip().lower() == "sec-websocket-key":
                    key = value.strip()
            accept = base64.b64encode(
                hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
            ).decode("ascii")
            conn.sendall(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n"
                    "\r\n"
                ).encode("ascii")
            )
            if self._ping_before_reply:
                conn.sendall(encode_frame(b"ping", opcode=OPCODE_PING))

            while not self._closed.is_set():
                try:
                    frame = reader.read_frame()
                except (BrowserLoginError, OSError):
                    return
                if frame.opcode == OPCODE_CLOSE:
                    return
                if frame.opcode != OPCODE_TEXT:
                    continue  # pong and other control frames need no reply
                self._respond_cdp(conn, json.loads(frame.payload.decode("utf-8")))

    def _respond_http(self, conn: socket.socket, path: str) -> None:
        if not path.startswith("/json/list"):
            body = b"{}"
        else:
            body = json.dumps(
                [
                    {
                        "type": "page",
                        "url": browser_login.SIGNIN_URL,
                        "webSocketDebuggerUrl": (
                            f"ws://{LOOPBACK_HOST}:{self.port}/devtools/page/MOCK"
                        ),
                    }
                ]
            ).encode("utf-8")
        conn.sendall(
            (
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Connection: close\r\n"
                "\r\n"
            ).encode("ascii")
            + body
        )

    def _respond_cdp(self, conn: socket.socket, message: dict[str, Any]) -> None:
        method = str(message.get("method") or "")
        self.methods.append(method)
        message_id = message.get("id")
        if method == "Storage.getCookies" and not self._storage_supported:
            payload: dict[str, Any] = {
                "id": message_id,
                "error": {"code": -32601, "message": "Storage.getCookies not found"},
            }
        else:
            batch = self._batches[min(self._cookie_calls, len(self._batches) - 1)]
            self._cookie_calls += 1
            payload = {"id": message_id, "result": {"cookies": batch}}
        conn.sendall(encode_frame(json.dumps(payload).encode("utf-8")))


def _patch_browser(
    monkeypatch: pytest.MonkeyPatch,
    server: MockCDPServer,
    process: FakeProcess,
    executable: Path,
) -> dict[str, Any]:
    """Point run_login at the mock server instead of a real browser."""
    launched: dict[str, Any] = {}

    def fake_launch(browser: str, **kwargs: Any) -> FakeProcess:
        launched["browser"] = browser
        launched.update(kwargs)
        return process

    monkeypatch.setattr(browser_login, "detect_browser", lambda override=None: str(executable))
    monkeypatch.setattr(browser_login, "allocate_port", lambda: server.port)
    monkeypatch.setattr(browser_login, "launch_browser", fake_launch)
    return launched


# --- browser detection -----------------------------------------------------


def test_macos_candidates_cover_chromium_family():
    joined = " ".join(browser_login.MAC_BROWSER_PATHS)
    for name in ("Google Chrome", "Microsoft Edge", "Brave Browser", "Chromium"):
        assert name in joined


def test_detect_browser_prefers_explicit_override(tmp_path, monkeypatch):
    monkeypatch.delenv(browser_login.ENV_BROWSER, raising=False)
    executable = _make_executable(tmp_path)

    assert browser_login.detect_browser(str(executable)) == str(executable)


def test_detect_browser_uses_env_override(tmp_path, monkeypatch):
    executable = _make_executable(tmp_path)
    monkeypatch.setenv(browser_login.ENV_BROWSER, str(executable))

    assert browser_login.detect_browser() == str(executable)


def test_detect_browser_falls_back_to_candidates(tmp_path, monkeypatch):
    monkeypatch.delenv(browser_login.ENV_BROWSER, raising=False)
    executable = _make_executable(tmp_path)
    monkeypatch.setattr(
        browser_login,
        "browser_candidates",
        lambda: [str(tmp_path / "missing"), str(executable)],
    )

    assert browser_login.detect_browser() == str(executable)


def test_detect_browser_without_any_browser(monkeypatch):
    monkeypatch.delenv(browser_login.ENV_BROWSER, raising=False)
    monkeypatch.setattr(browser_login, "browser_candidates", list)

    with pytest.raises(BrowserNotFoundError) as excinfo:
        browser_login.detect_browser()
    assert excinfo.value.code == "BROWSER_NOT_FOUND"
    assert "ZHIHU_CLI_BROWSER" in (excinfo.value.hint or "")


def test_detect_browser_rejects_unusable_override(tmp_path, monkeypatch):
    monkeypatch.delenv(browser_login.ENV_BROWSER, raising=False)

    with pytest.raises(BrowserNotFoundError) as excinfo:
        browser_login.detect_browser(str(tmp_path / "nope"))
    assert excinfo.value.code == "BROWSER_NOT_FOUND"


def test_allocate_port_is_free_loopback_port():
    port = browser_login.allocate_port()

    assert 1024 < port < 65536
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((LOOPBACK_HOST, port))  # still bindable right after allocation


def test_ensure_profile_dir_is_private(tmp_path):
    profile = browser_login.ensure_profile_dir(tmp_path / "profile")

    assert profile.is_dir()
    assert _mode(profile) == 0o700


# --- RFC 6455 codec --------------------------------------------------------


def test_apply_mask_is_reversible():
    payload = b"zhihu-cli"
    mask = b"\x01\x02\x03\x04"

    masked = apply_mask(payload, mask)
    assert masked != payload
    assert apply_mask(masked, mask) == payload


def test_apply_mask_requires_four_bytes():
    with pytest.raises(ValueError):
        apply_mask(b"x", b"\x01\x02")


@pytest.mark.parametrize("size", [0, 5, 125, 126, 1000, 70000])
def test_frame_roundtrip_over_socketpair(size):
    payload = (bytes(range(256)) * (size // 256 + 1))[:size]
    left, right = socket.socketpair()
    # A large frame fills the socketpair buffer, so the writer needs its own thread.
    writer = threading.Thread(
        target=left.sendall, args=(encode_frame(payload, mask=b"\x0a\x0b\x0c\x0d"),), daemon=True
    )
    writer.start()
    try:
        frame = FrameReader(right).read_frame()
    finally:
        writer.join(timeout=5)
        left.close()
        right.close()

    assert frame.fin is True
    assert frame.opcode == OPCODE_TEXT
    assert frame.payload == payload


def test_client_frames_are_masked():
    raw = encode_frame(b"hi", mask=b"\x01\x02\x03\x04")

    assert raw[1] & 0x80  # MASK bit set
    assert raw[1] & 0x7F == 2


def test_server_frames_are_unmasked():
    raw = encode_frame(b"hi")

    assert not raw[1] & 0x80


def test_encode_frame_rejects_oversized_control_frame():
    with pytest.raises(ValueError):
        encode_frame(b"x" * 126, opcode=OPCODE_CLOSE)


def test_frame_reader_read_until_keeps_remainder():
    left, right = socket.socketpair()
    right.settimeout(5)
    try:
        left.sendall(b"HTTP/1.1 101 OK\r\n\r\nleftover")
        reader = FrameReader(right)
        head = reader.read_until(b"\r\n\r\n")
        assert head.endswith(b"\r\n\r\n")
        assert reader.read_exact(len(b"leftover")) == b"leftover"
    finally:
        left.close()
        right.close()


def test_websocket_client_rejects_remote_host():
    with pytest.raises(BrowserLoginError):
        browser_login.WebSocketClient("ws://192.0.2.10:9222/devtools/page/1")


def test_websocket_client_rejects_non_ws_scheme():
    with pytest.raises(BrowserLoginError):
        browser_login.WebSocketClient("wss://127.0.0.1:9222/devtools/page/1")


def test_websocket_client_requires_connection_before_send():
    client = browser_login.WebSocketClient("ws://127.0.0.1:1/devtools/page/1")

    with pytest.raises(BrowserLoginError):
        client.send_text("{}")


# --- cookie selection ------------------------------------------------------


def test_select_login_cookies_requires_z_c0():
    assert select_login_cookies([{"name": "d_c0", "value": "fake-d", "domain": ".zhihu.com"}]) is None
    assert select_login_cookies([{"name": "z_c0", "value": "", "domain": ".zhihu.com"}]) is None


def test_select_login_cookies_whitelists_extras_and_drops_third_party():
    selected = select_login_cookies(FAKE_COOKIES)

    assert selected is not None
    assert selected["z_c0"] == "fake-z-c0"
    assert selected["d_c0"] == "fake-d-c0"
    assert selected["cookie_extra"] == (
        "_xsrf=fake-xsrf; SESSIONID=fake-session; JOID=fake-jo; OSD=fake-osd; q_c1=fake-qc1"
    )
    assert "fake-ga" not in selected["cookie_extra"]
    assert "fake-third-party" not in json.dumps(selected)


def test_select_login_cookies_skips_unsafe_values():
    selected = select_login_cookies(
        [
            {"name": "z_c0", "value": "fake-z-c0", "domain": ".zhihu.com"},
            {"name": "d_c0", "value": "bad value", "domain": ".zhihu.com"},
            {"name": "_xsrf", "value": "bad;value", "domain": ".zhihu.com"},
        ]
    )

    assert selected == {"z_c0": "fake-z-c0"}


def test_is_zhihu_domain():
    assert browser_login.is_zhihu_domain(".zhihu.com")
    assert browser_login.is_zhihu_domain("www.zhihu.com")
    assert not browser_login.is_zhihu_domain("zhihu.com.evil.example")
    assert not browser_login.is_zhihu_domain("")


# --- end-to-end against a real loopback mock CDP server --------------------


def test_run_login_end_to_end(tmp_path, monkeypatch, capsys):
    server = MockCDPServer([[], FAKE_COOKIES]).start()
    process = FakeProcess()
    executable = _make_executable(tmp_path)
    launched = _patch_browser(monkeypatch, server, process, executable)
    store = ConfigStore(tmp_path / "cfg")
    messages: list[str] = []

    try:
        result = browser_login.run_login(
            store=store,
            timeout=10,
            poll_interval=0.05,
            verify=lambda credentials: {"name": "测试用户", "url_token": "test-user"},
            progress=messages.append,
        )
    finally:
        server.stop()

    assert launched["browser"] == str(executable)
    assert launched["port"] == server.port
    assert launched["url"] == browser_login.SIGNIN_URL
    assert "Storage.getCookies" in server.methods

    payload = json.loads(store.config_file.read_text(encoding="utf-8"))
    assert payload["z_c0"] == "fake-z-c0"
    assert payload["d_c0"] == "fake-d-c0"
    assert "fake-ga" not in payload["cookie_extra"]
    assert _mode(store.config_file) == 0o600
    assert _mode(store.config_dir) == 0o700

    assert result.saved is True
    assert result.verified is True
    assert result.account == {"name": "测试用户", "url_token": "test-user"}
    assert result.credentials["z_c0"] == {"present": True, "length": len("fake-z-c0")}
    assert process.terminated is True
    assert process.killed is False

    captured = capsys.readouterr()
    printed = captured.out + captured.err + "".join(messages) + json.dumps(result.to_dict())
    for value in PLAINTEXT_VALUES:
        assert value not in printed


def test_run_login_falls_back_to_network_get_cookies(tmp_path, monkeypatch):
    server = MockCDPServer([FAKE_COOKIES], storage_supported=False).start()
    process = FakeProcess()
    _patch_browser(monkeypatch, server, process, _make_executable(tmp_path))
    store = ConfigStore(tmp_path / "cfg")

    try:
        result = browser_login.run_login(
            store=store, timeout=10, poll_interval=0.05, do_verify=False
        )
    finally:
        server.stop()

    assert server.methods[0] == "Storage.getCookies"
    assert "Network.getCookies" in server.methods
    assert result.verified is False
    assert json.loads(store.config_file.read_text(encoding="utf-8"))["z_c0"] == "fake-z-c0"


def test_run_login_survives_server_ping(tmp_path, monkeypatch):
    server = MockCDPServer([FAKE_COOKIES], ping_before_reply=True).start()
    process = FakeProcess()
    _patch_browser(monkeypatch, server, process, _make_executable(tmp_path))
    store = ConfigStore(tmp_path / "cfg")

    try:
        result = browser_login.run_login(
            store=store, timeout=10, poll_interval=0.05, do_verify=False
        )
    finally:
        server.stop()

    assert result.saved is True


def test_run_login_times_out_without_z_c0(tmp_path, monkeypatch):
    server = MockCDPServer([[]]).start()
    process = FakeProcess()
    _patch_browser(monkeypatch, server, process, _make_executable(tmp_path))
    store = ConfigStore(tmp_path / "cfg")

    try:
        with pytest.raises(LoginTimeoutError) as excinfo:
            browser_login.run_login(
                store=store, timeout=0.3, poll_interval=0.05, do_verify=False
            )
    finally:
        server.stop()

    assert excinfo.value.code == "LOGIN_TIMEOUT"
    assert not store.config_file.exists()
    assert process.terminated is True


def test_run_login_fails_when_browser_exits(tmp_path, monkeypatch):
    server = MockCDPServer([[]]).start()
    process = FakeProcess(exit_code=1)
    _patch_browser(monkeypatch, server, process, _make_executable(tmp_path))
    store = ConfigStore(tmp_path / "cfg")

    try:
        with pytest.raises(BrowserLoginError):
            browser_login.run_login(
                store=store, timeout=5, poll_interval=0.05, do_verify=False
            )
    finally:
        server.stop()

    assert not store.config_file.exists()


def test_run_login_reports_missing_browser(tmp_path, monkeypatch):
    monkeypatch.delenv(browser_login.ENV_BROWSER, raising=False)
    monkeypatch.setattr(browser_login, "browser_candidates", list)
    store = ConfigStore(tmp_path / "cfg")

    with pytest.raises(BrowserNotFoundError) as excinfo:
        browser_login.run_login(store=store, timeout=1, poll_interval=0.05, do_verify=False)

    assert excinfo.value.code == "BROWSER_NOT_FOUND"


def test_close_browser_escalates_to_kill():
    process = FakeProcess(ignore_terminate=True)

    browser_login.close_browser(process)

    assert process.terminated is True
    assert process.killed is True


def test_close_browser_skips_finished_process():
    process = FakeProcess(exit_code=0)

    browser_login.close_browser(process)

    assert process.terminated is False


# --- CLI contract ----------------------------------------------------------


def test_auth_login_json_contract(run_cli, tmp_path, monkeypatch):
    server = MockCDPServer([FAKE_COOKIES]).start()
    process = FakeProcess()
    _patch_browser(monkeypatch, server, process, _make_executable(tmp_path))
    monkeypatch.setattr(browser_login, "POLL_INTERVAL", 0.05)
    monkeypatch.setattr(
        browser_login,
        "default_verify",
        lambda credentials: {"name": "测试用户", "url_token": "test-user"},
    )

    try:
        code, out, err = run_cli("auth", "login", "--timeout", "10", "--json")
    finally:
        server.stop()

    payload = json.loads(out)
    assert code == 0
    assert err == ""
    assert payload["ok"] is True
    assert payload["command"] == "auth login"
    data = payload["data"]
    assert data["saved"] is True
    assert data["verified"] is True
    assert data["account"] == {"name": "测试用户", "url_token": "test-user"}
    assert data["credentials"]["z_c0"] == {"present": True, "length": len("fake-z-c0")}
    assert data["verify_error"] is None
    for value in PLAINTEXT_VALUES:
        assert value not in out


def test_auth_login_human_output_shows_account(run_cli, tmp_path, monkeypatch):
    server = MockCDPServer([FAKE_COOKIES]).start()
    process = FakeProcess()
    _patch_browser(monkeypatch, server, process, _make_executable(tmp_path))
    monkeypatch.setattr(browser_login, "POLL_INTERVAL", 0.05)
    monkeypatch.setattr(
        browser_login,
        "default_verify",
        lambda credentials: {"name": "测试用户", "url_token": "test-user"},
    )

    try:
        code, out, err = run_cli("auth", "login", "--timeout", "10")
    finally:
        server.stop()

    assert code == 0
    assert "测试用户" in out
    assert "test-user" in out
    assert "正在启动浏览器" in err
    for value in PLAINTEXT_VALUES:
        assert value not in out + err


def test_auth_login_tolerates_verify_failure(run_cli, tmp_path, monkeypatch):
    server = MockCDPServer([FAKE_COOKIES]).start()
    process = FakeProcess()
    _patch_browser(monkeypatch, server, process, _make_executable(tmp_path))
    monkeypatch.setattr(browser_login, "POLL_INTERVAL", 0.05)

    def failing_verify(credentials: Any) -> dict[str, Any]:
        raise RiskControlError("请求被风控拦截")

    monkeypatch.setattr(browser_login, "default_verify", failing_verify)

    try:
        code, out, _ = run_cli("auth", "login", "--timeout", "10", "--json")
    finally:
        server.stop()

    payload = json.loads(out)
    assert code == 0
    assert payload["data"]["saved"] is True
    assert payload["data"]["verified"] is False
    assert payload["data"]["verify_error"]["code"] == "RISK_CONTROL"


def test_auth_login_no_verify_skips_check(run_cli, tmp_path, monkeypatch):
    server = MockCDPServer([FAKE_COOKIES]).start()
    process = FakeProcess()
    _patch_browser(monkeypatch, server, process, _make_executable(tmp_path))
    monkeypatch.setattr(browser_login, "POLL_INTERVAL", 0.05)

    def explode(credentials: Any) -> dict[str, Any]:
        raise AssertionError("--no-verify 不应触发校验")

    monkeypatch.setattr(browser_login, "default_verify", explode)

    try:
        code, out, _ = run_cli("auth", "login", "--timeout", "10", "--no-verify", "--json")
    finally:
        server.stop()

    assert code == 0
    assert json.loads(out)["data"]["verified"] is False
    assert json.loads(out)["data"]["verify_error"] is None


def test_auth_login_reports_missing_browser_as_json(run_cli, monkeypatch):
    monkeypatch.delenv(browser_login.ENV_BROWSER, raising=False)
    monkeypatch.setattr(browser_login, "browser_candidates", list)

    code, out, _ = run_cli("auth", "login", "--json")

    payload = json.loads(out)
    assert code == 1
    assert payload["ok"] is False
    assert payload["command"] == "auth login"
    assert payload["error"]["code"] == "BROWSER_NOT_FOUND"


def test_auth_login_rejects_non_positive_timeout(run_cli):
    code, out, _ = run_cli("auth", "login", "--timeout", "0", "--json")

    payload = json.loads(out)
    assert code == 1
    assert payload["error"]["code"] == "INVALID_ARGUMENT"
