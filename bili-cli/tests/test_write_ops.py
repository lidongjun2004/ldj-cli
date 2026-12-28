"""Synthetic unit tests for v0.3.0 write actions, CSRF guardrails, dry-run and throttling.

Zero real network calls are made; all HTTP requests go through in-memory FakeTransport or FakeClient.
"""

from __future__ import annotations

import json
import stat
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

from bili_cli import __version__, cli
from bili_cli.client import (
    PATH_ARCHIVE_LIKE,
    PATH_COIN_ADD,
    PATH_FAV_DEAL,
    PATH_RELATION_MODIFY,
    PATH_REPLY_ADD,
    PATH_TOVIEW_ADD,
    PATH_TOVIEW_DEL,
    BiliClient,
    ensure_allowed_write_path,
)
from bili_cli.config import Credentials
from bili_cli.errors import (
    AuthRequiredError,
    BiliCLIError,
    CsrfRequiredError,
    InvalidArgumentError,
)
from bili_cli.write_ops import (
    WriteThrottle,
    av2bv,
    bv2av,
    resolve_video_ids,
)


def _payload(text: str) -> dict[str, Any]:
    return json.loads(text)


class FakePostTransport:
    """In-memory HTTP transport recording method, URL, headers and form body."""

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
                return status, json.dumps(body, ensure_ascii=False).encode("utf-8")
            if isinstance(body, str):
                return status, body.encode("utf-8")
            return status, body
        return 404, b'{"code": -404, "message": "not routed"}'

    def form_body(self, index: int = -1) -> dict[str, str]:
        raw = self.requests[index].data or b""
        parsed = urllib.parse.parse_qs(raw.decode("utf-8"), keep_blank_values=True)
        return {key: values[0] for key, values in parsed.items()}


# --------------------------------------------------------------- BV <-> AV math


@pytest.mark.parametrize(
    ("bvid", "aid"),
    [
        ("BV1xx411c7mD", 2),
        ("BV17x411w7KC", 170001),
        ("BV1Q541167Qg", 455017605),
        ("BV1rpWjevEip", 113006243481679),
        ("BV1DESEz2E9f", 117851755252374),
    ],
)
def test_bv_av_conversion_roundtrips_known_videos(bvid: str, aid: int):
    assert bv2av(bvid) == aid
    assert av2bv(aid) == bvid
    assert resolve_video_ids(bvid) == (bvid, aid)
    assert resolve_video_ids(f"av{aid}") == (bvid, aid)
    assert resolve_video_ids(str(aid)) == (bvid, aid)


@pytest.mark.parametrize("bad", ["", "BV0invalid12", "BV100000000O", "av0", "0", "not-a-video"])
def test_resolve_video_ids_rejects_invalid_inputs(bad: str):
    with pytest.raises(InvalidArgumentError):
        resolve_video_ids(bad)


# ---------------------------------------------------------------- write client


def test_post_form_rejects_non_whitelisted_paths():
    transport = FakePostTransport({})
    creds = Credentials(
        sessdata="synth-sessdata",
        bili_jct="synth-csrf-token",
        buvid3="synth-b3",
        buvid4="synth-b4",
    )
    client = BiliClient(creds, transport=transport)
    with pytest.raises(BiliCLIError) as excinfo:
        client.post_form("/x/web-interface/popular", {"x": 1})
    assert excinfo.value.code == "DISALLOWED_WRITE_PATH"
    assert transport.requests == []

    with pytest.raises(BiliCLIError):
        ensure_allowed_write_path("/x/unknown/write")


def test_post_form_requires_sessdata_and_bili_jct():
    transport = FakePostTransport({})

    no_login = BiliClient(Credentials(buvid3="b3", buvid4="b4"), transport=transport)
    with pytest.raises(AuthRequiredError) as exc1:
        no_login.like_video(bvid="BV1xx411c7mD")
    assert exc1.value.code == "AUTH_REQUIRED"

    no_csrf = BiliClient(
        Credentials(sessdata="synth-sessdata", buvid3="b3", buvid4="b4"),
        transport=transport,
    )
    with pytest.raises(CsrfRequiredError) as exc2:
        no_csrf.like_video(bvid="BV1xx411c7mD")
    assert exc2.value.code == "CSRF_REQUIRED"
    assert "auth login" in str(exc2.value)
    assert transport.requests == []


