"""Tests for ConfigStore permissions, DualSlotSession isolation, CAS forms and CDP framing."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from buaa_cli.auth import (
    OPCODE_TEXT,
    apply_ws_mask,
    encode_ws_frame,
    extract_buaa_cookies,
    headless_sso_login,
    make_auto_reauth_callback,
    parse_cas_login_page,
)
from buaa_cli.config import ConfigStore, CookieRecord, DualSlotSession, SavedCredentials
from buaa_cli.errors import AuthExpiredError, RiskControlError
from tests.conftest import MockTransportFactory, make_response


def test_config_store_permissions_and_isolation(tmp_store: ConfigStore) -> None:
    session = DualSlotSession(
        direct=[
            CookieRecord(name="CASTGC", value="TGT-1", domain="sso.buaa.edu.cn", http_only=True),
            CookieRecord(name="JSESSIONID", value="BAD-ICLASS", domain="iclass.buaa.edu.cn"),
        ],
        webvpn=[
            CookieRecord(name="wengine_vpn_ticketd_buaa_edu_cn", value="VPN-1", domain="d.buaa.edu.cn"),
        ],
        username="TEST99001",
        auth_mode="browser_cdp",
    )
    path = tmp_store.save_session(session)
    assert stat.S_IMODE(tmp_store.config_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    loaded = tmp_store.load_session()
    assert loaded.has_castgc("direct")
    assert not loaded.has_castgc("webvpn")
    assert loaded.has_webvpn_ticket()
    # iclass cookie must be stripped to prevent 8346/8347 deadlock
    assert all(c.domain != "iclass.buaa.edu.cn" for c in loaded.direct)

    # Masked view must never expose cookie values
    masked_json = json.dumps(loaded.masked())
    assert "TGT-1" not in masked_json
    assert "VPN-1" not in masked_json


def test_permission_warning_when_mode_too_wide(tmp_store: ConfigStore) -> None:
    tmp_store.save_session(DualSlotSession())
    os.chmod(tmp_store.session_file, 0o644)
    tmp_store.load_session()
    assert any("0o644" in w for w in tmp_store.warnings)
    checks = tmp_store.check_permissions()
    session_check = next(c for c in checks if c["path"] == str(tmp_store.session_file))
    assert session_check["ok"] is False


def test_encrypted_local_credentials_roundtrip(tmp_store: ConfigStore) -> None:
    backend = tmp_store.save_credentials(
        SavedCredentials(username="SYNTH1234", password="synth-secret-password"),
        backend="file",
    )
    assert backend == "file"
    raw_text = tmp_store.credentials_file.read_text(encoding="utf-8")
    assert "synth-secret-password" not in raw_text
    assert stat.S_IMODE(tmp_store.credentials_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(tmp_store.key_file.stat().st_mode) == 0o600

    loaded = tmp_store.load_credentials()
    assert loaded is not None
    assert loaded.username == "SYNTH1234"
    assert loaded.password == "synth-secret-password"

    assert tmp_store.clear_credentials() is True
    assert tmp_store.load_credentials() is None


def test_parse_cas_login_page_execution_and_captcha() -> None:
    normal_html = """
    <form>
      <input type="hidden" name="execution" value="e1s1_token_abc" />
      <div id="captchaDiv" style="display: none"><input name="captcha" /></div>
    </form>
    """
    info = parse_cas_login_page(normal_html)
    assert info.execution == "e1s1_token_abc"
    assert info.needs_captcha is False

    captcha_html = """
    <form>
      <input type="hidden" name="execution" value="e1s2" />
      <div id="captchaDiv" style="display: block"><input name="captcha" /></div>
    </form>
    """
    info2 = parse_cas_login_page(captcha_html)
    assert info2.needs_captcha is True


def test_headless_sso_login_success_and_captcha_block(
    tmp_store: ConfigStore,
    tmp_path: Path,
) -> None:
    empty_session = DualSlotSession()
    factory = MockTransportFactory(tmp_store, empty_session)

    def _handler(req: dict) -> object:
        if req["method"] == "GET" and "sso.buaa.edu.cn/login" in req["url"]:
            return make_response(
                req["url"],
                text='<input name="execution" value="exec-ok" />',
            )
        if req["method"] == "POST" and "sso.buaa.edu.cn/login" in req["url"]:
            # Simulate CAS setting CASTGC
            empty_session.upsert(
                "direct",
                CookieRecord(name="CASTGC", value="TGT-FRESH", domain="sso.buaa.edu.cn", http_only=True),
            )
            return make_response("https://uc.buaa.edu.cn/", text="ok")
        if "d.buaa.edu.cn/login" in req["url"]:
            empty_session.upsert(
                "webvpn",
                CookieRecord(
                    name="wengine_vpn_ticketd_buaa_edu_cn",
                    value="VPN-FRESH",
                    domain="d.buaa.edu.cn",
                    http_only=True,
                ),
            )
            return make_response("https://d.buaa.edu.cn/", route="webvpn", text="ok")
        return make_response(req["url"], status=404)

    tr = factory.build(_handler, route="direct")
    res = headless_sso_login(
        store=tmp_store,
        username="SYNTH8888",
        password="synthetic-password",
        save_credentials=True,
        credential_backend="file",
        transport=tr,
    )
    assert res["authenticated"] is True
    assert res["has_castgc"] is True
    assert res["webvpn_activated"] is True
    assert res["credentials_saved"] is True

    # Captcha challenge must raise RiskControlError (exit code 4)
    cap_factory = MockTransportFactory(ConfigStore(tmp_path / "cap"), DualSlotSession())
    cap_tr = cap_factory.build(
        lambda r: make_response(
            r["url"],
            text='<input name="execution" value="e2" /><div id="captchaDiv"><input name="captcha" /></div>',
        ),
        route="direct",
    )
    with pytest.raises(RiskControlError) as exc_info:
        headless_sso_login(
            store=ConfigStore(tmp_path / "cap"),
            username="SYNTH8888",
            password="synthetic-password",
            transport=cap_tr,
        )
    assert exc_info.value.exit_code == 4

    # Invalid password raises AuthExpiredError (exit code 3)
    bad_factory = MockTransportFactory(ConfigStore(tmp_path / "bad"), DualSlotSession())
    bad_tr = bad_factory.build(
        lambda r: make_response(
            r["url"],
            text='<input name="execution" value="e3" /><div id="errorDiv"><p>用户名或密码错误</p></div>',
        ),
        route="direct",
    )
    with pytest.raises(AuthExpiredError) as exc_info2:
        headless_sso_login(
            store=ConfigStore(tmp_path / "bad"),
            username="SYNTH8888",
            password="wrong",
            transport=bad_tr,
        )
    assert exc_info2.value.exit_code == 3


def test_auto_reauth_callback_missing_credentials_returns_false(tmp_store: ConfigStore, transport_factory: MockTransportFactory) -> None:
    cb = make_auto_reauth_callback(tmp_store)
    tr = transport_factory.build(lambda r: make_response(r["url"]))
    assert cb(tr) is False


def test_cdp_frame_and_cookie_extraction() -> None:
    mask = b"\x12\x34\x56\x78"
    payload = b'{"id":1,"method":"Storage.getCookies"}'
    assert apply_ws_mask(apply_ws_mask(payload, mask), mask) == payload
    frame = encode_ws_frame(payload, opcode=OPCODE_TEXT, mask=mask)
    assert frame[0] == 0x81
    assert (frame[1] & 0x80) == 0x80

    raw_cookies = [
        {"name": "CASTGC", "value": "TGT-ABC", "domain": "sso.buaa.edu.cn", "httpOnly": True, "secure": True},
        {"name": "wengine_vpn_ticketd_buaa_edu_cn", "value": "VPN-XYZ", "domain": "d.buaa.edu.cn", "httpOnly": True},
        {"name": "JSESSIONID", "value": "ICLASS-SKIP", "domain": "iclass.buaa.edu.cn"},
        {"name": "_ga", "value": "TRACKER", "domain": ".example.com"},
    ]
    sess = extract_buaa_cookies(raw_cookies, require_webvpn=True)
    assert sess is not None
    assert sess.has_castgc("direct")
    assert sess.has_webvpn_ticket()
    assert all("example.com" not in c.domain for c in sess.direct)
    assert all("iclass.buaa.edu.cn" not in c.domain for c in sess.direct)

    # Without VPN ticket when require_webvpn=True -> None
    assert extract_buaa_cookies([raw_cookies[0]], require_webvpn=True) is None
    assert extract_buaa_cookies([raw_cookies[0]], require_webvpn=False) is not None

    # Leading-dot .d.buaa.edu.cn and wengine_vpn_ticket* variant are recognized
    dot_cookies = [
        {"name": "CASTGC", "value": "TGT-DOT", "domain": ".sso.buaa.edu.cn", "httpOnly": True},
        {"name": "wengine_vpn_ticket", "value": "VPN-ALT", "domain": ".d.buaa.edu.cn", "httpOnly": True},
    ]
    sess_dot = extract_buaa_cookies(dot_cookies, require_webvpn=True)
    assert sess_dot is not None
    assert sess_dot.has_castgc("direct")
    assert sess_dot.has_webvpn_ticket()


def test_websocket_broken_pipe_and_reset_raise_ws_closed_error() -> None:
    from buaa_cli.auth import LoopbackWebSocket, WebSocketClosedError, WSFrameReader

    class _BrokenSendSock:
        def sendall(self, _data: bytes) -> None:
            raise BrokenPipeError(32, "Broken pipe")

        def close(self) -> None:
            pass

    ws = LoopbackWebSocket("ws://127.0.0.1:9222/devtools/browser/test")
    ws._sock = _BrokenSendSock()
    with pytest.raises(WebSocketClosedError):
        ws.send_text('{"id":1,"method":"Storage.getCookies"}')

    class _ResetRecvSock:
        def recv(self, _n: int) -> bytes:
            raise ConnectionResetError(54, "Connection reset by peer")

    reader = WSFrameReader(_ResetRecvSock())
    with pytest.raises(WebSocketClosedError):
        reader.read_exact(2)


def test_fetch_cdp_cookies_only_falls_back_on_protocol_error() -> None:
    from buaa_cli.auth import CDPError, WebSocketClosedError, _fetch_cdp_cookies

    calls: list[str] = []

    class _FallbackCDP:
        def call(self, method: str, params: dict | None = None) -> dict:
            calls.append(method)
            if method == "Storage.getCookies":
                raise CDPError("method not found")
            return {"cookies": [{"name": "CASTGC", "value": "TGT-OK", "domain": "sso.buaa.edu.cn"}]}

    res = _fetch_cdp_cookies(_FallbackCDP())  # type: ignore[arg-type]
    assert calls == ["Storage.getCookies", "Network.getAllCookies"]
    assert len(res) == 1

    calls2: list[str] = []

    class _DeadSocketCDP:
        def call(self, method: str, params: dict | None = None) -> dict:
            calls2.append(method)
            raise WebSocketClosedError("broken pipe")

    with pytest.raises(WebSocketClosedError):
        _fetch_cdp_cookies(_DeadSocketCDP())  # type: ignore[arg-type]
    # Must NOT retry on a dead socket
    assert calls2 == ["Storage.getCookies"]


def test_browser_cdp_login_prefers_browser_ws_reconnects_and_masks_progress(
    tmp_store: ConfigStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from buaa_cli import auth as auth_mod

    launched_args: list[list[str]] = []

    class _FakeProc:
        def __init__(self) -> None:
            self._rc: int | None = None

        def poll(self) -> int | None:
            return self._rc

        def terminate(self) -> None:
            self._rc = 0

        def wait(self, timeout: float | None = None) -> int:
            self._rc = 0
            return 0

        def kill(self) -> None:
            self._rc = -9

    def _fake_popen(args: list[str], **_kw: object) -> _FakeProc:
        launched_args.append(args)
        return _FakeProc()

    connected_urls: list[str] = []

    class _FakeWS:
        def __init__(self, url: str, *, timeout: float = 10.0) -> None:
            self.url = url
            self.closed = False

        def connect(self) -> None:
            connected_urls.append(self.url)

        def close(self) -> None:
            self.closed = True

    cookie_stages: list[object] = [
        # Poll 1: initial page on SSO, no cookies yet
        [],
        # Poll 2: transient disconnect during navigation -> triggers reconnect
        auth_mod.WebSocketClosedError("navigation reset"),
        # Poll 3 (after reconnect): CASTGC arrives first
        [{"name": "CASTGC", "value": "TGT-SUPER-SECRET", "domain": "sso.buaa.edu.cn", "httpOnly": True}],
        # Poll 4: redirected to d.buaa.edu.cn and WebVPN ticket issued
        [
            {"name": "CASTGC", "value": "TGT-SUPER-SECRET", "domain": "sso.buaa.edu.cn", "httpOnly": True},
            {"name": "wengine_vpn_ticketd_buaa_edu_cn", "value": "VPN-SUPER-SECRET", "domain": ".d.buaa.edu.cn", "httpOnly": True},
        ],
    ]
    stage_idx = {"i": 0}

    def _fake_fetch(_cdp: object) -> list[dict]:
        idx = min(stage_idx["i"], len(cookie_stages) - 1)
        stage_idx["i"] += 1
        item = cookie_stages[idx]
        if isinstance(item, Exception):
            raise item
        return item  # type: ignore[return-value]

    monkeypatch.setattr(auth_mod, "detect_browser", lambda _b=None: "/fake/chrome")
    monkeypatch.setattr(auth_mod, "_allocate_port", lambda: 19222)
    monkeypatch.setattr(auth_mod.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(auth_mod, "_get_browser_ws_url", lambda _p: "ws://127.0.0.1:19222/devtools/browser/abc")
    monkeypatch.setattr(
        auth_mod,
        "_list_page_targets",
        lambda _p: [{"type": "page", "url": "https://d.buaa.edu.cn/", "webSocketDebuggerUrl": "ws://127.0.0.1:19222/devtools/page/1"}],
    )
    monkeypatch.setattr(auth_mod, "LoopbackWebSocket", _FakeWS)
    monkeypatch.setattr(auth_mod, "_fetch_cdp_cookies", _fake_fetch)

    messages: list[str] = []
    res = auth_mod.browser_cdp_login(
        store=tmp_store,
        profile_dir=tmp_path / "profile",
        direct_only=False,
        timeout=10.0,
        poll_interval=0.01,
        progress=messages.append,
    )
    assert res["authenticated"] is True
    assert res["has_castgc"] is True
    assert res["has_webvpn_ticket"] is True
    # Started at SSO with WebVPN service URL, not d.buaa.edu.cn/login
    assert launched_args[0][-1] == auth_mod.SSO_WEBVPN_LOGIN_URL
    # Connected to browser-level WS and reconnected once after transient disconnect
    assert connected_urls == [
        "ws://127.0.0.1:19222/devtools/browser/abc",
        "ws://127.0.0.1:19222/devtools/browser/abc",
    ]
    # Progress messages must never leak secrets
    joined_progress = "\n".join(messages)
    assert "TGT-SUPER-SECRET" not in joined_progress
    assert "VPN-SUPER-SECRET" not in joined_progress
    assert "CASTGC" in joined_progress


def test_browser_cdp_login_graceful_window_close_and_save_on_exit(
    tmp_store: ConfigStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from buaa_cli import auth as auth_mod
    from buaa_cli.errors import BrowserLoginError

    class _AliveProc:
        def __init__(self) -> None:
            self._rc: int | None = None

        def poll(self) -> int | None:
            return self._rc

        def terminate(self) -> None:
            self._rc = 0

        def wait(self, timeout: float | None = None) -> int:
            self._rc = 0
            return 0

        def kill(self) -> None:
            self._rc = -9

    class _FakeWS:
        def __init__(self, url: str, *, timeout: float = 10.0) -> None:
            self.url = url

        def connect(self) -> None:
            pass

        def close(self) -> None:
            pass

    # Scenario 1: macOS window closed before login completes (proc alive, page targets become empty)
    page_calls = {"n": 0}

    def _pages_then_closed(_p: int) -> list[dict]:
        page_calls["n"] += 1
        if page_calls["n"] <= 2:
            return [{"type": "page", "url": "https://sso.buaa.edu.cn/login"}]
        return []

    monkeypatch.setattr(auth_mod, "detect_browser", lambda _b=None: "/fake/chrome")
    monkeypatch.setattr(auth_mod, "_allocate_port", lambda: 19223)
    monkeypatch.setattr(auth_mod.subprocess, "Popen", lambda *a, **kw: _AliveProc())
    monkeypatch.setattr(auth_mod, "_get_browser_ws_url", lambda _p: "ws://127.0.0.1:19223/devtools/browser/xyz")
    monkeypatch.setattr(auth_mod, "_list_page_targets", _pages_then_closed)
    monkeypatch.setattr(auth_mod, "LoopbackWebSocket", _FakeWS)
    monkeypatch.setattr(auth_mod, "_fetch_cdp_cookies", lambda _cdp: [])

    with pytest.raises(BrowserLoginError) as exc_info:
        auth_mod.browser_cdp_login(
            store=tmp_store,
            profile_dir=tmp_path / "p1",
            timeout=5.0,
            poll_interval=0.01,
        )
    assert "窗口已关闭" in str(exc_info.value)

    # Scenario 2: CASTGC captured, then user closes browser before WebVPN finishes -> still saves session
    calls2 = {"n": 0}

    def _pages_then_closed_2(_p: int) -> list[dict]:
        calls2["n"] += 1
        if calls2["n"] <= 2:
            return [{"type": "page", "url": "https://sso.buaa.edu.cn/login"}]
        return []

    monkeypatch.setattr(auth_mod, "_list_page_targets", _pages_then_closed_2)
    monkeypatch.setattr(
        auth_mod,
        "_fetch_cdp_cookies",
        lambda _cdp: [{"name": "CASTGC", "value": "TGT-SAVED-ON-CLOSE", "domain": "sso.buaa.edu.cn", "httpOnly": True}],
    )
    monkeypatch.setattr(auth_mod, "_activate_webvpn_with_castgc", lambda _s, _sess: False)

    res2 = auth_mod.browser_cdp_login(
        store=tmp_store,
        profile_dir=tmp_path / "p2",
        timeout=5.0,
        poll_interval=0.01,
    )
    assert res2["authenticated"] is True
    assert res2["has_castgc"] is True
    assert tmp_store.load_session().has_castgc() is True


def test_windows_browser_detection_and_ntfs_permission_safety(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from buaa_cli import auth as auth_mod
    from buaa_cli import config as cfg_mod

    # 1. Windows browser auto-detection via PROGRAMFILES / LOCALAPPDATA
    fake_pf = tmp_path / "ProgramFiles"
    edge_exe = fake_pf / "Microsoft" / "Edge" / "Application" / "msedge.exe"
    edge_exe.parent.mkdir(parents=True, exist_ok=True)
    edge_exe.write_bytes(b"MZ")

    monkeypatch.setattr(auth_mod.sys, "platform", "win32")
    monkeypatch.setenv("PROGRAMFILES", str(fake_pf))
    monkeypatch.setenv("PROGRAMFILES(X86)", "")
    monkeypatch.setenv("LOCALAPPDATA", "")
    assert auth_mod.detect_browser() == str(edge_exe)

    # 2. Windows NTFS mode skips os.fchmod / os.chmod and reports ok=True in check_permissions
    monkeypatch.setattr(cfg_mod, "_is_posix_perm_platform", lambda: False)
    store = cfg_mod.ConfigStore(tmp_path / "win-cfg")
    store.save_config({"version": 1, "campus": "shahe"})
    checks = store.check_permissions()
    assert checks and all(c["ok"] is True for c in checks)
    assert any(c["actual"] == "ntfs-acl" for c in checks)
