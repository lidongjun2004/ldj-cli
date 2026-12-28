"""Client: read-only GET, request headers and Zhihu error-code mapping."""

from __future__ import annotations

import urllib.error

import pytest
from conftest import make_opener

from zhihu_cli.client import (
    ALLOWED_METHODS,
    READ_METHODS,
    WRITE_METHODS,
    ZhihuClient,
    build_url,
    classify_error,
)
from zhihu_cli.config import Credentials
from zhihu_cli.errors import (
    ApiError,
    AuthExpiredError,
    AuthRequiredError,
    InvalidArgumentError,
    NetworkError,
    NotFoundError,
    RiskControlError,
)


def _headers(request) -> dict[str, str]:
    return {key.lower(): value for key, value in request.headers.items()}


def test_allowed_methods_are_scoped():
    assert READ_METHODS == frozenset({"GET"})
    assert WRITE_METHODS == frozenset({"POST", "DELETE"})
    assert ALLOWED_METHODS == frozenset({"GET", "POST", "DELETE"})


def test_get_json_sends_standard_headers():
    opener, requests = make_opener(payload={"data": []})
    client = ZhihuClient(opener=opener)

    assert client.get_json("https://www.zhihu.com/api/v3/moments") == {"data": []}

    request = requests[0]
    assert request.get_method() == "GET"
    assert request.data is None
    headers = _headers(request)
    assert headers["x-requested-with"] == "fetch"
    assert headers["x-zse-93"] == "101_3_3.0"
    assert headers["x-api-version"] == "3.0.91"
    assert headers["referer"] == "https://www.zhihu.com/"
    assert headers["user-agent"].startswith("zhihu-cli/")
    assert "cookie" not in headers


def test_cookie_is_sent_when_configured():
    opener, requests = make_opener(payload={})
    client = ZhihuClient(Credentials(z_c0="fake-z-c0", d_c0="fake-d-c0"), opener=opener)

    client.fetch_feed()

    assert _headers(requests[0])["cookie"] == "z_c0=fake-z-c0; d_c0=fake-d-c0"
    assert client.authenticated is True


def test_app_api_request_has_no_referer():
    opener, requests = make_opener(payload={})
    ZhihuClient(opener=opener).fetch_hot(limit=5)

    request = requests[0]
    assert "referer" not in _headers(request)
    assert request.full_url.startswith("https://api.zhihu.com/topstory/hot-lists/total")
    assert "limit=5" in request.full_url


def test_unauthenticated_401_maps_to_auth_required():
    payload = {"error": {"code": 101, "name": "AuthenticationError", "message": "身份未经过验证"}}
    opener, _ = make_opener(status=401, payload=payload)

    with pytest.raises(AuthRequiredError) as excinfo:
        ZhihuClient(opener=opener).fetch_feed()

    assert excinfo.value.code == "AUTH_REQUIRED"
    assert excinfo.value.exit_code == 3


def test_rejected_cookie_maps_to_auth_expired():
    payload = {"error": {"code": 101, "message": "身份未经过验证"}}
    opener, _ = make_opener(status=401, payload=payload)

    with pytest.raises(AuthExpiredError) as excinfo:
        ZhihuClient(Credentials(z_c0="fake-z-c0"), opener=opener).fetch_feed()

    assert excinfo.value.code == "AUTH_EXPIRED"
    assert excinfo.value.exit_code == 3


@pytest.mark.parametrize("code", [10003, 40362])
def test_risk_codes_map_to_risk_control(code):
    opener, _ = make_opener(status=403, payload={"error": {"code": code, "message": "被拦截"}})

    with pytest.raises(RiskControlError) as excinfo:
        ZhihuClient(opener=opener).fetch_answer(1)

    assert excinfo.value.code == "RISK_CONTROL"
    assert excinfo.value.exit_code == 4


def test_unhuman_redirect_maps_to_risk_control():
    payload = {
        "error": {
            "code": 40353,
            "need_login": True,
            "message": "请您登录后查看更多专业优质内容。",
            "redirect": "https://www.zhihu.com/account/unhuman?type=U4E3Z1&next=%2Fsignin",
        }
    }
    opener, _ = make_opener(status=403, payload=payload)

    with pytest.raises(RiskControlError):
        ZhihuClient(opener=opener).fetch_search("python")


def test_rate_limit_maps_to_risk_control():
    opener, _ = make_opener(status=429, payload={})
    with pytest.raises(RiskControlError):
        ZhihuClient(opener=opener).fetch_hot()


def test_need_login_without_unhuman_maps_to_auth():
    payload = {"error": {"code": 40353, "need_login": True, "message": "请登录"}}
    opener, _ = make_opener(status=403, payload=payload)
    with pytest.raises(AuthRequiredError):
        ZhihuClient(opener=opener).fetch_question(1)


def test_404_maps_to_not_found():
    opener, _ = make_opener(status=404, payload={"error": {"code": 404, "message": "not found"}})
    with pytest.raises(NotFoundError):
        ZhihuClient(opener=opener).fetch_article(1)


