"""Shared fixtures: canned Bilibili payloads, a fake client and an isolated config dir."""

from __future__ import annotations

import copy
import io
from typing import Any

import pytest

from bili_cli import cli
from bili_cli.config import Credentials

IMG_URL = "https://i0.hdslb.com/bfs/wbi/abcdefghijklmnopqrstuvwxyzabcdef.png"
SUB_URL = "https://i0.hdslb.com/bfs/wbi/ghijklmnopqrstuvwxyzabcdefghijkl.png"
MIXIN_KEY = "uvscbixgpykfgdtjbrfxhjqtdconmmpn"

SPI_PAYLOAD: dict[str, Any] = {
    "code": 0,
    "message": "0",
    "data": {"b_3": "buvid3-from-spi", "b_4": "buvid4-from-spi"},
}

NAV_ANON_PAYLOAD: dict[str, Any] = {
    "code": -101,
    "message": "账号未登录",
    "data": {"isLogin": False, "wbi_img": {"img_url": IMG_URL, "sub_url": SUB_URL}},
}

NAV_LOGIN_PAYLOAD: dict[str, Any] = {
    "code": 0,
    "message": "0",
    "data": {
        "isLogin": True,
        "mid": 123456,
        "uname": "测试用户",
        "level_info": {"current_level": 5},
        "wbi_img": {"img_url": IMG_URL, "sub_url": SUB_URL},
    },
}

SEARCH_VIDEO_PAYLOAD: dict[str, Any] = {
    "code": 0,
    "message": "OK",
    "data": {
        "numResults": 1000,
        "numPages": 500,
        "page": 1,
        "pagesize": 2,
        "result": [
            {
                "aid": 113006243481679,
                "bvid": "BV1rpWjevEip",
                "title": "【全748集】目前B站最全最细的<em class=\"keyword\">Python</em>零基础全套教程",
                "description": "第一行\r\n第二行",
                "pic": "//i2.hdslb.com/bfs/archive/cover.jpg",
                "duration": "2398:14",
                "pubdate": 1724338758,
                "author": "Python官方课程",
                "mid": 3546597933714079,
                "play": 22698795,
                "video_review": 139956,
                "favorites": 955521,
                "like": 627342,
                "tag": "程序员,Python",
                "typename": "计算机技术",
            },
            {
                "aid": 2,
                "bvid": "BV1xx411c7mD",
                "title": "字幕君交流场所",
                "description": "www",
                "pic": "//i0.hdslb.com/bfs/archive/transparent.png",
                "duration": 2055,
                "pubdate": 1252458549,
                "author": "碧诗",
                "mid": 2,
                "play": 5679144,
                "video_review": 129254,
                "favorites": 129093,
                "like": 280342,
                "tag": "",
                "typename": "",
            },
        ],
    },
}

SEARCH_USER_PAYLOAD: dict[str, Any] = {
    "code": 0,
    "message": "OK",
    "data": {
        "numResults": 1,
        "numPages": 1,
        "page": 1,
        "pagesize": 2,
        "result": [
            {
                "mid": 898198,
                "uname": "Python",
                "usign": "官方账号",
                "upic": "//i2.hdslb.com/bfs/face/face.gif",
                "fans": 126,
                "videos": 0,
                "level": 6,
                "gender": 3,
                "type": "bili_user",
            }
        ],
    },
}

SEARCH_BANGUMI_PAYLOAD: dict[str, Any] = {
    "code": 0,
    "message": "OK",
    "data": {
        "numResults": 1,
        "numPages": 1,
        "page": 1,
        "pagesize": 2,
        "result": [
            {
                "season_id": 43164,
                "media_id": 28339735,
                "title": "<em class=\"keyword\">孤独摇滚</em>！",
                "org_title": "ぼっち・ざ・ろっく！",
                "desc": "简介",
                "cover": "https://i0.hdslb.com/bfs/bangumi/cover.jpg",
                "url": "https://www.bilibili.com/bangumi/play/ss43164",
                "areas": "日本",
                "cv": "后藤独：青山吉能",
                "staff": "原作：滨路晶",
                "media_type": 1,
                "ep_size": 12,
                "pubtime": 1665158400,
                "score": None,
                "index_show": "全12话",
                "styles": "漫画改/音乐/日常",
            }
        ],
    },
}

