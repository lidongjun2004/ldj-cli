"""QR-code login tests: protocol state machine, cookie sources, storage and CLI contract."""

from __future__ import annotations

import json
import stat
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

from bili_cli import qr_login
from bili_cli.config import ConfigStore
from bili_cli.errors import BiliCLIError, QrExpiredError, QrLoginError, QrTimeoutError

QR_KEY = "8a1b2c3d4e5f60718293a4b5c6d7e8f9"
QR_URL = f"https://passport.bilibili.com/h5-app/passport/login/scan?navhide=1&qrcode_key={QR_KEY}&from="
SUCCESS_URL = (
    "https://www.bilibili.com/correspond?SESSDATA=sess%2Cvalue&bili_jct=jct-value"
    "&DedeUserID=123456&buvid3=buvid3-value"
)
NAV_LOGIN = {
    "code": 0,
    "message": "0",
    "data": {"isLogin": True, "mid": 123456, "uname": "测试用户", "level_info": {"current_level": 5}},
}
NAV_ANON = {"code": -101, "message": "账号未登录", "data": {"isLogin": False}}


def _response(payload: Any, *, status: int = 200, headers: tuple = ()) -> qr_login.HttpResponse:
    body = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return qr_login.HttpResponse(status=status, headers=tuple(headers), body=body.encode())


def _generate_payload() -> dict[str, Any]:
    return {"code": 0, "message": "0", "data": {"url": QR_URL, "qrcode_key": QR_KEY}}


def _poll(code: int, message: str = "", url: str = "") -> dict[str, Any]:
    return {"code": 0, "message": "0", "data": {"code": code, "message": message, "url": url}}


class FakeQrTransport:
    """Serve the generate response and a queue of poll responses; record every request."""

    def __init__(self, generate: qr_login.HttpResponse, polls: list[qr_login.HttpResponse]) -> None:
        self.generate = generate
        self.polls = list(polls)
        self.requests: list[Any] = []

    def __call__(self, request: Any, timeout: float) -> qr_login.HttpResponse:
        self.requests.append(request)
        url = request.full_url
        if "qrcode/generate" in url:
            return self.generate
        if "qrcode/poll" in url:
            if not self.polls:
                raise AssertionError("poll called more often than expected")
            return self.polls.pop(0)
        raise AssertionError(f"unexpected url: {url}")

    @property
    def urls(self) -> list[str]:
        return [request.full_url for request in self.requests]


class FakeClock:
    """Monotonic clock that only advances when the code under test sleeps."""

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


