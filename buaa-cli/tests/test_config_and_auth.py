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