VIEW_PAYLOAD: dict[str, Any] = {
    "code": 0,
    "message": "0",
    "data": {
        "aid": 2,
        "bvid": "BV1xx411c7mD",
        "cid": 62131,
        "videos": 1,
        "tid": 130,
        "tname": "",
        "title": "字幕君交流场所",
        "pubdate": 1252458549,
        "ctime": 1497344798,
        "desc": "www",
        "duration": 2055,
        "pic": "https://i0.hdslb.com/bfs/archive/transparent.png",
        "owner": {"mid": 2, "name": "碧诗", "face": "https://i2.hdslb.com/bfs/face/face.jpg"},
        "stat": {
            "aid": 2,
            "view": 5679144,
            "danmaku": 129254,
            "reply": 89946,
            "favorite": 129093,
            "coin": 41354,
            "share": 29647,
            "like": 280342,
        },
        "pages": [
            {"cid": 62131, "page": 1, "from": "vupload", "part": "", "duration": 2055}
        ],
    },
}

REPLY_PAYLOAD: dict[str, Any] = {
    "code": 0,
    "message": "0",
    "data": {
        "page": {"num": 1, "size": 2, "count": 89946, "acount": 89946},
        "replies": [
            {
                "rpid": 495059,
                "oid": 2,
                "mid": 2,
                "like": 56615,
                "rcount": 1587,
                "ctime": 1291918239,
                "content": {"message": "wwwww"},
                "member": {"mid": "2", "uname": "碧诗", "level_info": {"current_level": 6}},
            },
            {
                "rpid": 495060,
                "oid": 2,
                "mid": 3,
                "like": 1,
                "rcount": 0,
                "ctime": 1291918240,
                "content": {"message": "第二条 <em class=\"keyword\">评论</em>"},
                "member": {"mid": "3", "uname": "路人", "level_info": {"current_level": 2}},
            },
        ],
    },
}

PLAYER_PAYLOAD: dict[str, Any] = {
    "code": 0,
    "message": "0",
    "data": {
        "need_login_subtitle": False,
        "subtitle": {
            "allow_submit": False,
            "lan": "",
            "lan_doc": "",
            "font_size_type": 0,
            "subtitles": [
                {
                    "lan": "zh-CN",
                    "lan_doc": "中文（中国）",
                    "subtitle_url": "//aisubtitle.hdslb.com/bfs/subtitle/one.json",
                }
            ],
        },
    },
}

PLAYER_LOGIN_PAYLOAD: dict[str, Any] = {
    "code": 0,
    "message": "0",
    "data": {
        "need_login_subtitle": True,
        "subtitle": {"allow_submit": False, "lan": "", "lan_doc": "", "subtitles": []},
    },
}

POPULAR_PAYLOAD: dict[str, Any] = {
    "code": 0,
    "message": "0",
    "data": {
        "no_more": False,
        "list": [
            {
                "aid": 117851755252374,
                "bvid": "BV1DESEz2E9f",
                "title": "我是Tim，买了2000元脆皮捏捏...",
                "desc": "同事和我说",
                "pic": "http://i1.hdslb.com/bfs/archive/cover.jpg",
                "duration": 365,
                "pubdate": 1798275600,
                "tname": "日常",
                "rcmd_reason": {"content": "7万点赞", "corner_mark": 0},
                "owner": {
                    "mid": 3707054489340601,
                    "name": "Tim潘子",
                    "face": "https://i1.hdslb.com/bfs/face/face.jpg",
                },
                "stat": {
                    "view": 764973,
                    "danmaku": 1701,
                    "reply": 5398,
                    "favorite": 9291,
                    "coin": 12324,
                    "share": 3787,
                    "like": 79595,
                },
            },
            {
                "aid": 2,
                "bvid": "BV1xx411c7mD",
                "title": "字幕君交流场所",
                "desc": "www",
                "pic": "http://i0.hdslb.com/bfs/archive/transparent.png",
                "duration": 2055,
                "pubdate": 1252458549,
                "tname": "",
                "rcmd_reason": {"content": "", "corner_mark": 0},
                "owner": {"mid": 2, "name": "碧诗", "face": "https://i2.hdslb.com/bfs/face/face.jpg"},
                "stat": {"view": 5679144, "danmaku": 129254, "reply": 89946, "like": 280342},
            },
        ],
    },
}

