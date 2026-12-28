"""CLI contract tests: --json shape, exit codes, degradation and auth storage."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any

import pytest

from bili_cli.config import Credentials
from bili_cli.errors import ApiError, RiskControlError


def _payload(text: str) -> dict[str, Any]:
    return json.loads(text)


def test_json_flag_works_before_and_after_the_subcommand(patch_client, run_cli):
    patch_client()
    before = run_cli(["--json", "search", "Python", "--limit", "2"])
    after = run_cli(["search", "Python", "--limit", "2", "--json"])

    assert before[0] == after[0] == 0
    first = _payload(before[1])
    second = _payload(after[1])
    assert first["ok"] is True
    assert first["command"] == "search"
    assert first["data"] == second["data"]
    assert first["data"]["query"] == {
        "keyword": "Python",
        "type": "video",
        "page": 1,
        "limit": 2,
        "order": None,
    }
    assert len(first["data"]["items"]) == 2


def test_search_titles_are_cleaned(patch_client, run_cli):
    patch_client()
    code, out, _ = run_cli(["search", "Python", "--json"])
    assert code == 0
    title = _payload(out)["data"]["items"][0]["title"]
    assert "<em" not in title
    assert "Python" in title


def test_search_accepts_type_aliases(patch_client, run_cli, payloads):
    client = patch_client({"search": payloads["search_user"]})
    code, out, _ = run_cli(["search", "Python", "--type", "user", "--json"])
    assert code == 0
    assert _payload(out)["data"]["query"]["type"] == "bili_user"
    assert client.calls[0][1]["search_type"] == "bili_user"


def test_feed_without_login_reports_auth_required(patch_client, run_cli):
    patch_client()
    code, out, err = run_cli(["feed", "--json"])
    assert code == 3
    payload = _payload(out)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "AUTH_REQUIRED"
    assert payload["error"]["message"]
    assert "AUTH_REQUIRED" in err


def test_favorites_and_watch_later_require_login(patch_client, run_cli):
    patch_client()
    for argv in (["favorites", "--json"], ["watch-later", "--json"]):
        code, out, _ = run_cli(argv)
        assert code == 3
        assert _payload(out)["error"]["code"] == "AUTH_REQUIRED"


def test_feed_works_when_logged_in(patch_client, run_cli):
    patch_client(credentials=Credentials(sessdata="test-sessdata"))
    code, out, _ = run_cli(["feed", "--json"])
    assert code == 0
    items = _payload(out)["data"]["items"]
    assert items[0]["author"]["name"] == "碧诗"
    assert items[0]["archive"]["bvid"] == "BV1xx411c7mD"


def test_favorites_lists_folders_when_logged_in(patch_client, run_cli, payloads):
    patch_client(
        responses={"nav": payloads["nav_login"]},
        credentials=Credentials(sessdata="test-sessdata"),
    )
    code, out, _ = run_cli(["favorites", "--json"])
    assert code == 0
    data = _payload(out)["data"]
    assert data["mid"] == 123456
    assert data["items"][0]["title"] == "默认收藏夹"


def test_favorites_lists_resources_for_a_media_id(patch_client, run_cli):
    patch_client(credentials=Credentials(sessdata="test-sessdata"))
    code, out, _ = run_cli(["favorites", "--media-id", "1001", "--json"])
    assert code == 0
    data = _payload(out)["data"]
    assert data["media_id"] == 1001
    assert data["items"][0]["bvid"] == "BV1xx411c7mD"


def test_watch_later_when_logged_in(patch_client, run_cli):
    patch_client(credentials=Credentials(sessdata="test-sessdata"))
    code, out, _ = run_cli(["watch-later", "--json"])
    assert code == 0
    data = _payload(out)["data"]
    assert data["count"] == 1
    assert data["items"][0]["bvid"] == "BV1xx411c7mD"


@pytest.mark.parametrize(
    "argv",
    [
        ["search", "", "--json"],
        ["search", "Python", "--limit", "0", "--json"],
        ["search", "Python", "--limit", "999", "--json"],
        ["search", "Python", "--page", "0", "--json"],
        ["video", "not-a-bv", "--json"],
        ["video", "BV1xx411c7mD", "--comments", "99", "--json"],
        ["user", "abc", "--json"],
        ["popular", "--limit", "0", "--json"],
        ["popular", "--limit", "21", "--json"],
    ],
)
def test_invalid_arguments_exit_with_code_two(patch_client, run_cli, argv):
    patch_client()
    code, out, _ = run_cli(argv)
    assert code == 2
    assert _payload(out)["error"]["code"] == "INVALID_ARGUMENT"


def test_api_errors_exit_with_code_one(patch_client, run_cli):
    patch_client({"popular": ApiError("接口错误")})
    code, out, err = run_cli(["popular", "--json"])
    assert code == 1
    assert _payload(out)["error"]["code"] == "API_ERROR"
    assert "接口错误" in err


def test_user_degrades_when_the_video_list_hits_risk_control(patch_client, run_cli):
    patch_client(
        {
            "space_arc_search": RiskControlError(
                "触发 B 站风控（code -412：request was banned）。", api_code=-412
            )
        }
    )
    code, out, err = run_cli(["user", "946974", "--limit", "2", "--json"])
    assert code == 0
    payload = _payload(out)
    assert payload["data"]["user"]["name"] == "影视飓风"
    assert payload["data"]["videos"] == []
    assert any(
        "空间投稿列表在未登录状态下可能触发 -412 风控，配置 SESSDATA 后可稳定拉取" in warning
        for warning in payload["warnings"]
    )
    assert "警告" in err


def test_user_degrades_on_other_api_errors(patch_client, run_cli):
    patch_client({"space_arc_search": ApiError("接口错误")})
    code, out, _ = run_cli(["user", "946974", "--json"])
    assert code == 0
    payload = _payload(out)
    assert payload["data"]["videos"] == []
    assert any("空间投稿列表获取失败" in warning for warning in payload["warnings"])


def test_user_falls_back_to_the_plain_profile_endpoint(patch_client, run_cli):
    client = patch_client({"space_acc_info_wbi": RiskControlError("风控", api_code=-352)})
    code, out, _ = run_cli(["user", "946974", "--json"])
    assert code == 0
    data = _payload(out)["data"]
    assert data["profile_source"] == "fallback"
    assert data["user"]["fans"] is None
    assert [name for name, _ in client.calls] == [
        "space_acc_info_wbi",
        "space_acc_info",
        "space_arc_search",
    ]


def test_user_returns_videos_when_available(patch_client, run_cli):
    patch_client()
    code, out, _ = run_cli(["user", "946974", "--limit", "2", "--json"])
    assert code == 0
    data = _payload(out)["data"]
    assert data["profile_source"] == "wbi"
    assert data["videos"][0]["bvid"] == "BV1xx411c7mD"


def test_video_reports_comments(patch_client, run_cli):
    patch_client()
    code, out, _ = run_cli(["video", "BV1xx411c7mD", "--comments", "2", "--json"])
    assert code == 0
    data = _payload(out)["data"]
    assert data["video"]["bvid"] == "BV1xx411c7mD"
    assert data["comments"]["count"] == 89946
    assert len(data["comments"]["items"]) == 2


def test_video_accepts_av_numbers(patch_client, run_cli):
    client = patch_client()
    code, _, _ = run_cli(["video", "av2", "--json"])
    assert code == 0
    assert client.calls[0] == ("view", {"bvid": None, "aid": 2})


def test_video_comment_failure_becomes_a_warning(patch_client, run_cli):
    patch_client({"reply": ApiError("评论区关闭")})
    code, out, _ = run_cli(["video", "BV1xx411c7mD", "--comments", "2", "--json"])
    assert code == 0
    payload = _payload(out)
    assert "comments" not in payload["data"]
    assert any("评论区获取失败" in warning for warning in payload["warnings"])


def test_video_subtitles(patch_client, run_cli):
    patch_client()
    code, out, _ = run_cli(["video", "BV1xx411c7mD", "--subtitles", "--json"])
    assert code == 0
    subtitles = _payload(out)["data"]["subtitles"]
    assert subtitles["available"] is True
    assert subtitles["items"][0]["lan"] == "zh-CN"


def test_video_subtitles_requiring_login_warn(patch_client, run_cli, payloads):
    patch_client({"player": payloads["player_login"]})
    code, out, _ = run_cli(["video", "BV1xx411c7mD", "--subtitles", "--json"])
    assert code == 0
    payload = _payload(out)
    assert payload["data"]["subtitles"]["need_login"] is True
    assert any("字幕需要登录" in warning for warning in payload["warnings"])


def test_popular_json(patch_client, run_cli):
    patch_client()
    code, out, _ = run_cli(["popular", "--limit", "2", "--json"])
    assert code == 0
    data = _payload(out)["data"]
    assert data["page"] == 1
    assert len(data["items"]) == 2
    assert data["items"][0]["bvid"] == "BV1DESEz2E9f"


def test_doctor_json_shape(patch_client, run_cli):
    patch_client()
    code, out, _ = run_cli(["doctor", "--json"])
    assert code == 0
    data = _payload(out)["data"]
    assert data["read_only"] is False
    assert data["write_capable"] is True
    assert data["csrf_ready"] is False
    assert data["config_exists"] is False
    assert data["credentials"]["configured"] is False
    assert data["network"]["reachable"] is True
    assert data["network"]["buvid3"] is True
    assert data["network"]["wbi_keys"] is True
    assert data["network"]["is_login"] is False


def test_doctor_reports_network_failure_without_crashing(patch_client, run_cli):
    patch_client({"nav": ApiError("网络错误", code="NETWORK_ERROR")})
    code, out, _ = run_cli(["doctor", "--json"])
    assert code == 0
    network = _payload(out)["data"]["network"]
    assert network["reachable"] is False
    assert network["error"]["code"] == "NETWORK_ERROR"


def test_human_output_is_rendered(patch_client, run_cli):
    patch_client()
    code, out, _ = run_cli(["search", "Python", "--limit", "2"])
    assert code == 0
    assert "BV1rpWjevEip" in out
    assert "<em" not in out


def test_no_command_prints_help(run_cli):
    code, out, err = run_cli([])
    assert code == 2
    assert "usage" in (out + err).lower()


def test_auth_guide_json(run_cli):
    code, out, _ = run_cli(["auth", "guide", "--json"])
    assert code == 0
    payload = _payload(out)
    assert payload["command"] == "auth guide"
    assert payload["data"]["steps"]
    assert "BILI_CLI_SESSDATA" in payload["data"]["env"]


def test_auth_set_status_clear_roundtrip(run_cli, stdin_text):
    stdin_text("SESSDATA=test-sessdata; bili_jct=test-jct\n")
    code, out, _ = run_cli(["auth", "set", "--cookie-stdin", "--json"])
    assert code == 0
    payload = _payload(out)
    assert payload["command"] == "auth set"
    assert payload["data"]["saved"] is True
    assert payload["data"]["credentials"]["configured"] is True
    assert "test-sessdata" not in out

    path = Path(payload["data"]["path"])
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700

    code, out, _ = run_cli(["auth", "status", "--json"])
    assert code == 0
    status = _payload(out)
    assert status["data"]["config_exists"] is True
    assert status["data"]["credentials"]["sources"]["sessdata"] == "config"
    assert "test-sessdata" not in out

    code, out, _ = run_cli(["auth", "clear", "--json"])
    assert code == 0
    assert _payload(out)["data"]["removed"] is True
    assert not path.exists()

    code, out, _ = run_cli(["auth", "clear", "--json"])
    assert _payload(out)["data"]["removed"] is False


def test_auth_set_warns_about_shell_history(run_cli):
    code, _, err = run_cli(["auth", "set", "--sessdata", "test-sessdata"])
    assert code == 0
    assert "shell 历史" in err
    assert "test-sessdata" not in err


def test_auth_set_without_values_fails(run_cli):
    code, out, _ = run_cli(["auth", "set", "--json"])
    assert code == 2
    assert _payload(out)["error"]["code"] == "INVALID_ARGUMENT"
