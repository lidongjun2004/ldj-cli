"""Synthetic unit and end-to-end tests for guarded write operations (v0.3.0).

Every credential, tweet id, handle and DevTools server in this file is synthetic.
No test ever contacts x.com or any external network host.
"""

from __future__ import annotations

import json
import os
import shlex
import stat
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeTransport, FakeWriteTransport

import x_cli.browser_login as browser_login
import x_cli.client as client_module
import x_cli.writes as writes
from x_cli import __version__, cli
from x_cli.config import Config, ConfigStore
from x_cli.errors import (
    EXIT_AUTH_REQUIRED,
    EXIT_CONFIRMATION_REQUIRED,
    EXIT_OK,
    EXIT_OPS_UNAVAILABLE,
    EXIT_RATE_LIMITED,
    ApiError,
    AuthError,
    AuthRequiredError,
    ConfigError,
    NotFoundError,
    OpsUnavailableError,
    RateLimitError,
    UsageError,
)
from x_cli.graphql import READ_OPERATIONS, WRITE_OPERATIONS

MOCK_SCRIPT = Path(__file__).with_name("mock_cdp_browser.py")
MOCK_AUTH_TOKEN = "mock-auth-token-value"
MOCK_CT0 = "mock-ct0-value"

ALL_WRITE_QIDS = {
    "UserByScreenName": "qid-user-by-name-01",
    "CreateTweet": "qid-create-tweet-01",
    "FavoriteTweet": "qid-favorite-tweet-01",
    "UnfavoriteTweet": "qid-unfavorite-tweet-01",
    "CreateBookmark": "qid-create-bookmark-01",
    "DeleteBookmark": "qid-delete-bookmark-01",
    "CreateRetweet": "qid-create-retweet-01",
    "DeleteRetweet": "qid-delete-retweet-01",
}


@pytest.fixture
def config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "cfg"
    monkeypatch.setenv("X_CLI_CONFIG_DIR", str(path))
    return path


def _authed_config(fake_bearer: str, **extra: Any) -> Config:
    config = Config(
        auth_token=MOCK_AUTH_TOKEN,
        ct0=MOCK_CT0,
        bearer_token=fake_bearer,
        query_ids=dict(ALL_WRITE_QIDS),
        **extra,
    )
    config.sources["bearer_token"] = "config"
    config.sources["query_ids"] = "config"
    return config