ACC_INFO_WBI_PAYLOAD: dict[str, Any] = {
    "code": 0,
    "message": "0",
    "data": {
        "mid": 946974,
        "name": "影视飓风",
        "sex": "男",
        "level": 6,
        "sign": "无限进步！",
        "face": "https://i0.hdslb.com/bfs/face/face.jpg",
        "birthday": "05-16",
        "fans": 1000000,
        "attention": 100,
        "archive_count": 500,
        "article_count": 20,
        "Official": {"title": "bilibili 知名科技 UP 主", "desc": "", "type": 1},
        "vip": {"status": 1, "label": {"text": "年度大会员"}},
        "live_room": {
            "roomid": 123,
            "liveStatus": 0,
            "title": "",
            "url": "https://live.bilibili.com/123",
        },
    },
}

ACC_INFO_FALLBACK_PAYLOAD: dict[str, Any] = {
    "code": 0,
    "message": "0",
    "data": {
        "mid": 946974,
        "name": "影视飓风",
        "sex": "男",
        "level": 6,
        "sign": "无限进步！",
        "face": "https://i0.hdslb.com/bfs/face/face.jpg",
        "birthday": "05-16",
        "official": {"title": "bilibili 知名科技 UP 主", "desc": "", "type": 1},
        "vip": {"status": 1, "label": {"text": "十年大会员"}},
        "live_room": {
            "roomid": 123,
            "live_status": 1,
            "title": "直播中",
            "url": "https://live.bilibili.com/123",
        },
    },
}

ARC_SEARCH_PAYLOAD: dict[str, Any] = {
    "code": 0,
    "message": "0",
    "data": {
        "list": {
            "vlist": [
                {
                    "aid": 2,
                    "bvid": "BV1xx411c7mD",
                    "title": "字幕君交流场所",
                    "description": "www",
                    "pic": "//i0.hdslb.com/bfs/archive/cover.png",
                    "created": 1252458549,
                    "length": "34:15",
                    "play": 5679144,
                    "video_review": 129254,
                    "favorites": 129093,
                    "comment": 89946,
                    "author": "碧诗",
                    "mid": 2,
                }
            ]
        },
        "page": {"pn": 1, "ps": 2, "count": 1},
    },
}

FEED_PAYLOAD: dict[str, Any] = {
    "code": 0,
    "message": "0",
    "data": {
        "has_more": True,
        "offset": "next-offset",
        "items": [
            {
                "id": "900000000000000001",
                "type": "DYNAMIC_TYPE_AV",
                "basic": {"jump_url": "//www.bilibili.com/opus/900000000000000001"},
                "modules": {
                    "module_author": {
                        "mid": 2,
                        "name": "碧诗",
                        "face": "//i2.hdslb.com/bfs/face/face.jpg",
                        "pub_ts": 1700000000,
                        "pub_time": "2023-11-15 06:13",
                    },
                    "module_dynamic": {
                        "desc": {"text": "新视频来了 <em class=\"keyword\">Python</em>"},
                        "major": {
                            "type": "MAJOR_TYPE_ARCHIVE",
                            "archive": {
                                "aid": 2,
                                "bvid": "BV1xx411c7mD",
                                "title": "字幕君交流场所",
                                "desc": "www",
                                "cover": "//i0.hdslb.com/bfs/archive/cover.png",
                                "duration_text": "34:15",
                                "jump_url": "//www.bilibili.com/video/BV1xx411c7mD",
                                "stat": {"play": 5679144, "danmaku": 129254, "reply": 89946},
                            },
                        },
                    },
                    "module_stat": {
                        "like": {"count": 12},
                        "comment": {"count": 3},
                        "forward": {"count": 1},
                    },
                },
            }
        ],
    },
}

FAV_FOLDERS_PAYLOAD: dict[str, Any] = {
    "code": 0,
    "message": "0",
    "data": {
        "count": 1,
        "list": [
            {
                "id": 1001,
                "fid": 2002,
                "mid": 123456,
                "title": "默认收藏夹",
                "intro": "",
                "cover": "//i0.hdslb.com/bfs/archive/cover.png",
                "media_count": 12,
                "type": 11,
                "ctime": 1600000000,
                "mtime": 1700000000,
            }
        ],
    },
}

FAV_RESOURCES_PAYLOAD: dict[str, Any] = {
    "code": 0,
    "message": "0",
    "data": {
        "info": {
            "id": 1001,
            "title": "默认收藏夹",
            "intro": "",
            "cover": "//i0.hdslb.com/bfs/archive/cover.png",
            "media_count": 12,
        },
        "medias": [
            {
                "id": 2,
                "type": 2,
                "title": "字幕君交流场所",
                "intro": "www",
                "cover": "//i0.hdslb.com/bfs/archive/cover.png",
                "duration": 2055,
                "upper": {"mid": 2, "name": "碧诗", "face": "//i2.hdslb.com/bfs/face/face.jpg"},
                "cnt_info": {"play": 5679144, "danmaku": 129254, "reply": 89946, "collect": 129093},
                "pubtime": 1252458549,
                "fav_time": 1700000000,
                "bvid": "BV1xx411c7mD",
            }
        ],
        "has_more": False,
        "total_count": 1,
    },
}

