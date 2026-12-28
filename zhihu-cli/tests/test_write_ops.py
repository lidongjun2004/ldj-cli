"""Lightweight writes (Cookie + x-xsrftoken), safety guards, and rate limiting.

Every request is offline against synthetic stubs. No real Zhihu endpoint is contacted.
"""

from __future__ import annotations

import json
import stat
from typing import Any

import pytest
from conftest import make_opener

from zhihu_cli.client import (
    WriteRequestSpec,
    ZhihuClient,
    build_collect_add_request,
    build_collect_remove_request,
    build_follow_request,
    build_thank_request,
    build_vote_request,
)
from zhihu_cli.config import ConfigStore, Credentials
from zhihu_cli.errors import (
    ApiError,
    AuthRequiredError,
    InvalidArgumentError,
    RateLimitError,
    RiskControlError,
)
from zhihu_cli.parsers import (
    extract_collect_target,
    extract_comment_target,
    extract_url_token,
)
from zhihu_cli.ratelimit import WriteRateLimiter


def _payload(text: str) -> dict[str, Any]:
    return json.loads(text)


def _headers(request: Any) -> dict[str, str]:
    return {key.lower(): value for key, value in request.headers.items()}


def _save_full_creds(config_dir) -> None:
    ConfigStore(config_dir).save(
        z_c0="fake-z-c0",
        d_c0="fake-d-c0",
        cookie_extra="_xsrf=fake-xsrf; SESSIONID=fake-sess",
    )


# --- config xsrf & parser helpers ------------------------------------------


def test_credentials_xsrf_token_and_masking(tmp_path, monkeypatch):
    creds = Credentials(z_c0="fake-z", d_c0="fake-d", cookie_extra="_xsrf=fake-xsrf; q_c1=abc")
    assert creds.xsrf_token == "fake-xsrf"
    assert creds.all_cookies() == {"z_c0": "fake-z", "d_c0": "fake-d", "_xsrf": "fake-xsrf", "q_c1": "abc"}

    masked = creds.masked()
    assert masked["xsrf_token"] == {"present": True, "length": len("fake-xsrf")}
    assert "fake-xsrf" not in json.dumps(masked)

    # Also accepts x-xsrftoken key or ZHIHU_CLI_XSRF env var
    alt = Credentials(z_c0="fake-z", cookie_extra="x-xsrftoken=alt-xsrf")
    assert alt.xsrf_token == "alt-xsrf"

    monkeypatch.setenv("ZHIHU_CLI_XSRF", "env-xsrf")
    store = ConfigStore(tmp_path / "cfg")
    store.save(z_c0="fake-z")
    loaded = store.load()
    assert loaded.xsrf_token == "env-xsrf"
    assert loaded.source == "env"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("example-user", "example-user"),
        ("user_01", "user_01"),
        ("https://www.zhihu.com/people/example-user", "example-user"),
        ("https://www.zhihu.com/people/example-user/answers", "example-user"),
        ("https://www.zhihu.com/org/zhihu-official", "zhihu-official"),
    ],
)
def test_extract_url_token(raw, expected):
    assert extract_url_token(raw) == expected


@pytest.mark.parametrize("bad", ["", "  ", "../admin", "a/b", "https://www.zhihu.com/question/123"])
def test_extract_url_token_rejects_bad_input(bad):
    with pytest.raises(InvalidArgumentError):
        extract_url_token(bad)


def test_extract_collect_and_comment_targets():
    assert extract_collect_target("4004") == ("answer", 4004)
    assert extract_collect_target("6006", "article") == ("article", 6006)
    assert extract_collect_target("https://www.zhihu.com/question/1/answer/4004") == ("answer", 4004)
    assert extract_collect_target("https://zhuanlan.zhihu.com/p/6006") == ("article", 6006)
    with pytest.raises(InvalidArgumentError):
        extract_collect_target("https://zhuanlan.zhihu.com/p/6006", "answer")

    assert extract_comment_target("answer", "https://www.zhihu.com/answer/4004") == ("answer", 4004)
    assert extract_comment_target("article", "6006") == ("article", 6006)
    with pytest.raises(InvalidArgumentError):
        extract_comment_target("question", "1001")


# --- rate limiter ----------------------------------------------------------