def test_client_maps_code_minus_111_to_csrf_required():
    transport = FakePostTransport(
        {PATH_ARCHIVE_LIKE: (200, {"code": -111, "message": "csrf 校验失败"})}
    )
    creds = Credentials(
        sessdata="synth-sessdata",
        bili_jct="expired-csrf",
        buvid3="b3",
        buvid4="b4",
    )
    client = BiliClient(creds, transport=transport)
    with pytest.raises(CsrfRequiredError) as excinfo:
        client.like_video(bvid="BV1xx411c7mD")
    assert excinfo.value.code == "CSRF_REQUIRED"
    assert "auth login" in str(excinfo.value)


def test_client_write_methods_build_expected_post_forms():
    ok = (200, {"code": 0, "message": "0", "data": {"ok": True}})
    transport = FakePostTransport(
        {
            PATH_TOVIEW_ADD: ok,
            PATH_TOVIEW_DEL: ok,
            PATH_FAV_DEAL: ok,
            PATH_ARCHIVE_LIKE: ok,
            PATH_COIN_ADD: ok,
            PATH_RELATION_MODIFY: ok,
            PATH_REPLY_ADD: (200, {"code": 0, "message": "0", "data": {"rpid": 987654}}),
        }
    )
    creds = Credentials(
        sessdata="synth-sessdata",
        bili_jct="synth-csrf-1234",
        dedeuserid="123456",
        buvid3="b3",
        buvid4="b4",
    )
    client = BiliClient(creds, transport=transport)

    client.watch_later_add(bvid="BV1xx411c7mD")
    assert transport.requests[-1].get_method() == "POST"
    assert transport.requests[-1].get_header("Origin") == "https://www.bilibili.com"
    assert transport.form_body() == {"bvid": "BV1xx411c7mD", "csrf": "synth-csrf-1234"}

    client.watch_later_remove(2)
    assert transport.form_body() == {"aid": "2", "csrf": "synth-csrf-1234"}

    client.fav_deal(2, add_media_ids=[1001])
    assert transport.form_body() == {
        "rid": "2",
        "type": "2",
        "add_media_ids": "1001",
        "del_media_ids": "",
        "platform": "web",
        "csrf": "synth-csrf-1234",
    }

    client.fav_deal(2, del_media_ids=[1001])
    assert transport.form_body()["del_media_ids"] == "1001"
    assert transport.form_body()["add_media_ids"] == ""

    client.like_video(bvid="BV1xx411c7mD", undo=False)
    assert transport.form_body() == {"like": "1", "bvid": "BV1xx411c7mD", "csrf": "synth-csrf-1234"}

    client.like_video(bvid="BV1xx411c7mD", undo=True)
    assert transport.form_body() == {"like": "2", "bvid": "BV1xx411c7mD", "csrf": "synth-csrf-1234"}

    client.coin_video(bvid="BV1xx411c7mD", multiply=2, select_like=True)
    assert transport.form_body() == {
        "multiply": "2",
        "select_like": "1",
        "cross_domain": "true",
        "bvid": "BV1xx411c7mD",
        "csrf": "synth-csrf-1234",
    }

    client.modify_relation(946974, act=1)
    assert transport.form_body() == {
        "fid": "946974",
        "act": "1",
        "re_src": "11",
        "csrf": "synth-csrf-1234",
    }

    client.modify_relation(946974, act=2)
    assert transport.form_body()["act"] == "2"

    res = client.post_comment(2, "测试评论内容")
    assert res["data"]["rpid"] == 987654
    assert transport.form_body() == {
        "oid": "2",
        "type": "1",
        "message": "测试评论内容",
        "plat": "1",
        "csrf": "synth-csrf-1234",
    }


# --------------------------------------------------------------- gentle throttle


