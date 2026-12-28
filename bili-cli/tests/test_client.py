"""Client tests: read-only guard, error mapping, fingerprint and WBI signing."""

from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.parse
from typing import Any

import pytest

from bili_cli.client import BiliClient, ensure_read_only
from bili_cli.config import Credentials
from bili_cli.errors import (
    ApiError,
    AuthRequiredError,
    BiliCLIError,
    InvalidArgumentError,
    NetworkError,
    NotFoundError,
    RiskControlError,
)
from bili_cli.parsers import parse_nav


class FakeTransport:
    """Answer requests from a substring routing table and record every request."""

    def __init__(self, routes: dict[str, tuple[int, Any]]) -> None:
        self.routes = routes
        self.requests: list[Any] = []

    def __call__(self, request: Any, timeout: float) -> tuple[int, bytes]:
        self.requests.append(request)
        for needle, (status, body) in self.routes.items():
            if needle not in request.full_url:
                continue
            if isinstance(body, BaseException):
                raise body
            if isinstance(body, (dict, list)):
                return status, json.dumps(body, ensure_ascii=False).encode()
            if isinstance(body, str):
                return status, body.encode()
            return status, body
        return 404, b'{"code": -404, "message": "not routed"}'

    def urls(self) -> list[str]:
        return [request.full_url for request in self.requests]

    def cookies(self) -> list[str]:
        return [request.get_header("Cookie") or "" for request in self.requests]


def _anonymous_client(transport: FakeTransport) -> BiliClient:
    return BiliClient(transport=transport)


def _routes(payloads: dict[str, Any], **extra: tuple[int, Any]) -> dict[str, tuple[int, Any]]:
    routes: dict[str, tuple[int, Any]] = {
        "/x/frontend/finger/spi": (200, payloads["spi"]),
        "/x/web-interface/nav": (200, payloads["nav_anon"]),
        "/x/web-interface/popular": (200, payloads["popular"]),
    }
    routes.update(extra)
    return routes


def test_fingerprint_is_fetched_once_and_sent_as_cookie(payloads):
    transport = FakeTransport(_routes(payloads))
    client = _anonymous_client(transport)
    client.popular(page_size=2)
    client.popular(page_size=2)

    assert sum(1 for url in transport.urls() if "finger/spi" in url) == 1
    with_buvid = [cookie for cookie in transport.cookies() if "buvid3" in cookie]
    assert with_buvid
    assert all("buvid3=buvid3-from-spi" in cookie for cookie in with_buvid)
    assert all("buvid4=buvid4-from-spi" in cookie for cookie in with_buvid)


def test_every_request_is_a_get(payloads):
    transport = FakeTransport(_routes(payloads, **{"/x/v2/reply": (200, payloads["reply"])}))
    client = _anonymous_client(transport)
    client.popular(page_size=1)
    client.reply(2, page_size=1)

    assert transport.requests
    assert {request.get_method() for request in transport.requests} == {"GET"}


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "post", ""])
def test_ensure_read_only_rejects_everything_but_get(method):
    with pytest.raises(BiliCLIError) as excinfo:
        ensure_read_only(method)
    assert excinfo.value.code == "READ_ONLY_VIOLATION"


def test_ensure_read_only_accepts_get():
    assert ensure_read_only("get") == "GET"


def test_client_refuses_to_send_write_requests(payloads):
    transport = FakeTransport(_routes(payloads))
    client = _anonymous_client(transport)
    with pytest.raises(BiliCLIError):
        client._send("https://api.bilibili.com/x/web-interface/popular", method="POST")
    assert transport.requests == []


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (-101, AuthRequiredError),
        (-352, RiskControlError),
        (-412, RiskControlError),
        (-799, RiskControlError),
        (-404, NotFoundError),
        (-400, InvalidArgumentError),
        (-500, ApiError),
    ],
)
def test_business_codes_map_to_typed_errors(code, expected):
    transport = FakeTransport({"/x/web-interface/popular": (200, {"code": code, "message": "boom"})})
    client = BiliClient(
        Credentials(buvid3="cfg-b3", buvid4="cfg-b4"), transport=transport
    )
    with pytest.raises(expected) as excinfo:
        client.popular(page_size=1)
    assert str(code) in str(excinfo.value)