def test_rate_limiter_interval_and_hourly_cap(tmp_path):
    now = [1000.0]
    limiter = WriteRateLimiter(tmp_path / "cfg", clock=lambda: now[0])

    # Inspect does not create state file
    state = limiter.inspect("light")
    assert state["allowed_now"] is True
    assert state["used_last_hour"] == 0
    assert not limiter.state_file.exists()

    # First write succeeds and writes 0600 file
    rec = limiter.check_and_record("light", action="vote_up")
    assert rec["used_last_hour"] == 1
    assert stat.S_IMODE(limiter.state_file.stat().st_mode) == 0o600

    # Too soon (< 3s) -> blocked with exit_code 4
    now[0] += 1.0
    with pytest.raises(RateLimitError) as excinfo:
        limiter.check_and_record("light", action="vote_up")
    assert excinfo.value.exit_code == 4

    # Content tier is independent of light tier
    content_rec = limiter.check_and_record("content", action="comment")
    assert content_rec["used_last_hour"] == 1

    # After interval passes -> allowed
    now[0] += 3.0
    rec2 = limiter.check_and_record("light", action="thank")
    assert rec2["used_last_hour"] == 2

    # Fill up to content hourly cap (10)
    for idx in range(9):
        now[0] += 31.0
        limiter.check_and_record("content", action=f"pin_{idx}")
    now[0] += 31.0
    with pytest.raises(RateLimitError):
        limiter.check_and_record("content", action="pin_overflow")

    # After 1 hour sliding window expires -> allowed again
    now[0] += 3700.0
    assert limiter.inspect("content")["used_last_hour"] == 0
    limiter.check_and_record("content", action="pin_after_window")