def test_write_throttle_enforces_global_and_comment_intervals(tmp_path: Path):
    now = [1000.0]
    slept: list[float] = []

    def fake_clock() -> float:
        return now[0]

    def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    throttle = WriteThrottle(tmp_path / "cfg", clock=fake_clock, sleep=fake_sleep)
    assert throttle.wait_if_needed("like") == 0.0
    throttle.record("like")
    assert stat.S_IMODE(throttle.state_file.stat().st_mode) == 0o600

    # Immediate second write waits 2.0s globally.
    now[0] += 0.5
    waited = throttle.wait_if_needed("watchlater.add")
    assert waited == pytest.approx(1.5, abs=1e-3)
    assert slept == [pytest.approx(1.5, abs=1e-3)]
    throttle.record("watchlater.add")

    # Comment action has a gentler 10.0s cooldown.
    now[0] += 3.0
    assert throttle.wait_if_needed("comment.post") == 0.0
    throttle.record("comment.post")

    now[0] += 4.0
    waited_comment = throttle.wait_if_needed("comment.post")
    assert waited_comment == pytest.approx(6.0, abs=1e-3)


def test_write_throttle_recovers_from_corrupt_state_file(tmp_path: Path):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "write_state.json").write_text("{corrupt", encoding="utf-8")
    throttle = WriteThrottle(cfg, clock=lambda: 500.0, sleep=lambda _: None)
    assert throttle.wait_if_needed("like") == 0.0


# ----------------------------------------------------------- CLI write guardrails


@pytest.mark.parametrize(
    ("argv", "expected_command", "expected_action", "expected_path"),
    [
        (["watchlater", "add", "BV1xx411c7mD", "--dry-run", "--json"], "watchlater add", "watchlater.add", PATH_TOVIEW_ADD),
        (["watchlater", "remove", "BV1xx411c7mD", "--dry-run", "--json"], "watchlater remove", "watchlater.remove", PATH_TOVIEW_DEL),
        (["favorite", "add", "BV1xx411c7mD", "--folder", "1001", "--dry-run", "--json"], "favorite add", "favorite.add", PATH_FAV_DEAL),
        (["favorite", "remove", "BV1xx411c7mD", "--folder", "1001", "--dry-run", "--json"], "favorite remove", "favorite.remove", PATH_FAV_DEAL),
        (["like", "BV1xx411c7mD", "--dry-run", "--json"], "like", "like", PATH_ARCHIVE_LIKE),
        (["like", "BV1xx411c7mD", "--undo", "--dry-run", "--json"], "like", "like.undo", PATH_ARCHIVE_LIKE),
        (["coin", "BV1xx411c7mD", "--num", "2", "--also-like", "--dry-run", "--json"], "coin", "coin", PATH_COIN_ADD),
        (["follow", "946974", "--dry-run", "--json"], "follow", "follow", PATH_RELATION_MODIFY),
        (["unfollow", "946974", "--dry-run", "--json"], "unfollow", "unfollow", PATH_RELATION_MODIFY),
        (["comment", "post", "BV1xx411c7mD", "--text", "你好", "--dry-run", "--json"], "comment post", "comment.post", PATH_REPLY_ADD),
    ],
)
def test_all_write_commands_support_dry_run_without_sending_requests(
    patch_client,
    run_cli,
    argv: list[str],
    expected_command: str,
    expected_action: str,
    expected_path: str,
):
    secret_jct = "synthetic-jct-secret-value"
    client = patch_client(
        credentials=Credentials(sessdata="synthetic-sessdata", bili_jct=secret_jct)
    )
    code, out, _ = run_cli(argv)
    assert code == 0
    assert client.calls == []
    assert secret_jct not in out
    assert "synthetic-sessdata" not in out

    payload = _payload(out)
    assert payload["ok"] is True
    assert payload["command"] == expected_command
    data = payload["data"]
    assert data["action"] == expected_action
    assert data["dry_run"] is True
    assert data["executed"] is False
    assert data["request"]["method"] == "POST"
    assert data["request"]["url"].endswith(expected_path)
    assert "***" in data["request"]["params"]["csrf"]
    assert data["auth"] == {"has_sessdata": True, "has_bili_jct": True}