def test_400_maps_to_invalid_argument():
    opener, _ = make_opener(status=400, payload={"error": {"code": 10001, "message": "参数错误"}})
    with pytest.raises(InvalidArgumentError):
        ZhihuClient(opener=opener).fetch_question(1)


def test_unknown_403_maps_to_api_error():
    opener, _ = make_opener(status=403, payload={"error": {"code": 99999, "message": "未知"}})
    with pytest.raises(ApiError):
        ZhihuClient(opener=opener).fetch_question(1)


def test_server_error_maps_to_api_error():
    opener, _ = make_opener(status=500, payload={"error": {"message": "boom"}})
    with pytest.raises(ApiError):
        ZhihuClient(opener=opener).fetch_hot()


def test_error_body_with_http_200_is_mapped():
    opener, _ = make_opener(status=200, payload={"error": {"code": 101, "message": "身份未经过验证"}})
    with pytest.raises(AuthRequiredError):
        ZhihuClient(opener=opener).fetch_feed()


def test_success_payload_with_code_zero_is_not_an_error():
    opener, _ = make_opener(status=200, payload={"data": [], "code": 0})
    assert ZhihuClient(opener=opener).fetch_hot() == {"data": [], "code": 0}


def test_network_failure_maps_to_network_error():
    opener, _ = make_opener(error=urllib.error.URLError("dns failure"))
    with pytest.raises(NetworkError):
        ZhihuClient(opener=opener).fetch_hot()


def test_timeout_maps_to_network_error():
    opener, _ = make_opener(error=TimeoutError("timed out"))
    with pytest.raises(NetworkError):
        ZhihuClient(opener=opener).fetch_hot()


def test_html_unhuman_page_maps_to_risk_control():
    opener, _ = make_opener(
        status=200, body=b"<html>/account/unhuman</html>", content_type="text/html"
    )
    with pytest.raises(RiskControlError):
        ZhihuClient(opener=opener).fetch_hot()


def test_html_login_page_maps_to_auth_required():
    opener, _ = make_opener(
        status=200,
        body=b"<html>please login</html>",
        url="https://www.zhihu.com/signin",
        content_type="text/html",
    )
    with pytest.raises(AuthRequiredError):
        ZhihuClient(opener=opener).fetch_hot()


def test_unparsable_json_maps_to_api_error():
    opener, _ = make_opener(status=200, body=b"not json")
    with pytest.raises(ApiError):
        ZhihuClient(opener=opener).fetch_hot()


def test_empty_body_maps_to_api_error():
    opener, _ = make_opener(status=200, body=b"")
    with pytest.raises(ApiError):
        ZhihuClient(opener=opener).fetch_hot()


def test_rejects_non_https_and_foreign_hosts():
    opener, requests = make_opener(payload={})
    client = ZhihuClient(opener=opener)

    with pytest.raises(ApiError):
        client.get_json("http://www.zhihu.com/api/v3/moments")
    with pytest.raises(ApiError):
        client.get_json("https://example.com/api")
    assert requests == []


def test_rejects_redirect_to_foreign_host():
    opener, _ = make_opener(payload={}, url="https://evil.example/api")
    with pytest.raises(ApiError):
        ZhihuClient(opener=opener).fetch_hot()


def test_build_url_skips_none_and_encodes():
    assert build_url("https://www.zhihu.com/a", {"q": "知乎", "x": None}) == (
        "https://www.zhihu.com/a?q=%E7%9F%A5%E4%B9%8E"
    )
    assert build_url("https://www.zhihu.com/a") == "https://www.zhihu.com/a"
    assert build_url("https://www.zhihu.com/a?b=1", {"c": 2}) == "https://www.zhihu.com/a?b=1&c=2"


def test_endpoint_urls_and_params():
    opener, requests = make_opener(payload={})
    client = ZhihuClient(opener=opener)

    client.fetch_search("python", search_type="answer", limit=5, offset=10)
    client.fetch_question_answers(1001, limit=3, sort_by="updated")
    client.fetch_answer(4004)
    client.fetch_article(6006)
    client.fetch_collection_items(7007, limit=2)
    client.fetch_my_collections(limit=2)

    urls = [request.full_url for request in requests]
    assert "t=answer" in urls[0]
    assert "q=python" in urls[0]
    assert "offset=10" in urls[0]
    assert "/api/v4/questions/1001/answers" in urls[1]
    assert "sort_by=updated" in urls[1]
    assert "/api/v4/answers/4004" in urls[2]
    assert "/api/v4/articles/6006" in urls[3]
    assert "/api/v4/collections/7007/items" in urls[4]
    assert "/api/v4/people/self/collections" in urls[5]


def test_classify_error_prefers_unhuman_over_need_login():
    error = classify_error(
        status=403,
        payload={
            "error": {
                "code": 40353,
                "need_login": True,
                "redirect": "https://www.zhihu.com/account/unhuman",
            }
        },
        authenticated=True,
    )
    assert isinstance(error, RiskControlError)
