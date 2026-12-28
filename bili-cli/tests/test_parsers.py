"""Parser tests: HTML cleaning plus every payload parser, including empty input."""

from __future__ import annotations

import pytest

from bili_cli.parsers import (
    clean_html,
    parse_favorite_folders,
    parse_favorite_resources,
    parse_feed,
    parse_nav,
    parse_popular,
    parse_replies,
    parse_search,
    parse_subtitles,
    parse_user_profile,
    parse_user_videos,
    parse_video,
    parse_video_pages,
    parse_watch_later,
)


def test_clean_html_strips_keyword_tags_and_entities():
    raw = '【全748集】<em class="keyword">Python</em> &amp; 教程'
    assert clean_html(raw) == "【全748集】Python & 教程"


def test_clean_html_collapses_whitespace_by_default():
    assert clean_html("a\n\n  b\tc") == "a b c"
    assert clean_html("a\n\n  b\tc", collapse=False) == "a\n\n  b\tc"


def test_clean_html_handles_none_and_non_strings():
    assert clean_html(None) == ""
    assert clean_html(123) == "123"


def test_parse_video(payloads):
    video = parse_video(payloads["view"])
    assert video["aid"] == 2
    assert video["bvid"] == "BV1xx411c7mD"
    assert video["cid"] == 62131
    assert video["title"] == "字幕君交流场所"
    assert video["duration"] == 2055
    assert video["duration_text"] == "34:15"
    assert video["url"] == "https://www.bilibili.com/video/BV1xx411c7mD"
    assert video["owner"] == {
        "mid": 2,
        "name": "碧诗",
        "face": "https://i2.hdslb.com/bfs/face/face.jpg",
    }
    assert video["stat"]["view"] == 5679144
    assert video["stat"]["like"] == 280342
    assert len(video["pages"]) == 1
    assert video["pages"][0]["duration_text"] == "34:15"


def test_parse_video_pages_accepts_payload_or_data(payloads):
    assert parse_video_pages(payloads["view"]) == parse_video_pages(payloads["view"]["data"])


def test_parse_search_videos(payloads):
    parsed = parse_search(payloads["search_video"], "video")
    assert parsed["total"] == 1000
    assert parsed["page"] == 1
    assert parsed["pages"] == 500
    assert parsed["page_size"] == 2
    first = parsed["items"][0]
    assert first["title"] == "【全748集】目前B站最全最细的Python零基础全套教程"
    assert "<em" not in first["title"]
    assert first["duration"] == 143894
    assert first["duration_text"] == "2398:14"
    assert first["pic"] == "https://i2.hdslb.com/bfs/archive/cover.jpg"
    assert first["url"] == "https://www.bilibili.com/video/BV1rpWjevEip"
    assert first["author"] == "Python官方课程"
    assert first["play"] == 22698795
    assert first["danmaku"] == 139956
    assert "第一行" in first["desc"] and "第二行" in first["desc"]
    assert parsed["items"][1]["duration"] == 2055


def test_parse_search_applies_limit(payloads):
    parsed = parse_search(payloads["search_video"], "video", limit=1)
    assert len(parsed["items"]) == 1


def test_parse_search_users(payloads):
    item = parse_search(payloads["search_user"], "bili_user")["items"][0]
    assert item["mid"] == 898198
    assert item["name"] == "Python"
    assert item["face"] == "https://i2.hdslb.com/bfs/face/face.gif"
    assert item["gender"] == "保密"
    assert item["url"] == "https://space.bilibili.com/898198"


def test_parse_search_bangumi(payloads):
    item = parse_search(payloads["search_bangumi"], "media_bangumi")["items"][0]
    assert item["season_id"] == 43164
    assert item["title"] == "孤独摇滚！"
    assert item["org_title"] == "ぼっち・ざ・ろっく！"
    assert item["ep_size"] == 12
    assert item["score"] is None
    assert item["index_show"] == "全12话"


def test_parse_search_rejects_unknown_type(payloads):
    with pytest.raises(ValueError):
        parse_search(payloads["search_video"], "unknown")


def test_parse_replies(payloads):
    parsed = parse_replies(payloads["reply"])
    assert parsed["count"] == 89946
    assert parsed["page"] == 1
    first = parsed["items"][0]
    assert first["rpid"] == 495059
    assert first["uname"] == "碧诗"
    assert first["level"] == 6
    assert first["like"] == 56615
    assert first["replies"] == 1587
    assert first["message"] == "wwwww"
    assert parsed["items"][1]["message"] == "第二条 评论"
    assert len(parse_replies(payloads["reply"], limit=1)["items"]) == 1


def test_parse_subtitles(payloads):
    parsed = parse_subtitles(payloads["player"])
    assert parsed["available"] is True
    assert parsed["need_login"] is False
    assert parsed["items"][0]["lan"] == "zh-CN"
    assert parsed["items"][0]["url"] == "https://aisubtitle.hdslb.com/bfs/subtitle/one.json"


def test_parse_subtitles_without_login(payloads):
    parsed = parse_subtitles(payloads["player_login"])
    assert parsed["available"] is False
    assert parsed["need_login"] is True
    assert parsed["items"] == []


def test_parse_popular(payloads):
    parsed = parse_popular(payloads["popular"])
    assert parsed["no_more"] is False
    first = parsed["items"][0]
    assert first["bvid"] == "BV1DESEz2E9f"
    assert first["duration_text"] == "6:05"
    assert first["reason"] == "7万点赞"
    assert first["owner"]["name"] == "Tim潘子"
    assert first["stat"]["view"] == 764973
    assert first["url"] == "https://www.bilibili.com/video/BV1DESEz2E9f"
    assert len(parse_popular(payloads["popular"], limit=1)["items"]) == 1