def test_dry_run_precedes_yes_and_warns_when_both_supplied(patch_client, run_cli):
    client = patch_client(
        credentials=Credentials(sessdata="synthetic-sessdata", bili_jct="synthetic-jct")
    )
    code, out, _ = run_cli(["like", "BV1xx411c7mD", "--dry-run", "--yes", "--json"])
    assert code == 0
    assert client.calls == []
    payload = _payload(out)
    assert payload["data"]["dry_run"] is True
    assert payload["data"]["executed"] is False
    assert any("--dry-run" in warning for warning in payload["warnings"])


def test_dry_run_without_credentials_warns_instead_of_sending_requests(patch_client, run_cli):
    client = patch_client(credentials=Credentials())
    code, out, _ = run_cli(["like", "BV1xx411c7mD", "--dry-run", "--json"])
    assert code == 0
    assert client.calls == []
    payload = _payload(out)
    assert payload["data"]["auth"] == {"has_sessdata": False, "has_bili_jct": False}
    assert payload["data"]["request"]["params"]["csrf"] == "(missing:bili_jct)"
    assert any("bili_jct" in warning for warning in payload["warnings"])


@pytest.mark.parametrize(
    "argv",
    [
        ["watchlater", "add", "BV1xx411c7mD", "--json"],
        ["watchlater", "remove", "BV1xx411c7mD", "--json"],
        ["favorite", "add", "BV1xx411c7mD", "--folder", "1001", "--json"],
        ["favorite", "remove", "BV1xx411c7mD", "--folder", "1001", "--json"],
        ["like", "BV1xx411c7mD", "--json"],
        ["coin", "BV1xx411c7mD", "--json"],
        ["follow", "946974", "--json"],
        ["unfollow", "946974", "--json"],
        ["comment", "post", "BV1xx411c7mD", "--text", "你好", "--json"],
    ],
)
def test_all_write_commands_require_yes_for_live_execution(patch_client, run_cli, argv: list[str]):
    client = patch_client(
        credentials=Credentials(sessdata="synthetic-sessdata", bili_jct="synthetic-jct")
    )
    code, out, _ = run_cli(argv)
    assert code == 2
    assert client.calls == []
    payload = _payload(out)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "CONFIRMATION_REQUIRED"
    assert "--yes" in payload["error"]["message"]


def test_missing_bili_jct_returns_structured_csrf_error_with_relogin_hint(patch_client, run_cli):
    client = patch_client(credentials=Credentials(sessdata="synthetic-sessdata", bili_jct=""))
    code, out, err = run_cli(["like", "BV1xx411c7mD", "--yes", "--json"])
    assert code == 3
    assert client.calls == []
    payload = _payload(out)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "CSRF_REQUIRED"
    assert "bili-cli auth login" in payload["error"]["message"]
    assert "CSRF_REQUIRED" in err


def test_missing_sessdata_returns_auth_required_on_live_write(patch_client, run_cli):
    client = patch_client(credentials=Credentials())
    code, out, _ = run_cli(["follow", "946974", "--yes", "--json"])
    assert code == 3
    assert client.calls == []
    assert _payload(out)["error"]["code"] == "AUTH_REQUIRED"


# ---------------------------------------------------- CLI synthetic executions