def test_rate_limiter_respects_env_interval_override(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHIHU_CLI_MIN_WRITE_INTERVAL", "0")
    now = [2000.0]
    limiter = WriteRateLimiter(tmp_path / "cfg", clock=lambda: now[0])
    limiter.check_and_record("light", action="vote_up")
    limiter.check_and_record("light", action="thank")
    assert limiter.inspect("light")["used_last_hour"] == 2


# --- HTTP lightweight write client -----------------------------------------


def test_client_lightweight_writes_headers_urls_and_bodies():
    creds = Credentials(z_c0="fake-z-c0", d_c0="fake-d-c0", cookie_extra="_xsrf=fake-xsrf")
    opener, requests = make_opener(status=200, payload={"ok": True})
    client = ZhihuClient(creds, opener=opener)

    client.vote_answer(4004, "up")
    client.thank_answer(4004, undo=False)
    client.thank_answer(4004, undo=True)
    client.add_to_collection(7007, 4004, content_type="answer")
    client.remove_from_collection(7007, 6006, content_type="article")
    client.follow_member("example-user")
    client.unfollow_member("example-user")

    assert len(requests) == 7

    # 1) vote up
    assert requests[0].get_method() == "POST"
    assert requests[0].full_url == "https://www.zhihu.com/api/v4/answers/4004/voters"
    assert json.loads(requests[0].data.decode()) == {"type": "up"}
    h0 = _headers(requests[0])
    assert h0["x-xsrftoken"] == "fake-xsrf"
    assert h0["origin"] == "https://www.zhihu.com"
    assert h0["referer"] == "https://www.zhihu.com/answer/4004"
    assert "z_c0=fake-z-c0" in h0["cookie"]
    assert "application/json" in h0["content-type"]

    # 2-3) thank / unthank
    assert requests[1].get_method() == "POST"
    assert requests[1].full_url == "https://www.zhihu.com/api/v4/answers/4004/thankers"
    assert requests[2].get_method() == "DELETE"
    assert requests[2].full_url == "https://www.zhihu.com/api/v4/answers/4004/thankers"

    # 4-5) collect add / remove
    assert requests[3].get_method() == "POST"
    assert requests[3].full_url == "https://www.zhihu.com/api/v4/collections/7007/contents"
    assert json.loads(requests[3].data.decode()) == {"content_id": "4004", "content_type": "answer"}
    assert requests[4].get_method() == "DELETE"
    assert (
        requests[4].full_url
        == "https://www.zhihu.com/api/v4/collections/7007/contents/6006?content_type=article"
    )

    # 6-7) follow / unfollow
    assert requests[5].get_method() == "POST"
    assert requests[5].full_url == "https://www.zhihu.com/api/v4/members/example-user/followers"
    assert requests[6].get_method() == "DELETE"
    assert requests[6].full_url == "https://www.zhihu.com/api/v4/members/example-user/followers"


def test_client_write_accepts_204_empty_body():
    creds = Credentials(z_c0="fake-z", cookie_extra="_xsrf=fake-xsrf")
    opener, _ = make_opener(status=204, body=b"")
    client = ZhihuClient(creds, opener=opener)
    assert client.unfollow_member("example-user") == {}


def test_client_write_requires_z_c0_and_xsrf_before_network():
    opener, requests = make_opener(payload={})

    with pytest.raises(AuthRequiredError):
        ZhihuClient(Credentials(), opener=opener).vote_answer(4004, "up")
    with pytest.raises(AuthRequiredError):
        ZhihuClient(Credentials(z_c0="fake-z"), opener=opener).vote_answer(4004, "up")

    assert requests == []


def test_client_execute_write_rejects_disallowed_method_and_foreign_host():
    creds = Credentials(z_c0="fake-z", cookie_extra="_xsrf=fake-xsrf")
    opener, requests = make_opener(payload={})
    client = ZhihuClient(creds, opener=opener)

    with pytest.raises(ApiError):
        client.execute_write(
            WriteRequestSpec(action="bad", method="PUT", url="https://www.zhihu.com/api/v4/x")
        )
    with pytest.raises(ApiError):
        client.execute_write(
            WriteRequestSpec(action="bad", method="POST", url="https://evil.example/api")
        )
    assert requests == []


def test_client_write_maps_risk_control():
    creds = Credentials(z_c0="fake-z", cookie_extra="_xsrf=fake-xsrf")
    opener, _ = make_opener(status=403, payload={"error": {"code": 40362, "message": "风控拦截"}})
    with pytest.raises(RiskControlError) as excinfo:
        ZhihuClient(creds, opener=opener).follow_member("example-user")
    assert excinfo.value.exit_code == 4


def test_write_request_specs_preview_shapes():
    assert build_vote_request(4004, "neutral").to_preview()["body"] == {"type": "neutral"}
    assert build_thank_request(4004, undo=True).method == "DELETE"
    assert build_collect_add_request(7007, 4004).to_preview()["protocol"] == "http_xsrf"
    assert build_collect_remove_request(7007, 4004).method == "DELETE"
    assert build_follow_request("alice", follow=False).method == "DELETE"


# --- CLI lightweight write commands & safety guards ------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["vote", "4004", "--up"],
        ["thank", "4004"],
        ["collect", "add", "7007", "4004"],
        ["collect", "remove", "7007", "4004"],
        ["follow", "example-user"],
        ["unfollow", "example-user"],
    ],
)
def test_write_commands_require_confirmation_without_dry_run_or_yes(
    install_client, run_cli, isolated_config, argv
):
    _save_full_creds(isolated_config)
    holder = install_client()

    code, out, _ = run_cli(*argv, "--json")
    payload = _payload(out)
    assert code == 1
    assert payload["ok"] is False
    assert payload["error"]["code"] == "CONFIRMATION_REQUIRED"
    assert holder["client"].calls == []
    assert not (isolated_config / "write_rate_limit.json").exists()


@pytest.mark.parametrize(
    ("argv", "expected_cmd", "expected_method"),
    [
        (["vote", "https://www.zhihu.com/question/1/answer/4004", "--up"], "vote", "POST"),
        (["vote", "4004", "--down"], "vote", "POST"),
        (["vote", "4004", "--neutral"], "vote", "POST"),
        (["vote", "4004", "--cancel"], "vote", "POST"),
        (["thank", "4004"], "thank", "POST"),
        (["thank", "4004", "--undo"], "thank", "DELETE"),
        (["collect", "add", "7007", "https://zhuanlan.zhihu.com/p/6006"], "collect add", "POST"),
        (["collect", "remove", "7007", "4004", "--type", "answer"], "collect remove", "DELETE"),
        (["follow", "https://www.zhihu.com/people/example-user"], "follow", "POST"),
        (["unfollow", "example-user"], "unfollow", "DELETE"),
    ],
)
def test_light_write_dry_run_previews_without_side_effects(
    install_client, run_cli, isolated_config, argv, expected_cmd, expected_method
):
    holder = install_client()
    # Dry-run wins even if --yes is also passed
    code, out, err = run_cli(*argv, "--dry-run", "--yes", "--json")

    payload = _payload(out)
    assert code == 0
    assert err == ""
    assert payload["ok"] is True
    assert payload["command"] == expected_cmd
    assert payload["data"]["dry_run"] is True
    assert payload["data"]["executed"] is False
    assert payload["data"]["preview"]["method"] == expected_method
    assert payload["data"]["preview"]["protocol"] == "http_xsrf"
    assert holder["client"].calls == []
    assert not (isolated_config / "write_rate_limit.json").exists()