class FakeNavClient:
    """Stand-in for BiliClient used by verify_login."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    def nav(self) -> dict[str, Any]:
        return self.payload


def _client(transport: FakeQrTransport) -> qr_login.QrLoginClient:
    return qr_login.QrLoginClient(transport=transport)


# ------------------------------------------------------------------- generate


def test_generate_returns_url_and_key():
    transport = FakeQrTransport(_response(_generate_payload()), [])
    session = _client(transport).generate()

    assert session.url == QR_URL
    assert session.qrcode_key == QR_KEY
    assert len(transport.requests) == 1
    assert transport.requests[0].get_method() == "GET"


@pytest.mark.parametrize(
    "payload",
    [
        {"code": 0, "data": {"url": QR_URL}},
        {"code": 0, "data": {"qrcode_key": QR_KEY}},
        {"code": 0, "data": {}},
    ],
)
def test_generate_requires_both_fields(payload):
    with pytest.raises(QrLoginError):
        _client(FakeQrTransport(_response(payload), [])).generate()


def test_generate_rejects_a_business_error():
    payload = {"code": -3, "message": "请求被拦截"}
    with pytest.raises(QrLoginError) as excinfo:
        _client(FakeQrTransport(_response(payload), [])).generate()
    assert "-3" in str(excinfo.value)


def test_generate_rejects_a_non_json_body():
    with pytest.raises(QrLoginError):
        _client(FakeQrTransport(_response("<html>412</html>", status=412), [])).generate()


# ----------------------------------------------------------------------- poll


def test_poll_sends_the_qrcode_key_and_reads_url_cookies():
    transport = FakeQrTransport(
        _response(_generate_payload()),
        [_response(_poll(0, "成功", SUCCESS_URL))],
    )
    client = _client(transport)
    outcome = client.poll(QR_KEY)

    assert outcome.code == 0
    assert f"qrcode_key={QR_KEY}" in transport.urls[-1]
    assert outcome.cookies == {
        "sessdata": "sess,value",
        "bili_jct": "jct-value",
        "dedeuserid": "123456",
        "buvid3": "buvid3-value",
    }


def test_poll_reads_cookies_from_set_cookie_headers():
    headers = (
        ("Set-Cookie", "SESSDATA=hdr-sess; Path=/; HttpOnly"),
        ("set-cookie", "buvid3=hdr-buvid3; Path=/"),
        ("Set-Cookie", "unrelated=1; Path=/"),
    )
    transport = FakeQrTransport(
        _response(_generate_payload()),
        [_response(_poll(0, "成功", "https://www.bilibili.com/correspond"), headers=headers)],
    )
    outcome = _client(transport).poll(QR_KEY)

    assert outcome.cookies == {"sessdata": "hdr-sess", "buvid3": "hdr-buvid3"}


def test_poll_requires_a_code():
    transport = FakeQrTransport(
        _response(_generate_payload()), [_response({"code": 0, "data": {}})]
    )
    with pytest.raises(QrLoginError):
        _client(transport).poll(QR_KEY)


def test_only_get_requests_reach_whitelisted_hosts():
    transport = FakeQrTransport(
        _response(_generate_payload()),
        [_response(_poll(86101, "未扫码"))],
    )
    client = _client(transport)
    session = client.generate()
    client.poll(session.qrcode_key)

    for request in transport.requests:
        assert request.get_method() == "GET"
        parts = urllib.parse.urlsplit(request.full_url)
        assert parts.scheme == "https"
        assert parts.hostname in qr_login.ALLOWED_HOSTS


@pytest.mark.parametrize(
    "url",
    [
        "http://passport.bilibili.com/x",
        "https://evil.example.com/x",
        "https://passport.bilibili.com.evil.example.com/x",
        "file:///etc/passwd",
    ],
)
def test_non_whitelisted_urls_are_rejected(url):
    with pytest.raises(BiliCLIError) as excinfo:
        qr_login.ensure_allowed_url(url)
    assert excinfo.value.code == "UNSAFE_HOST"


# ----------------------------------------------------------- cookie extraction


def test_set_cookie_wins_over_the_redirect_url():
    headers = (("Set-Cookie", "SESSDATA=from-header; Path=/"),)
    merged = qr_login.extract_cookies(headers, "https://www.bilibili.com/x?SESSDATA=from-url&bili_jct=jct")

    assert merged == {"sessdata": "from-header", "bili_jct": "jct"}


def test_header_cookie_values_are_stored_verbatim():
    found = qr_login.cookies_from_headers((("Set-Cookie", "SESSDATA=a%2Cb%2Cc; Path=/"),))
    assert found == {"sessdata": "a%2Cb%2Cc"}


def test_url_cookie_values_are_decoded_once():
    found = qr_login.cookies_from_url("https://www.bilibili.com/x?SESSDATA=a%2Cb&DedeUserID=42")
    assert found == {"sessdata": "a,b", "dedeuserid": "42"}


def test_unknown_and_empty_cookies_are_ignored():
    headers = (("Set-Cookie", "SESSDATA=; Path=/"), ("Set-Cookie", "other=1"))
    assert qr_login.extract_cookies(headers, "https://www.bilibili.com/x?nope=1") == {}


# -------------------------------------------------------------- state machine


def test_wait_for_login_walks_pending_scanned_then_success():
    transport = FakeQrTransport(
        _response(_generate_payload()),
        [
            _response(_poll(86101, "未扫码")),
            _response(_poll(86101, "未扫码")),
            _response(_poll(86090, "已扫码，未确认")),
            _response(_poll(86090, "已扫码，未确认")),
            _response(_poll(0, "成功", SUCCESS_URL)),
        ],
    )
    client = _client(transport)
    session = client.generate()
    clock = FakeClock()
    seen: list[int] = []

    cookies = qr_login.wait_for_login(
        client,
        session,
        interval=2.0,
        timeout=60.0,
        on_status=seen.append,
        sleep=clock.sleep,
        clock=clock,
    )

    assert seen == [86101, 86090], "a status hint must be emitted once per state change"
    assert clock.slept == [2.0, 2.0, 2.0, 2.0]
    assert cookies["sessdata"] == "sess,value"


def test_wait_for_login_reports_an_expired_code():
    transport = FakeQrTransport(
        _response(_generate_payload()), [_response(_poll(86038, "二维码已失效"))]
    )
    client = _client(transport)
    session = client.generate()

    with pytest.raises(QrExpiredError) as excinfo:
        qr_login.wait_for_login(client, session, sleep=lambda _: None, clock=FakeClock())
    assert excinfo.value.code == "QR_EXPIRED"


def test_wait_for_login_times_out_after_the_deadline():
    transport = FakeQrTransport(
        _response(_generate_payload()), [_response(_poll(86101, "未扫码"))] * 6
    )
    client = _client(transport)
    session = client.generate()
    clock = FakeClock()

    with pytest.raises(QrTimeoutError) as excinfo:
        qr_login.wait_for_login(
            client, session, interval=2.0, timeout=5.0, sleep=clock.sleep, clock=clock
        )

    assert excinfo.value.code == "QR_TIMEOUT"
    assert len(transport.polls) == 2, "four polls fit into a five second window"


def test_wait_for_login_rejects_an_unknown_code():
    transport = FakeQrTransport(
        _response(_generate_payload()), [_response(_poll(-3, "风控"))]
    )
    client = _client(transport)
    session = client.generate()

    with pytest.raises(QrLoginError) as excinfo:
        qr_login.wait_for_login(client, session, sleep=lambda _: None, clock=FakeClock())
    assert "-3" in str(excinfo.value)


def test_wait_for_login_requires_sessdata_on_success():
    transport = FakeQrTransport(
        _response(_generate_payload()),
        [_response(_poll(0, "成功", "https://www.bilibili.com/correspond"))],
    )
    client = _client(transport)
    session = client.generate()

    with pytest.raises(QrLoginError):
        qr_login.wait_for_login(client, session, sleep=lambda _: None, clock=FakeClock())


# ------------------------------------------------------------------ rendering


def test_terminal_qr_is_compact_and_fits_a_normal_terminal():
    text = qr_login.render_terminal_qr(QR_URL)
    lines = text.splitlines()

    assert lines and all(lines)
    assert any("█" in line or "▀" in line or "▄" in line for line in lines)
    assert qr_login.qr_fits(text, 80)
    assert not qr_login.qr_fits(text, 20)


def test_login_page_is_private_inline_and_self_contained():
    page = qr_login.write_login_page(QR_URL)
    try:
        assert stat.S_IMODE(page.stat().st_mode) == 0o600
        html = page.read_text(encoding="utf-8")
        assert "<svg" in html
        assert "src=" not in html
        assert "<img" not in html
        assert "qrserver" not in html
        assert QR_URL in html
    finally:
        page.unlink(missing_ok=True)


def test_login_page_is_removed_when_the_browser_cannot_open():
    opened: list[Path] = []

    def failing_opener(uri: str) -> bool:
        opened.append(Path(urllib.parse.unquote(urllib.parse.urlsplit(uri).path)))
        raise RuntimeError("no browser")

    with pytest.raises(RuntimeError):
        qr_login.open_login_page(QR_URL, opener=failing_opener)

    assert opened and not opened[0].exists()


# --------------------------------------------------------------- verification


def test_verify_login_returns_the_account_summary():
    seen: list[Any] = []

    def factory(credentials: Any) -> FakeNavClient:
        seen.append(credentials)
        return FakeNavClient(NAV_LOGIN)

    nav = qr_login.verify_login({"sessdata": "sess,value"}, client_factory=factory)

    assert nav["is_login"] is True
    assert nav["uname"] == "测试用户"
    assert nav["mid"] == 123456
    assert seen[0].sessdata == "sess,value"


def test_verify_login_rejects_an_anonymous_nav():
    with pytest.raises(QrLoginError):
        qr_login.verify_login({"sessdata": "x"}, client_factory=lambda _: FakeNavClient(NAV_ANON))


# ------------------------------------------------------------------ CLI level


@pytest.fixture
def login_env(monkeypatch):
    """Patch the network, the browser and nav verification for CLI-level tests."""

    def apply(
        polls: list[qr_login.HttpResponse],
        *,
        columns: int = 200,
        nav: dict[str, Any] | None = None,
    ) -> FakeQrTransport:
        transport = FakeQrTransport(_response(_generate_payload()), polls)
        monkeypatch.setattr(qr_login, "default_transport", transport)
        monkeypatch.setattr(qr_login, "terminal_columns", lambda: columns)
        monkeypatch.setattr(qr_login, "verify_login", lambda cookies, **_: nav or {
            "is_login": True,
            "mid": 123456,
            "uname": "测试用户",
            "level": 5,
            "wbi_keys": True,
        })
        monkeypatch.setattr("webbrowser.open", lambda uri: True)
        return transport

    return apply


def test_auth_login_success_writes_a_private_config_and_hides_cookies(login_env, run_cli):
    login_env([_response(_poll(0, "成功", SUCCESS_URL))])

    code, out, err = run_cli(["auth", "login", "--json"])

    assert code == 0
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["command"] == "auth login"
    data = payload["data"]
    assert data["logged_in"] is True
    assert data["uname"] == "测试用户"
    assert data["mid"] == 123456
    assert data["mid_masked"] != "123456"

    path = Path(data["config_path"])
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    stored = json.loads(path.read_text(encoding="utf-8"))["cookies"]
    assert stored["sessdata"] == "sess,value"
    assert stored["bili_jct"] == "jct-value"

    blob = out + err
    assert "sess,value" not in blob
    assert "jct-value" not in blob
    assert "buvid3-value" not in blob
    assert "█" not in out, "the QR code must not pollute stdout in --json mode"
    assert "█" in err


def test_auth_login_no_poll_returns_the_key_without_writing(login_env, run_cli):
    login_env([])

    code, out, _ = run_cli(["auth", "login", "--no-poll", "--json"])

    assert code == 0
    data = json.loads(out)["data"]
    assert data == {"qrcode_key": QR_KEY, "qr_url": QR_URL, "polled": False}
    assert not ConfigStore().exists()


def test_auth_login_prints_the_qr_code_on_stdout_without_json(login_env, run_cli):
    login_env([])
    code, out, _ = run_cli(["auth", "login", "--no-poll"])

    assert code == 0
    assert "█" in out
    assert "扫码" in out


def test_auth_login_open_removes_the_temporary_page(login_env, monkeypatch, run_cli):
    login_env([_response(_poll(0, "成功", SUCCESS_URL))])
    opened: list[str] = []
    monkeypatch.setattr("webbrowser.open", lambda uri: opened.append(uri) or True)

    code, out, _ = run_cli(["auth", "login", "--open", "--json"])

    assert code == 0
    assert len(opened) == 1
    page = Path(urllib.parse.unquote(urllib.parse.urlsplit(opened[0]).path))
    assert not page.exists(), "the temporary HTML page must be deleted in finally"


def test_auth_login_opens_a_page_when_the_terminal_is_too_narrow(login_env, monkeypatch, run_cli):
    login_env([], columns=10)
    opened: list[str] = []
    monkeypatch.setattr("webbrowser.open", lambda uri: opened.append(uri) or True)

    code, out, _ = run_cli(["auth", "login", "--no-poll", "--json"])

    assert code == 0
    assert len(opened) == 1
    assert any("终端宽度不足" in warning for warning in json.loads(out)["warnings"])


def test_auth_login_expired_qr_returns_a_clear_error(login_env, run_cli):
    login_env([_response(_poll(86038, "二维码已失效"))])

    code, out, err = run_cli(["auth", "login", "--json"])

    assert code == 1
    payload = json.loads(out)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "QR_EXPIRED"
    assert "QR_EXPIRED" in err
    assert not ConfigStore().exists()


def test_auth_login_timeout_returns_a_clear_error(login_env, run_cli):
    login_env([_response(_poll(86101, "未扫码"))])

    code, out, _ = run_cli(["auth", "login", "--timeout", "0", "--json"])

    assert code == 1
    assert json.loads(out)["error"]["code"] == "QR_TIMEOUT"
    assert not ConfigStore().exists()


def test_auth_login_keeps_working_when_the_browser_fails(login_env, monkeypatch, run_cli):
    login_env([_response(_poll(0, "成功", SUCCESS_URL))])

    def boom(uri: str) -> bool:
        raise RuntimeError("no browser")

    monkeypatch.setattr("webbrowser.open", boom)

    code, out, _ = run_cli(["auth", "login", "--open", "--json"])

    assert code == 0
    payload = json.loads(out)
    assert payload["data"]["logged_in"] is True
    assert any("无法自动打开浏览器" in warning for warning in payload["warnings"])