def test_all_write_commands_execute_with_yes_and_throttle(monkeypatch, patch_client, run_cli, tmp_path):
    now = [2000.0]
    slept: list[float] = []

    def fake_clock() -> float:
        return now[0]

    def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    throttle = WriteThrottle(tmp_path / "throttle", clock=fake_clock, sleep=fake_sleep)
    monkeypatch.setattr(cli, "build_throttle", lambda: throttle)

    responses = {
        "watch_later_add": {"code": 0, "message": "0"},
        "watch_later_remove": {"code": 0, "message": "0"},
        "fav_deal": {"code": 0, "message": "0", "data": {"prompt": False}},
        "like_video": {"code": 0, "message": "0"},
        "coin_video": {"code": 0, "message": "0", "data": {"like": True}},
        "modify_relation": {"code": 0, "message": "0"},
        "post_comment": {
            "code": 0,
            "message": "0",
            "data": {"rpid": 424242, "success_toast": "发送成功"},
        },
    }
    client = patch_client(
        responses=responses,
        credentials=Credentials(sessdata="synth-sess", bili_jct="synth-jct-9999"),
    )

    cases = [
        (["watchlater", "add", "BV1xx411c7mD", "--yes", "--json"], "watch_later_add"),
        (["watchlater", "remove", "BV1xx411c7mD", "--yes", "--json"], "watch_later_remove"),
        (["favorite", "add", "BV1xx411c7mD", "--folder", "1001", "--yes", "--json"], "fav_deal"),
        (["favorite", "remove", "BV1xx411c7mD", "--folder", "1001", "--yes", "--json"], "fav_deal"),
        (["like", "BV1xx411c7mD", "--yes", "--json"], "like_video"),
        (["like", "BV1xx411c7mD", "--undo", "--yes", "--json"], "like_video"),
        (["coin", "BV1xx411c7mD", "--num", "2", "--also-like", "--yes", "--json"], "coin_video"),
        (["follow", "946974", "--yes", "--json"], "modify_relation"),
        (["unfollow", "946974", "--yes", "--json"], "modify_relation"),
        (["comment", "post", "BV1xx411c7mD", "--text", "清晰好懂", "--yes", "--json"], "post_comment"),
    ]

    for argv, expected_method in cases:
        code, out, _ = run_cli(argv)
        assert code == 0
        assert "synth-jct-9999" not in out
        payload = _payload(out)
        assert payload["ok"] is True
        assert payload["data"]["dry_run"] is False
        assert payload["data"]["executed"] is True
        assert client.calls[-1][0] == expected_method

    # Verify specific arguments passed to client methods.
    assert client.calls[0] == ("watch_later_add", {"bvid": "BV1xx411c7mD", "aid": None})
    assert client.calls[1] == ("watch_later_remove", {"aid": 2})
    assert client.calls[2] == ("fav_deal", {"rid": 2, "add_media_ids": [1001], "del_media_ids": []})
    assert client.calls[3] == ("fav_deal", {"rid": 2, "add_media_ids": [], "del_media_ids": [1001]})
    assert client.calls[4] == ("like_video", {"bvid": "BV1xx411c7mD", "aid": None, "undo": False})
    assert client.calls[5] == ("like_video", {"bvid": "BV1xx411c7mD", "aid": None, "undo": True})
    assert client.calls[6] == (
        "coin_video",
        {"bvid": "BV1xx411c7mD", "aid": None, "multiply": 2, "select_like": True},
    )
    assert client.calls[7] == ("modify_relation", {"fid": 946974, "act": 1, "re_src": 11})
    assert client.calls[8] == ("modify_relation", {"fid": 946974, "act": 2, "re_src": 11})
    assert client.calls[9] == (
        "post_comment",
        {"oid": 2, "message": "清晰好懂", "reply_type": 1, "plat": 1},
    )
    # Throttling fired between back-to-back writes.
    assert len(slept) == len(cases) - 1


def test_favorite_folders_and_list_alias_and_watchlater_list(patch_client, run_cli, payloads):
    patch_client(
        responses={"nav": payloads["nav_login"]},
        credentials=Credentials(sessdata="synth-sess"),
    )
    for argv, expected_cmd in (
        (["favorite", "folders", "--json"], "favorite folders"),
        (["favorite", "list", "--json"], "favorite list"),
    ):
        code, out, _ = run_cli(argv)
        assert code == 0
        payload = _payload(out)
        assert payload["command"] == expected_cmd
        assert payload["data"]["items"][0]["title"] == "默认收藏夹"

    code, out, _ = run_cli(["watchlater", "list", "--json"])
    assert code == 0
    payload = _payload(out)
    assert payload["command"] == "watchlater list"
    assert payload["data"]["items"][0]["bvid"] == "BV1xx411c7mD"