def test_collect_list_is_read_only_and_needs_no_yes(install_client, run_cli):
    holder = install_client()
    code, out, _ = run_cli("collect", "list", "--json")
    payload = _payload(out)
    assert code == 0
    assert payload["command"] == "collect list"
    assert payload["data"]["collections"][0]["id"] == 7007
    assert holder["client"].calls == [("my_collections", {"limit": 20, "offset": 0})]

    code2, out2, _ = run_cli("collect", "list", "--id", "7007", "--json")
    assert code2 == 0
    assert _payload(out2)["data"]["collection_id"] == 7007


def test_light_write_missing_xsrf_fails_without_burning_rate_limit(
    install_client, run_cli, isolated_config
):
    ConfigStore(isolated_config).save(z_c0="fake-z-c0")
    holder = install_client()

    code, out, _ = run_cli("vote", "4004", "--up", "--yes", "--json")
    payload = _payload(out)
    assert code == 3
    assert payload["error"]["code"] == "AUTH_REQUIRED"
    assert holder["client"].calls == []
    assert not (isolated_config / "write_rate_limit.json").exists()


def test_light_write_executes_with_yes_and_enforces_throttle(
    install_client, run_cli, isolated_config
):
    _save_full_creds(isolated_config)
    holder = install_client()

    code, out, err = run_cli("vote", "4004", "--up", "--yes", "--json")
    payload = _payload(out)
    assert code == 0
    assert err == ""
    assert payload["data"]["executed"] is True
    assert payload["data"]["vote_type"] == "up"
    assert holder["client"].calls == [("vote", {"answer_id": 4004, "vote_type": "up"})]
    assert "fake-z-c0" not in out
    assert "fake-xsrf" not in out

    # Immediate second light write hits local min_interval throttle (3s) with zero calls
    code2, out2, _ = run_cli("follow", "example-user", "--yes", "--json")
    payload2 = _payload(out2)
    assert code2 == 4
    assert payload2["error"]["code"] == "RATE_LIMITED"
    assert holder["client"].calls == []


def test_all_light_write_commands_execute_when_interval_zero(
    install_client, run_cli, isolated_config, monkeypatch
):
    _save_full_creds(isolated_config)
    monkeypatch.setenv("ZHIHU_CLI_MIN_WRITE_INTERVAL", "0")
    holder = install_client()

    cases = [
        (["vote", "4004", "--cancel", "--yes", "--json"], "vote", "vote"),
        (["thank", "4004", "--yes", "--json"], "thank", "thank"),
        (["thank", "4004", "--undo", "--yes", "--json"], "thank", "thank"),
        (["collect", "add", "7007", "4004", "--yes", "--json"], "collect add", "collect_add"),
        (
            ["collect", "remove", "7007", "6006", "--type", "article", "--yes", "--json"],
            "collect remove",
            "collect_remove",
        ),
        (["follow", "example-user", "--yes", "--json"], "follow", "follow"),
        (["unfollow", "example-user", "--yes", "--json"], "unfollow", "unfollow"),
    ]
    seen_calls: list[str] = []
    for argv, expected_cmd, expected_call in cases:
        code, out, err = run_cli(*argv)
        payload = _payload(out)
        assert code == 0
        assert err == ""
        assert payload["command"] == expected_cmd
        assert payload["data"]["executed"] is True
        assert "fake-z-c0" not in out
        assert "fake-xsrf" not in out
        assert [name for name, _ in holder["client"].calls] == [expected_call]
        seen_calls.append(expected_call)

    assert seen_calls == [
        "vote",
        "thank",
        "thank",
        "collect_add",
        "collect_remove",
        "follow",
        "unfollow",
    ]