TOVIEW_PAYLOAD: dict[str, Any] = {
    "code": 0,
    "message": "0",
    "data": {
        "count": 1,
        "list": [
            {
                "aid": 2,
                "bvid": "BV1xx411c7mD",
                "cid": 62131,
                "title": "字幕君交流场所",
                "pic": "//i0.hdslb.com/bfs/archive/cover.png",
                "duration": 2055,
                "owner": {"mid": 2, "name": "碧诗", "face": "//i2.hdslb.com/bfs/face/face.jpg"},
                "stat": {"view": 5679144, "danmaku": 129254, "reply": 89946, "like": 280342},
                "pubdate": 1252458549,
                "add_at": 1700000000,
            }
        ],
    },
}

PAYLOADS: dict[str, dict[str, Any]] = {
    "spi": SPI_PAYLOAD,
    "nav_anon": NAV_ANON_PAYLOAD,
    "nav_login": NAV_LOGIN_PAYLOAD,
    "search_video": SEARCH_VIDEO_PAYLOAD,
    "search_user": SEARCH_USER_PAYLOAD,
    "search_bangumi": SEARCH_BANGUMI_PAYLOAD,
    "view": VIEW_PAYLOAD,
    "reply": REPLY_PAYLOAD,
    "player": PLAYER_PAYLOAD,
    "player_login": PLAYER_LOGIN_PAYLOAD,
    "popular": POPULAR_PAYLOAD,
    "acc_info_wbi": ACC_INFO_WBI_PAYLOAD,
    "acc_info_fallback": ACC_INFO_FALLBACK_PAYLOAD,
    "arc_search": ARC_SEARCH_PAYLOAD,
    "feed": FEED_PAYLOAD,
    "fav_folders": FAV_FOLDERS_PAYLOAD,
    "fav_resources": FAV_RESOURCES_PAYLOAD,
    "toview": TOVIEW_PAYLOAD,
}

DEFAULT_RESPONSES: dict[str, Any] = {
    "nav": NAV_ANON_PAYLOAD,
    "search": SEARCH_VIDEO_PAYLOAD,
    "view": VIEW_PAYLOAD,
    "reply": REPLY_PAYLOAD,
    "player": PLAYER_PAYLOAD,
    "popular": POPULAR_PAYLOAD,
    "space_acc_info_wbi": ACC_INFO_WBI_PAYLOAD,
    "space_acc_info": ACC_INFO_FALLBACK_PAYLOAD,
    "space_arc_search": ARC_SEARCH_PAYLOAD,
    "feed": FEED_PAYLOAD,
    "fav_folders": FAV_FOLDERS_PAYLOAD,
    "fav_resources": FAV_RESOURCES_PAYLOAD,
    "watch_later": TOVIEW_PAYLOAD,
}