def test_parse_user_profile_from_wbi(payloads):
    profile = parse_user_profile(payloads["acc_info_wbi"])
    assert profile["mid"] == 946974
    assert profile["name"] == "影视飓风"
    assert profile["level"] == 6
    assert profile["fans"] == 1000000
    assert profile["archive_count"] == 500
    assert profile["official"]["title"] == "bilibili 知名科技 UP 主"
    assert profile["vip"]["label"] == "年度大会员"
    assert profile["live_room"]["live_status"] == 0
    assert profile["url"] == "https://space.bilibili.com/946974"


def test_parse_user_profile_from_fallback(payloads):
    profile = parse_user_profile(payloads["acc_info_fallback"])
    assert profile["name"] == "影视飓风"
    assert profile["fans"] is None
    assert profile["attention"] is None
    assert profile["official"]["title"] == "bilibili 知名科技 UP 主"
    assert profile["vip"]["label"] == "十年大会员"
    assert profile["live_room"]["live_status"] == 1


def test_parse_user_videos(payloads):
    parsed = parse_user_videos(payloads["arc_search"])
    assert parsed["count"] == 1
    assert parsed["page"] == 1
    item = parsed["items"][0]
    assert item["bvid"] == "BV1xx411c7mD"
    assert item["author"] == "碧诗"
    assert item["mid"] == 2
    assert item["duration"] == 2055
    assert item["duration_text"] == "34:15"
    assert item["play"] == 5679144
    assert item["danmaku"] == 129254


def test_parse_feed_supports_live_id_str():
    payload = {
        "data": {
            "has_more": False,
            "offset": "",
            "items": [
                {
                    "id_str": "1286934255346122754",
                    "type": "DYNAMIC_TYPE_AV",
                    "modules": {
                        "module_author": {"mid": 1, "name": "UP", "pub_ts": 1700000000},
                        "module_dynamic": {"desc": {"text": "hello"}, "major": {}},
                        "module_stat": {},
                    },
                    "basic": {"jump_url": "//t.bilibili.com/1286934255346122754"},
                }
            ],
        }
    }
    parsed = parse_feed(payload)
    assert parsed["items"][0]["id"] == "1286934255346122754"


def test_parse_feed(payloads):
    parsed = parse_feed(payloads["feed"])
    assert parsed["has_more"] is True
    assert parsed["offset"] == "next-offset"
    item = parsed["items"][0]
    assert item["id"] == "900000000000000001"
    assert item["type"] == "DYNAMIC_TYPE_AV"
    assert item["author"]["name"] == "碧诗"
    assert item["author"]["face"] == "https://i2.hdslb.com/bfs/face/face.jpg"
    assert item["text"] == "新视频来了 Python"
    assert item["archive"]["bvid"] == "BV1xx411c7mD"
    assert item["archive"]["url"] == "https://www.bilibili.com/video/BV1xx411c7mD"
    assert item["stat"] == {"like": 12, "comment": 3, "forward": 1}
    assert item["url"] == "https://www.bilibili.com/video/BV1xx411c7mD"


def test_parse_favorite_folders(payloads):
    parsed = parse_favorite_folders(payloads["fav_folders"])
    assert parsed["count"] == 1
    item = parsed["items"][0]
    assert item["id"] == 1001
    assert item["fid"] == 2002
    assert item["title"] == "默认收藏夹"
    assert item["media_count"] == 12
    assert item["url"] == "https://space.bilibili.com/123456/favlist?fid=2002"


def test_parse_favorite_resources(payloads):
    parsed = parse_favorite_resources(payloads["fav_resources"])
    assert parsed["folder"]["title"] == "默认收藏夹"
    assert parsed["total"] == 1
    assert parsed["has_more"] is False
    item = parsed["items"][0]
    assert item["bvid"] == "BV1xx411c7mD"
    assert item["upper"]["name"] == "碧诗"
    assert item["collect"] == 129093
    assert item["duration_text"] == "34:15"
    assert item["url"] == "https://www.bilibili.com/video/BV1xx411c7mD"


def test_parse_watch_later(payloads):
    parsed = parse_watch_later(payloads["toview"])
    assert parsed["count"] == 1
    item = parsed["items"][0]
    assert item["bvid"] == "BV1xx411c7mD"
    assert item["cid"] == 62131
    assert item["add_at"] == 1700000000
    assert item["stat"]["view"] == 5679144
    assert item["url"] == "https://www.bilibili.com/video/BV1xx411c7mD"


def test_parse_nav_anonymous_and_logged_in(payloads):
    anon = parse_nav(payloads["nav_anon"])
    assert anon["is_login"] is False
    assert anon["mid"] is None
    assert anon["wbi_keys"] is True

    logged_in = parse_nav(payloads["nav_login"])
    assert logged_in["is_login"] is True
    assert logged_in["mid"] == 123456
    assert logged_in["uname"] == "测试用户"
    assert logged_in["level"] == 5


@pytest.mark.parametrize(
    "parser",
    [
        parse_video,
        parse_replies,
        parse_subtitles,
        parse_popular,
        parse_user_profile,
        parse_user_videos,
        parse_feed,
        parse_favorite_folders,
        parse_favorite_resources,
        parse_watch_later,
        parse_nav,
    ],
)
def test_parsers_tolerate_empty_payloads(parser):
    assert isinstance(parser({}), dict)


def test_parse_video_pages_tolerates_empty_payload():
    assert parse_video_pages({}) == []