def test_http_412_with_json_body_maps_to_risk_control():
    transport = FakeTransport(
        {"/x/web-interface/popular": (412, {"code": -412, "message": "request was banned"})}
    )
    client = BiliClient(Credentials(buvid3="cfg-b3", buvid4="cfg-b4"), transport=transport)
    with pytest.raises(RiskControlError):
        client.popular(page_size=1)


def test_http_412_with_html_body_maps_to_risk_control():
    transport = FakeTransport({"/x/web-interface/popular": (412, "<html>412</html>")})
    client = BiliClient(Credentials(buvid3="cfg-b3", buvid4="cfg-b4"), transport=transport)
    with pytest.raises(RiskControlError):
        client.popular(page_size=1)


def test_non_json_body_maps_to_api_error():
    transport = FakeTransport({"/x/web-interface/popular": (200, "not json")})
    client = BiliClient(Credentials(buvid3="cfg-b3", buvid4="cfg-b4"), transport=transport)
    with pytest.raises(ApiError):
        client.popular(page_size=1)


def test_transport_failure_maps_to_network_error():
    transport = FakeTransport(
        {"/x/web-interface/popular": (200, urllib.error.URLError("connection refused"))}
    )
    client = BiliClient(Credentials(buvid3="cfg-b3", buvid4="cfg-b4"), transport=transport)
    with pytest.raises(NetworkError):
        client.popular(page_size=1)


def test_signed_request_carries_wts_and_wrid(payloads, wbi_keys):
    transport = FakeTransport(
        {
            "/x/frontend/finger/spi": (200, payloads["spi"]),
            "/x/web-interface/nav": (200, payloads["nav_anon"]),
            "/x/web-interface/wbi/search/type": (200, payloads["search_video"]),
        }
    )
    client = _anonymous_client(transport)
    client.search("Python", page_size=2)

    url = next(item for item in transport.urls() if "search/type" in item)
    query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    assert query["keyword"] == ["Python"]
    assert query["page_size"] == ["2"]
    assert query["search_type"] == ["video"]
    assert "wts" in query

    signed = {key: value[0] for key, value in query.items() if key != "w_rid"}
    canonical = urllib.parse.urlencode(sorted(signed.items()))
    expected = hashlib.md5((canonical + wbi_keys["mixin"]).encode()).hexdigest()
    assert query["w_rid"] == [expected]


def test_nav_tolerates_the_anonymous_code(payloads):
    transport = FakeTransport(
        {
            "/x/frontend/finger/spi": (200, payloads["spi"]),
            "/x/web-interface/nav": (200, payloads["nav_anon"]),
        }
    )
    client = _anonymous_client(transport)
    payload = client.nav()
    assert payload["code"] == -101
    assert parse_nav(payload)["is_login"] is False


def test_login_cookies_are_sent_and_fingerprint_is_skipped(payloads):
    transport = FakeTransport({"/x/web-interface/popular": (200, payloads["popular"])})
    creds = Credentials(
        sessdata="test-sessdata", bili_jct="test-jct", buvid3="cfg-b3", buvid4="cfg-b4"
    )
    client = BiliClient(creds, transport=transport)
    client.popular(page_size=1)

    assert not any("finger/spi" in url for url in transport.urls())
    cookie = transport.cookies()[0]
    assert "SESSDATA=test-sessdata" in cookie
    assert "bili_jct=test-jct" in cookie
    assert "buvid3=cfg-b3" in cookie


def test_fingerprint_failure_degrades_to_a_warning(payloads):
    transport = FakeTransport(
        {
            "/x/frontend/finger/spi": (200, {"code": -500, "message": "boom"}),
            "/x/web-interface/popular": (200, payloads["popular"]),
        }
    )
    client = _anonymous_client(transport)
    payload = client.popular(page_size=1)

    assert payload["code"] == 0
    assert any("匿名指纹" in warning for warning in client.warnings)