class FakeClient:
    """Stand-in for BiliClient: records calls, returns canned payloads or raises."""

    def __init__(
        self,
        credentials: Credentials | None = None,
        responses: dict[str, Any] | None = None,
        warnings: list[str] | None = None,
    ) -> None:
        self.credentials = credentials if credentials is not None else Credentials()
        self.responses = dict(responses or {})
        self.warnings = list(warnings or [])
        self.calls: list[tuple[str, dict[str, Any]]] = []

    @property
    def fingerprint(self) -> tuple[str, str]:
        return ("buvid3-test", "buvid4-test")

    def _call(self, name: str, **kwargs: Any) -> Any:
        self.calls.append((name, kwargs))
        value = self.responses.get(name, {})
        if isinstance(value, BaseException):
            raise value
        return value

    def ensure_fingerprint(self) -> tuple[str, str]:
        self._call("ensure_fingerprint")
        return self.fingerprint

    def nav(self) -> Any:
        return self._call("nav")

    def search(self, keyword: str, **kwargs: Any) -> Any:
        return self._call("search", keyword=keyword, **kwargs)

    def view(self, *, bvid: str | None = None, aid: int | None = None) -> Any:
        return self._call("view", bvid=bvid, aid=aid)

    def reply(self, oid: int, **kwargs: Any) -> Any:
        return self._call("reply", oid=oid, **kwargs)

    def player(self, *, bvid: str, cid: int) -> Any:
        return self._call("player", bvid=bvid, cid=cid)

    def popular(self, **kwargs: Any) -> Any:
        return self._call("popular", **kwargs)

    def space_acc_info_wbi(self, mid: int) -> Any:
        return self._call("space_acc_info_wbi", mid=mid)

    def space_acc_info(self, mid: int) -> Any:
        return self._call("space_acc_info", mid=mid)

    def space_arc_search(self, mid: int, **kwargs: Any) -> Any:
        return self._call("space_arc_search", mid=mid, **kwargs)

    def feed(self, **kwargs: Any) -> Any:
        return self._call("feed", **kwargs)

    def fav_folders(self, up_mid: int) -> Any:
        return self._call("fav_folders", up_mid=up_mid)

    def fav_resources(self, media_id: int, **kwargs: Any) -> Any:
        return self._call("fav_resources", media_id=media_id, **kwargs)

    def watch_later(self) -> Any:
        return self._call("watch_later")

    def watch_later_add(self, *, bvid: str | None = None, aid: int | None = None) -> Any:
        return self._call("watch_later_add", bvid=bvid, aid=aid)

    def watch_later_remove(self, aid: int) -> Any:
        return self._call("watch_later_remove", aid=aid)

    def fav_deal(
        self,
        rid: int,
        *,
        add_media_ids: Any = (),
        del_media_ids: Any = (),
    ) -> Any:
        return self._call(
            "fav_deal",
            rid=rid,
            add_media_ids=list(add_media_ids),
            del_media_ids=list(del_media_ids),
        )

    def like_video(
        self,
        *,
        bvid: str | None = None,
        aid: int | None = None,
        undo: bool = False,
    ) -> Any:
        return self._call("like_video", bvid=bvid, aid=aid, undo=undo)

    def coin_video(
        self,
        *,
        bvid: str | None = None,
        aid: int | None = None,
        multiply: int = 1,
        select_like: bool = False,
    ) -> Any:
        return self._call(
            "coin_video",
            bvid=bvid,
            aid=aid,
            multiply=multiply,
            select_like=select_like,
        )

    def modify_relation(self, fid: int, *, act: int, re_src: int = 11) -> Any:
        return self._call("modify_relation", fid=fid, act=act, re_src=re_src)

    def post_comment(
        self,
        oid: int,
        message: str,
        *,
        reply_type: int = 1,
        plat: int = 1,
    ) -> Any:
        return self._call(
            "post_comment",
            oid=oid,
            message=message,
            reply_type=reply_type,
            plat=plat,
        )


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    """Keep every test away from the real ~/.config/bili-cli and from env credentials."""
    monkeypatch.setenv("BILI_CLI_CONFIG_DIR", str(tmp_path / "bili-cli-config"))
    monkeypatch.delenv("BILI_CLI_SESSDATA", raising=False)
    monkeypatch.delenv("BILI_CLI_COOKIE", raising=False)


@pytest.fixture
def payloads() -> dict[str, dict[str, Any]]:
    return copy.deepcopy(PAYLOADS)


@pytest.fixture
def wbi_keys() -> dict[str, str]:
    return {"img_url": IMG_URL, "sub_url": SUB_URL, "mixin": MIXIN_KEY}


@pytest.fixture
def make_client():
    def factory(
        responses: dict[str, Any] | None = None,
        credentials: Credentials | None = None,
        warnings: list[str] | None = None,
    ) -> FakeClient:
        merged = dict(DEFAULT_RESPONSES)
        merged.update(responses or {})
        return FakeClient(credentials=credentials, responses=merged, warnings=warnings)

    return factory


@pytest.fixture
def patch_client(monkeypatch, make_client):
    def apply(
        responses: dict[str, Any] | None = None,
        credentials: Credentials | None = None,
        warnings: list[str] | None = None,
    ) -> FakeClient:
        client = make_client(responses=responses, credentials=credentials, warnings=warnings)
        monkeypatch.setattr(cli, "build_client", lambda args: client)
        return client

    return apply


@pytest.fixture
def run_cli(capsys):
    def run(argv: list[str]) -> tuple[int, str, str]:
        code = cli.main(argv)
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    return run


@pytest.fixture
def stdin_text(monkeypatch):
    def apply(text: str) -> None:
        monkeypatch.setattr("sys.stdin", io.StringIO(text))

    return apply