def _run(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = cli.main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _make_mock_browser(tmp_path: Path) -> Path:
    launcher = tmp_path / "mock-browser"
    launcher.write_text(
        "#!/bin/sh\nexec "
        + shlex.quote(sys.executable)
        + " "
        + shlex.quote(str(MOCK_SCRIPT))
        + ' "$@"\n',
        encoding="utf-8",
    )
    launcher.chmod(0o755)
    return launcher


def _assert_no_secrets(text: str, fake_bearer: str = "") -> None:
    for secret in (MOCK_AUTH_TOKEN, MOCK_CT0, fake_bearer):
        if secret:
            assert secret not in text


# -- version & input validation ------------------------------------------
def test_version_is_0_3_0() -> None:
    assert __version__ == "0.3.0"


def test_post_text_validation() -> None:
    assert writes.normalize_post_text("  hello world  ") == "hello world"
    assert writes.normalize_post_text("a" * writes.MAX_TWEET_LENGTH) == "a" * 280
    with pytest.raises(UsageError):
        writes.normalize_post_text("   ")
    with pytest.raises(UsageError):
        writes.normalize_post_text("a" * (writes.MAX_TWEET_LENGTH + 1))
    with pytest.raises(UsageError):
        writes.normalize_post_text("bad\x00text")


def test_build_intent_normalises_urls_and_handles() -> None:
    reply_intent = writes.build_intent(
        "post",
        text="reply text",
        reply_to="https://x.com/example_user/status/1000000000000000010",
    )
    assert reply_intent.reply_to == "1000000000000000010"

    like_intent = writes.build_intent(
        "like", tweet_id="https://x.com/example_user/status/1000000000000000020"
    )
    assert like_intent.tweet_id == "1000000000000000020"

    follow_intent = writes.build_intent("follow", handle="@Example_User")
    assert follow_intent.handle == "Example_User"

    url_unfollow = writes.build_intent("unfollow", handle="https://x.com/example_user")
    assert url_unfollow.handle == "example_user"

    with pytest.raises(UsageError):
        writes.build_intent("post", text="ok", reply_to="not-a-tweet")
    with pytest.raises(UsageError):
        writes.build_intent("like", tweet_id="not-a-tweet")
    with pytest.raises(UsageError):
        writes.build_intent("follow", handle="https://x.com/home")
    with pytest.raises(UsageError):
        writes.normalize_backend("invalid")
    with pytest.raises(UsageError):
        writes.normalize_cdp_port(70000)


# -- transport safety isolation ------------------------------------------
def test_write_transport_enforces_post_https_host_and_csrf_headers(fake_bearer: str) -> None:
    transport = writes.WriteHttpTransport()
    valid_headers = {
        "Authorization": f"Bearer {fake_bearer}",
        "Cookie": f"auth_token={MOCK_AUTH_TOKEN}; ct0={MOCK_CT0}",
        "x-csrf-token": MOCK_CT0,
    }
    with pytest.raises(UsageError):
        transport.request("GET", "https://x.com/i/api/graphql/a/b", headers=valid_headers)
    with pytest.raises(UsageError):
        transport.request("DELETE", "https://x.com/i/api/graphql/a/b", headers=valid_headers)
    with pytest.raises(UsageError):
        transport.request("POST", "http://x.com/i/api/graphql/a/b", headers=valid_headers)
    with pytest.raises(UsageError):
        transport.request("POST", "https://api.fxtwitter.com/status/1", headers=valid_headers)
    with pytest.raises(UsageError):
        transport.request("POST", "https://example.invalid/x", headers=valid_headers)
    with pytest.raises(AuthRequiredError):
        transport.request(
            "POST",
            "https://x.com/i/api/graphql/a/b",
            headers={"Authorization": f"Bearer {fake_bearer}", "Cookie": "auth_token=a; ct0=b"},
        )
    with pytest.raises(AuthRequiredError):
        transport.request(
            "POST",
            "https://x.com/i/api/graphql/a/b",
            headers={"Authorization": f"Bearer {fake_bearer}", "x-csrf-token": MOCK_CT0},
        )
    with pytest.raises(OpsUnavailableError):
        transport.request(
            "POST",
            "https://x.com/i/api/graphql/a/b",
            headers={"Cookie": "auth_token=a; ct0=b", "x-csrf-token": MOCK_CT0},
        )


# -- confirmation guard & --dry-run across all 9 write commands ----------
@pytest.mark.parametrize(
    ("argv", "action"),
    [
        (["post", "--text", "hello world"], "post"),
        (["post", "--text", "reply msg", "--reply-to", "1000000000000000010"], "post"),
        (["like", "1000000000000000010"], "like"),
        (["unlike", "1000000000000000010"], "unlike"),
        (["bookmark", "1000000000000000010"], "bookmark"),
        (["unbookmark", "1000000000000000010"], "unbookmark"),
        (["repost", "1000000000000000010"], "repost"),
        (["unrepost", "1000000000000000010"], "unrepost"),
        (["follow", "@example_user"], "follow"),
        (["unfollow", "https://x.com/example_user"], "unfollow"),
    ],
)
def test_all_write_commands_require_confirmation_or_dry_run(
    argv: list[str],
    action: str,
    config_dir: Path,
    fake_bearer: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Ensure neither HTTP transport nor browser launch can possibly fire.
    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("network/browser must not be touched")

    monkeypatch.setattr(writes, "WriteHttpTransport", _boom)
    monkeypatch.setattr(browser_login, "launch_browser", _boom)

    ConfigStore().save(_authed_config(fake_bearer))

    # 1. Without --yes or --dry-run -> CONFIRMATION_REQUIRED (exit 14).
    code, out, _ = _run([*argv, "--json"], capsys)
    assert code == EXIT_CONFIRMATION_REQUIRED
    err_payload = json.loads(out)
    assert err_payload["ok"] is False
    assert err_payload["error"]["code"] == "CONFIRMATION_REQUIRED"
    assert not ConfigStore().write_state_file.exists()

    # 2. With --dry-run -> OK (exit 0), zero network/disk mutation, zero secrets leaked.
    code, out, err = _run([*argv, "--dry-run", "--json"], capsys)
    assert code == EXIT_OK
    assert err == ""
    _assert_no_secrets(out, fake_bearer)
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["command"] == action
    assert payload["source"] == "dry_run"
    assert payload["data"]["dry_run"] is True
    assert payload["data"]["executed"] is False
    assert payload["data"]["request"]["method"] == "POST"
    assert payload["data"]["guard"]["max_ops_per_invocation"] == 1
    assert not ConfigStore().write_state_file.exists()

    # 3. --dry-run + --yes -> --dry-run wins safely and emits a warning.
    code, out, _ = _run([*argv, "--dry-run", "--yes", "--json"], capsys)
    assert code == EXIT_OK
    both_payload = json.loads(out)
    assert both_payload["data"]["dry_run"] is True
    assert both_payload["data"]["executed"] is False
    assert any("--dry-run takes precedence" in w for w in both_payload.get("warnings", []))


def test_dry_run_works_offline_without_credentials(
    config_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(["post", "--text", "offline preview", "--dry-run", "--json"], capsys)
    assert code == EXIT_OK
    assert err == ""
    payload = json.loads(out)
    assert payload["authenticated"] is False
    assert payload["data"]["dry_run"] is True
    assert payload["data"]["credentials_configured"] is False
    assert payload["data"]["target"]["text"] == "offline preview"
    assert payload["warnings"]

    # Human text mode also renders cleanly.
    code, text_out, text_err = _run(["like", "20", "--dry-run"], capsys)
    assert code == EXIT_OK
    assert text_err == ""
    assert "[DRY-RUN] like" in text_out
    assert "tweet_id 20" in text_out


def test_json_flag_works_before_and_after_write_subcommand(
    config_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code1, out1, _ = _run(["--json", "bookmark", "20", "--dry-run"], capsys)
    code2, out2, _ = _run(["bookmark", "20", "--dry-run", "--json"], capsys)
    assert code1 == EXIT_OK
    assert code2 == EXIT_OK
    assert json.loads(out1)["command"] == "bookmark"
    assert json.loads(out2)["command"] == "bookmark"


# -- WriteLimits & WriteGuard throttling / rolling caps ------------------
def test_write_limits_bounds_validation() -> None:
    default = writes.WriteLimits.from_mapping({})
    assert default.min_interval_seconds == 15.0
    assert default.post_min_interval_seconds == 30.0
    assert default.max_per_hour == 10
    assert default.max_per_day == 30

    tight = writes.WriteLimits.from_mapping(
        {
            "min_interval_seconds": 20,
            "post_min_interval_seconds": 60,
            "max_per_hour": 5,
            "max_per_day": 12,
            "post_max_per_hour": 2,
            "post_max_per_day": 4,
        }
    )
    assert tight.min_interval_seconds == 20.0
    assert tight.post_max_per_day == 4

    with pytest.raises(ConfigError):
        writes.WriteLimits.from_mapping({"min_interval_seconds": 1.0})  # below floor
    with pytest.raises(ConfigError):
        writes.WriteLimits.from_mapping({"post_min_interval_seconds": 5.0})  # below post floor
    with pytest.raises(ConfigError):
        writes.WriteLimits.from_mapping({"max_per_hour": 999})  # above ceiling
    with pytest.raises(ConfigError):
        writes.WriteLimits.from_mapping({"max_per_hour": 20, "max_per_day": 10})
    with pytest.raises(ConfigError):
        writes.WriteLimits.from_mapping({"max_per_hour": True})


def test_write_guard_cooldown_and_wait_behavior(store: ConfigStore) -> None:
    clock = [1_000_000.0]
    sleeps: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    guard = writes.WriteGuard(
        store,
        writes.WriteLimits(min_interval_seconds=15.0, post_min_interval_seconds=30.0),
        now=lambda: clock[0],
        sleep=fake_sleep,
        jitter=lambda: 0.0,
    )

    guard.acquire("like")
    guard.record("like")
    assert stat.S_IMODE(store.write_state_file.stat().st_mode) == 0o600

    # Immediate second write is throttled without --wait.
    clock[0] += 5.0
    with pytest.raises(RateLimitError) as excinfo:
        guard.acquire("bookmark", wait=False)
    assert excinfo.value.code == "WRITE_THROTTLED"
    assert excinfo.value.exit_code == EXIT_RATE_LIMITED
    assert excinfo.value.details["retry_after_seconds"] == pytest.approx(10.0)

    # Passing wait=True sleeps the exact remaining cooldown and lets it proceed.
    snap = guard.acquire("bookmark", wait=True)
    assert sleeps == [pytest.approx(10.0)]
    assert snap["waited_seconds"] == pytest.approx(10.0)
    guard.record("bookmark")

    # Post has a stricter 30s interval relative to the previous post.
    clock[0] += 20.0
    guard.acquire("post")
    guard.record("post")

    clock[0] += 20.0  # >15s general cooldown, but <30s post cooldown
    with pytest.raises(RateLimitError) as post_exc:
        guard.acquire("post", wait=False)
    assert post_exc.value.code == "WRITE_THROTTLED"
    assert post_exc.value.details["retry_after_seconds"] == pytest.approx(10.0)


def test_write_guard_hourly_and_daily_caps_cannot_be_waited_out(store: ConfigStore) -> None:
    clock = [2_000_000.0]
    guard = writes.WriteGuard(
        store,
        writes.WriteLimits(
            min_interval_seconds=5.0,
            post_min_interval_seconds=15.0,
            max_per_hour=3,
            max_per_day=5,
            post_max_per_hour=2,
            post_max_per_day=3,
        ),
        now=lambda: clock[0],
        sleep=lambda _s: None,
        jitter=lambda: 0.0,
    )

    for _ in range(2):
        guard.acquire("post")
        guard.record("post")
        clock[0] += 20.0

    # 3rd post inside the same hour hits post_max_per_hour=2 even with wait=True.
    with pytest.raises(RateLimitError) as exc1:
        guard.acquire("post", wait=True)
    assert exc1.value.code == "WRITE_LIMIT_EXCEEDED"

    # A non-post write (3rd total write this hour) still succeeds.
    guard.acquire("like")
    guard.record("like")
    clock[0] += 20.0

    # 4th total write inside the hour hits max_per_hour=3.
    with pytest.raises(RateLimitError) as exc2:
        guard.acquire("like", wait=True)
    assert exc2.value.code == "WRITE_LIMIT_EXCEEDED"

    # After 1 hour, hourly window resets; 2 more writes reach max_per_day=5.
    clock[0] += 3601.0
    for _ in range(2):
        guard.acquire("like")
        guard.record("like")
        clock[0] += 20.0

    with pytest.raises(RateLimitError) as exc3:
        guard.acquire("bookmark", wait=True)
    assert exc3.value.code == "WRITE_LIMIT_EXCEEDED"

    # After >24h old entries expire and writes resume cleanly.
    clock[0] += 86401.0
    snap = guard.inspect("like")
    assert snap["allowed_now"] is True
    assert snap["total_day_used"] == 0


# -- HTTP GraphQL & v1.1 backend (all 9 write actions) -------------------
def test_http_backend_post_and_reply(
    store: ConfigStore, fake_bearer: str, graphql: Any
) -> None:
    config = _authed_config(fake_bearer)
    created_tweet = graphql.tweet("9000000000000000001", text="hello synthetic")
    wtransport = FakeWriteTransport(
        {
            "https://x.com/i/api/graphql/qid-create-tweet-01/CreateTweet": (
                200,
                {"data": {"create_tweet": {"tweet_results": {"result": created_tweet}}}},
            )
        }
    )
    read_client = client_module.XClient(config, store, transport=FakeTransport())
    backend = writes.GraphQLWriteBackend(
        config, store, read_client=read_client, write_transport=wtransport
    )

    out = backend.execute(writes.build_intent("post", text="hello synthetic"))
    assert out.backend == "http"
    assert out.source == "x_graphql_write"
    assert out.result["tweet_id"] == "9000000000000000001"
    assert out.result["reply_to"] is None
    assert out.result["tweet"]["text"] == "hello synthetic"

    call = wtransport.calls[-1]
    assert call["method"] == "POST"
    assert call["headers"]["x-csrf-token"] == MOCK_CT0
    assert call["headers"]["Authorization"] == f"Bearer {fake_bearer}"
    assert call["headers"]["Origin"] == "https://x.com"
    assert call["headers"]["Referer"] == "https://x.com/compose/post"
    body = json.loads(call["body"].decode("utf-8"))
    assert body["queryId"] == "qid-create-tweet-01"
    assert body["variables"]["tweet_text"] == "hello synthetic"
    assert "reply" not in body["variables"]

    # Reply includes in_reply_to_tweet_id and status referer.
    reply_out = backend.execute(
        writes.build_intent("post", text="replying", reply_to="1000000000000000010")
    )
    assert reply_out.result["reply_to"] == "1000000000000000010"
    reply_call = wtransport.calls[-1]
    assert reply_call["headers"]["Referer"] == "https://x.com/i/status/1000000000000000010"
    reply_body = json.loads(reply_call["body"].decode("utf-8"))
    assert reply_body["variables"]["reply"]["in_reply_to_tweet_id"] == "1000000000000000010"


@pytest.mark.parametrize(
    ("action", "op", "qid", "resp", "expected_key", "expected_val"),
    [
        ("like", "FavoriteTweet", "qid-favorite-tweet-01", {"data": {"favorite_tweet": "Done"}}, "liked", True),
        ("unlike", "UnfavoriteTweet", "qid-unfavorite-tweet-01", {"data": {"unfavorite_tweet": "Done"}}, "liked", False),
        ("bookmark", "CreateBookmark", "qid-create-bookmark-01", {"data": {"tweet_bookmark_put": "Done"}}, "bookmarked", True),
        ("unbookmark", "DeleteBookmark", "qid-delete-bookmark-01", {"data": {"tweet_bookmark_delete": "Done"}}, "bookmarked", False),
        (
            "repost",
            "CreateRetweet",
            "qid-create-retweet-01",
            {"data": {"create_retweet": {"retweet_results": {"result": {"rest_id": "9002"}}}}},
            "reposted",
            True,
        ),
        (
            "unrepost",
            "DeleteRetweet",
            "qid-delete-retweet-01",
            {"data": {"unretweet": {"source_tweet_results": {"result": {"rest_id": "1001"}}}}},
            "reposted",
            False,
        ),
    ],
)
def test_http_backend_tweet_engagement_mutations(
    action: str,
    op: str,
    qid: str,
    resp: dict[str, Any],
    expected_key: str,
    expected_val: bool,
    store: ConfigStore,
    fake_bearer: str,
) -> None:
    config = _authed_config(fake_bearer)
    url = f"https://x.com/i/api/graphql/{qid}/{op}"
    wtransport = FakeWriteTransport({url: (200, resp)})
    read_client = client_module.XClient(config, store, transport=FakeTransport())
    backend = writes.GraphQLWriteBackend(
        config, store, read_client=read_client, write_transport=wtransport
    )

    out = backend.execute(writes.build_intent(action, tweet_id="1000000000000000010"))
    assert out.result[expected_key] is expected_val
    assert out.result["tweet_id"] == "1000000000000000010"

    body = json.loads(wtransport.calls[-1]["body"].decode("utf-8"))
    assert body["queryId"] == qid
    if action == "unrepost":
        assert body["variables"]["source_tweet_id"] == "1000000000000000010"
    else:
        assert body["variables"]["tweet_id"] == "1000000000000000010"


def test_http_backend_follow_and_unfollow_resolve_user_id_first(
    store: ConfigStore, fake_bearer: str, graphql: Any
) -> None:
    config = _authed_config(fake_bearer)
    read_transport = FakeTransport(
        {
            "https://x.com/i/api/graphql/qid-user-by-name-01/UserByScreenName": (
                200,
                {
                    "data": {
                        "user": {
                            "result": graphql.user("target_user", rest_id="2000000000000000009")
                        }
                    }
                },
            )
        }
    )
    wtransport = FakeWriteTransport(
        {
            writes.X_FRIENDSHIPS_CREATE_URL: (
                200,
                {"id_str": "2000000000000000009", "screen_name": "target_user", "following": True},
            ),
            writes.X_FRIENDSHIPS_DESTROY_URL: (
                200,
                {"id_str": "2000000000000000009", "screen_name": "target_user", "following": False},
            ),
        }
    )
    read_client = client_module.XClient(config, store, transport=read_transport)
    backend = writes.GraphQLWriteBackend(
        config, store, read_client=read_client, write_transport=wtransport
    )

    res_follow = backend.execute(writes.build_intent("follow", handle="@target_user"))
    assert res_follow.result["following"] is True
    assert res_follow.result["user_id"] == "2000000000000000009"
    form = urllib.parse.parse_qs(wtransport.calls[-1]["body"].decode("utf-8"))
    assert form["user_id"] == ["2000000000000000009"]
    assert wtransport.calls[-1]["headers"]["Content-Type"] == "application/x-www-form-urlencoded"
    assert wtransport.calls[-1]["headers"]["x-csrf-token"] == MOCK_CT0

    res_unfollow = backend.execute(writes.build_intent("unfollow", handle="target_user"))
    assert res_unfollow.result["following"] is False


def test_http_backend_404_reports_rotated_query_id_without_retrying(
    store: ConfigStore, fake_bearer: str
) -> None:
    config = _authed_config(fake_bearer)
    url = "https://x.com/i/api/graphql/qid-favorite-tweet-01/FavoriteTweet"

    def raise_404(_url: str, _body: bytes, _headers: Any) -> tuple[int, bytes]:
        raise NotFoundError("Not found.", details={"http_status": 404})

    wtransport = FakeWriteTransport({url: raise_404})
    backend = writes.GraphQLWriteBackend(
        config,
        store,
        read_client=client_module.XClient(config, store, transport=FakeTransport()),
        write_transport=wtransport,
    )
    with pytest.raises(OpsUnavailableError) as excinfo:
        backend.execute(writes.build_intent("like", tweet_id="20"))
    assert excinfo.value.exit_code == EXIT_OPS_UNAVAILABLE
    assert len(wtransport.calls) == 1  # never auto-retried


def test_http_backend_graphql_auth_and_api_errors(
    store: ConfigStore, fake_bearer: str
) -> None:
    config = _authed_config(fake_bearer)
    url = "https://x.com/i/api/graphql/qid-favorite-tweet-01/FavoriteTweet"

    auth_err = FakeWriteTransport(
        {url: (200, {"errors": [{"message": "Could not authenticate you."}]})}
    )
    with pytest.raises(AuthError):
        writes.GraphQLWriteBackend(
            config,
            store,
            read_client=client_module.XClient(config, store, transport=FakeTransport()),
            write_transport=auth_err,
        ).execute(writes.build_intent("like", tweet_id="20"))

    api_err = FakeWriteTransport({url: (200, {"errors": [{"message": "Already favorited"}]})})
    with pytest.raises(ApiError):
        writes.GraphQLWriteBackend(
            config,
            store,
            read_client=client_module.XClient(config, store, transport=FakeTransport()),
            write_transport=api_err,
        ).execute(writes.build_intent("like", tweet_id="20"))


def test_executor_records_429_to_prevent_hot_retry_loops(
    store: ConfigStore, fake_bearer: str
) -> None:
    config = _authed_config(fake_bearer)
    clock = [5_000_000.0]

    class RateLimitedBackend:
        name = "http"
        source = writes.SOURCE_WRITE_HTTP

        def execute(self, intent: writes.WriteIntent) -> writes.BackendResult:
            raise ApiError("Rate limited by X.", details={"http_status": 429})

    guard = writes.WriteGuard(store, now=lambda: clock[0], jitter=lambda: 0.0)
    executor = writes.WriteExecutor(
        config, store, guard=guard, http_backend=RateLimitedBackend()
    )

    with pytest.raises(ApiError):
        executor.run(writes.build_intent("like", tweet_id="20"), yes=True, backend="http")

    # Even though X returned 429, local cooldown is now active.
    assert guard.inspect("like")["allowed_now"] is False


# -- backend resolution --------------------------------------------------
def test_resolve_write_backend_auto_logic(
    tmp_path: Path, store: ConfigStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = Config()
    # No profile yet -> http
    backend, _ = writes.resolve_write_backend("auto", config, store)
    assert backend == "http"

    # Explicit --cdp-port -> cdp
    backend, _ = writes.resolve_write_backend("auto", config, store, cdp_port=9222)
    assert backend == "cdp"

    # Existing non-empty profile + available browser -> cdp
    profile = store.config_dir / browser_login.PROFILE_DIRNAME
    profile.mkdir(parents=True)
    (profile / "Cookies").write_text("placeholder", encoding="utf-8")
    fake_browser = _make_mock_browser(tmp_path)
    backend, _ = writes.resolve_write_backend(
        "auto", config, store, browser=str(fake_browser)
    )
    assert backend == "cdp"

    # Missing browser falls back cleanly to http under auto.
    monkeypatch.setattr(browser_login, "browser_candidates", lambda **_kw: [])
    backend, _ = writes.resolve_write_backend("auto", config, store)
    assert backend == "http"


# -- Controlled Chromium CDP backend (real loopback TCP mock server) -----
def test_cdp_backend_post_and_follow_end_to_end(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_log = tmp_path / "cdp-writes.json"
    monkeypatch.setenv("MOCK_CDP_EMPTY_CALLS", "0")
    monkeypatch.setenv("MOCK_CDP_WRITE_LOG", str(write_log))
    mock_browser = _make_mock_browser(tmp_path)

    store = ConfigStore()
    # Deliberately start with empty query_ids & bearer_token so CDP discovers both live!
    config = Config()
    backend = writes.CDPWriteBackend(
        config,
        store,
        browser=str(mock_browser),
        profile_dir=str(tmp_path / "profile"),
        timeout=15.0,
    )

    out_post = backend.execute(writes.build_intent("post", text="hello via cdp"))
    assert out_post.backend == "cdp"
    assert out_post.source == "x_cdp"
    assert out_post.result["tweet_id"] == "9000000000000000001"
    _assert_no_secrets(json.dumps(out_post.result))
    _assert_no_secrets(json.dumps(out_post.spec.to_preview_dict()))

    out_follow = backend.execute(writes.build_intent("follow", handle="target_user"))
    assert out_follow.result["following"] is True
    assert out_follow.result["user_id"] == "2000000000000000009"

    logged = json.loads(write_log.read_text(encoding="utf-8"))
    methods = [(entry["init"]["method"], entry["url"]) for entry in logged]
    assert any(m == "POST" and "/CreateTweet" in u for m, u in methods)
    assert any(m == "GET" and "/UserByScreenName" in u for m, u in methods)
    assert any(m == "POST" and "/1.1/friendships/create.json" in u for m, u in methods)
    # Every CDP fetch included the browser session's ct0 csrf token.
    for entry in logged:
        assert entry["init"]["headers"]["x-csrf-token"] == MOCK_CT0
        assert entry["init"]["credentials"] == "include"


def test_cdp_backend_connects_to_existing_cdp_port_without_killing_browser(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = browser_login.allocate_port()
    env = dict(os.environ)
    env["MOCK_CDP_EMPTY_CALLS"] = "0"
    proc = subprocess.Popen(
        [sys.executable, str(MOCK_SCRIPT), f"--remote-debugging-port={port}"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        # Wait briefly for the loopback mock server to listen.
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                browser_login.devtools_get_json(port, "/json/list")
                break
            except browser_login.DevToolsError:
                time.sleep(0.05)

        store = ConfigStore()
        backend = writes.CDPWriteBackend(Config(), store, cdp_port=port)
        out = backend.execute(writes.build_intent("bookmark", tweet_id="1000000000000000010"))
        assert out.result["bookmarked"] is True
        assert out.source == "x_cdp"
        # Existing browser process must still be running.
        assert proc.poll() is None
    finally:
        browser_login.shutdown_browser(proc)


def test_cdp_backend_reports_missing_browser_session(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MOCK_CDP_NO_COOKIES", "1")
    mock_browser = _make_mock_browser(tmp_path)
    backend = writes.CDPWriteBackend(
        Config(),
        ConfigStore(),
        browser=str(mock_browser),
        profile_dir=str(tmp_path / "profile"),
        timeout=15.0,
    )
    with pytest.raises(AuthRequiredError):
        backend.execute(writes.build_intent("like", tweet_id="20"))


# -- CLI end-to-end with patched WriteHttpTransport & doctor report ------
def test_cli_write_execution_and_throttling_via_http(
    config_dir: Path,
    fake_bearer: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ConfigStore().save(_authed_config(fake_bearer))
    wtransport = FakeWriteTransport(
        {
            "https://x.com/i/api/graphql/qid-favorite-tweet-01/FavoriteTweet": (
                200,
                {"data": {"favorite_tweet": "Done"}},
            )
        }
    )
    monkeypatch.setattr(writes, "WriteHttpTransport", lambda **_kw: wtransport)

    # First execution with --yes succeeds.
    code, out, err = _run(["like", "1000000000000000010", "--yes", "--backend", "http", "--json"], capsys)
    assert code == EXIT_OK
    assert err == ""
    _assert_no_secrets(out, fake_bearer)
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["command"] == "like"
    assert payload["source"] == "x_graphql_write"
    assert payload["data"]["executed"] is True
    assert payload["data"]["result"]["liked"] is True
    assert payload["data"]["guard"]["day_used"] == 1

    # Immediate second execution is rejected by local cooldown (exit 15).
    code2, out2, _ = _run(
        ["like", "1000000000000000010", "--yes", "--backend", "http", "--json"], capsys
    )
    assert code2 == EXIT_RATE_LIMITED
    err_payload = json.loads(out2)
    assert err_payload["ok"] is False
    assert err_payload["error"]["code"] == "WRITE_THROTTLED"
    assert len(wtransport.calls) == 1  # second call never reached network


def test_cli_write_requires_auth_when_http_without_cookies(
    config_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _run(["like", "20", "--yes", "--backend", "http", "--json"], capsys)
    assert code == EXIT_AUTH_REQUIRED
    assert json.loads(out)["error"]["code"] == "AUTH_REQUIRED"


def test_doctor_reports_write_policy_and_split_operations(
    config_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _run(["doctor", "--offline", "--json"], capsys)
    assert code == EXIT_OK
    report = json.loads(out)
    assert report["version"] == "0.3.0"
    assert report["read_operations"] == list(READ_OPERATIONS)
    assert report["write_operations"] == list(WRITE_OPERATIONS)
    assert report["operation_counts"]["read"]["total"] == len(READ_OPERATIONS)
    assert report["operation_counts"]["write"]["total"] == len(WRITE_OPERATIONS)
    assert report["write_policy"]["requires_yes"] is True
    assert report["write_policy"]["supports_dry_run"] is True
    assert report["write_policy"]["methods"] == ["POST"]
    assert report["write_policy"]["hosts"] == ["x.com"]
    assert report["write_policy"]["limits"]["max_ops_per_invocation"] == 1