@pytest.mark.parametrize(
    "argv",
    [
        ["watchlater", "add", "bad-bv", "--dry-run", "--json"],
        ["favorite", "add", "BV1xx411c7mD", "--dry-run", "--json"],
        ["favorite", "add", "BV1xx411c7mD", "--folder", "abc", "--dry-run", "--json"],
        ["favorite", "remove", "BV1xx411c7mD", "--folder", "0", "--dry-run", "--json"],
        ["coin", "BV1xx411c7mD", "--num", "3", "--dry-run", "--json"],
        ["follow", "0", "--dry-run", "--json"],
        ["unfollow", "not-a-mid", "--dry-run", "--json"],
        ["comment", "post", "BV1xx411c7mD", "--dry-run", "--json"],
        ["comment", "post", "BV1xx411c7mD", "--text", "   ", "--dry-run", "--json"],
        ["comment", "post", "BV1xx411c7mD", "--text", "a" * 1001, "--dry-run", "--json"],
    ],
)
def test_invalid_write_arguments_exit_with_code_two(patch_client, run_cli, argv: list[str]):
    client = patch_client(credentials=Credentials(sessdata="synth-sess", bili_jct="synth-jct"))
    code, out, _ = run_cli(argv)
    assert code == 2
    assert client.calls == []
    assert _payload(out)["error"]["code"] == "INVALID_ARGUMENT"


def test_human_text_output_for_dry_run_and_live_comment(monkeypatch, patch_client, run_cli, tmp_path):
    throttle = WriteThrottle(tmp_path / "throttle", clock=lambda: 100.0, sleep=lambda _: None)
    monkeypatch.setattr(cli, "build_throttle", lambda: throttle)
    patch_client(
        responses={
            "post_comment": {
                "code": 0,
                "message": "0",
                "data": {"rpid": 777, "success_toast": "评论成功"},
            }
        },
        credentials=Credentials(sessdata="synth-sess", bili_jct="synth-jct-8888"),
    )

    code, out, _ = run_cli(["like", "BV1xx411c7mD", "--dry-run"])
    assert code == 0
    assert "[DRY-RUN]" in out
    assert "synth-jct-8888" not in out

    code, out, _ = run_cli(["comment", "post", "BV1xx411c7mD", "--text", "好耶", "--yes"])
    assert code == 0
    assert "已执行" in out
    assert "777" in out
    assert "评论成功" in out


def test_dry_run_does_not_create_write_state_file(patch_client, run_cli, tmp_path):
    patch_client(credentials=Credentials(sessdata="synth-sess", bili_jct="synth-jct"))
    code, out, _ = run_cli(["--json", "comment", "post", "BV1xx411c7mD", "--text", "预览", "--dry-run"])
    assert code == 0
    payload = _payload(out)
    assert payload["command"] == "comment post"
    assert payload["data"]["dry_run"] is True
    assert not (tmp_path / "bili-cli-config" / "write_state.json").exists()


def test_end_to_end_cli_through_real_bili_client_and_fake_transport(monkeypatch, run_cli, tmp_path):
    transport = FakePostTransport(
        {
            PATH_ARCHIVE_LIKE: (200, {"code": 0, "message": "0"}),
            PATH_REPLY_ADD: (200, {"code": -111, "message": "csrf 校验失败"}),
        }
    )
    creds = Credentials(
        sessdata="synth-e2e-sessdata",
        bili_jct="synth-e2e-jct-token",
        buvid3="synth-b3",
        buvid4="synth-b4",
    )
    monkeypatch.setattr(cli, "build_client", lambda args: BiliClient(creds, transport=transport))
    throttle = WriteThrottle(tmp_path / "e2e-throttle", clock=lambda: 5000.0, sleep=lambda _: None)
    monkeypatch.setattr(cli, "build_throttle", lambda: throttle)

    code, out, _ = run_cli(["like", "BV1xx411c7mD", "--yes", "--json"])
    assert code == 0
    assert "synth-e2e-jct-token" not in out
    assert "synth-e2e-sessdata" not in out
    assert transport.requests[0].get_method() == "POST"
    assert transport.form_body(0) == {
        "like": "1",
        "bvid": "BV1xx411c7mD",
        "csrf": "synth-e2e-jct-token",
    }

    code, out, _ = run_cli(["comment", "post", "BV1xx411c7mD", "--text", "验证 -111", "--yes", "--json"])
    assert code == 3
    payload = _payload(out)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "CSRF_REQUIRED"
    assert "bili-cli auth login" in payload["error"]["message"]


def test_version_is_0_3_0():
    assert __version__ == "0.3.0"
