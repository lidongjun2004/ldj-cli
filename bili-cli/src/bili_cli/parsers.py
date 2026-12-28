"""Payload parsers: raw Bilibili JSON in, small stable JSON-ready dicts out."""

from __future__ import annotations

import html
import re
from collections.abc import Mapping
from typing import Any

from bili_cli.formatting import format_duration, format_timestamp

_TAG_RE = re.compile(r"<[^>]+>")
_GENDER_MAP = {1: "男", 2: "女", 3: "保密"}
_SEARCH_PARSERS: dict[str, Any] = {}


def clean_html(text: object, *, collapse: bool = True) -> str:
    """Strip tags (e.g. `<em class="keyword">`), unescape entities, tidy whitespace."""
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    without_tags = _TAG_RE.sub("", text)
    unescaped = html.unescape(without_tags)
    if collapse:
        return " ".join(unescaped.split())
    return unescaped.strip()


def _mapping(value: object) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _text(value: object) -> str:
    if isinstance(value, str):
        return value.strip()
    if value is None:
        return ""
    return str(value)


def _int(value: object, default: int = 0) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _opt_int(value: object) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _opt_float(value: object) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _normalize_url(value: object) -> str:
    text = _text(value)
    if text.startswith("//"):
        return f"https:{text}"
    return text


def _duration_seconds(value: object) -> int:
    if isinstance(value, str):
        text = value.strip()
        if ":" in text:
            total = 0
            for part in text.split(":"):
                if part == "":
                    continue
                if not part.isdigit():
                    return 0
                total = total * 60 + int(part)
            return total
        return _int(text)
    return _int(value)


def _gender(value: object) -> str:
    if isinstance(value, bool):
        return ""
    if isinstance(value, int) or (isinstance(value, str) and value.strip().isdigit()):
        return _GENDER_MAP.get(int(value), "")
    return _text(value)


def _video_url(bvid: str, aid: int) -> str:
    if bvid:
        return f"https://www.bilibili.com/video/{bvid}"
    if aid:
        return f"https://www.bilibili.com/video/av{aid}"
    return ""


def _owner(raw: object) -> dict[str, Any]:
    data = _mapping(raw)
    return {
        "mid": _int(data.get("mid")),
        "name": clean_html(data.get("name")),
        "face": _normalize_url(data.get("face")),
    }


def _stat(raw: object) -> dict[str, int]:
    data = _mapping(raw)
    return {
        "view": _int(data.get("view")),
        "danmaku": _int(data.get("danmaku")),
        "reply": _int(data.get("reply")),
        "favorite": _int(data.get("favorite")),
        "coin": _int(data.get("coin")),
        "share": _int(data.get("share")),
        "like": _int(data.get("like")),
    }


def _limit_items(items: list[dict[str, Any]], limit: int | None) -> list[dict[str, Any]]:
    if limit is None:
        return items
    return items[: max(0, limit)]


# ------------------------------------------------------------------- video / view


def parse_video(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Parse /x/web-interface/wbi/view."""
    data = _mapping(_mapping(payload).get("data"))
    bvid = _text(data.get("bvid"))
    aid = _int(data.get("aid"))
    duration = _int(data.get("duration"))
    return {
        "aid": aid,
        "bvid": bvid,
        "cid": _int(data.get("cid")),
        "title": clean_html(data.get("title")),
        "desc": clean_html(data.get("desc"), collapse=False),
        "duration": duration,
        "duration_text": format_duration(duration),
        "pubdate": _int(data.get("pubdate")),
        "pubdate_text": format_timestamp(data.get("pubdate")),
        "tname": _text(data.get("tname")),
        "pic": _normalize_url(data.get("pic")),
        "url": _video_url(bvid, aid),
        "owner": _owner(data.get("owner")),
        "stat": _stat(data.get("stat")),
        "pages": parse_video_pages(data),
    }


def parse_video_pages(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Parse the page (分P) list of a view payload or of its `data` object."""
    data = _mapping(payload)
    if "data" in data:
        data = _mapping(data.get("data"))
    raw = data.get("pages")
    items = raw if isinstance(raw, list) else []
    pages: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        duration = _int(item.get("duration"))
        pages.append(
            {
                "cid": _int(item.get("cid")),
                "page": _int(item.get("page")),
                "part": clean_html(item.get("part")),
                "duration": duration,
                "duration_text": format_duration(duration),
            }
        )
    return pages


# ------------------------------------------------------------------------- search


def _search_video(item: Mapping[str, Any]) -> dict[str, Any]:
    bvid = _text(item.get("bvid"))
    aid = _int(item.get("aid"))
    return {
        "aid": aid,
        "bvid": bvid,
        "title": clean_html(item.get("title")),
        "desc": clean_html(item.get("description") or item.get("desc"), collapse=False),
        "pic": _normalize_url(item.get("pic")),
        "duration": _duration_seconds(item.get("duration")),
        "duration_text": format_duration(item.get("duration")),
        "pubdate": _int(item.get("pubdate")),
        "pubdate_text": format_timestamp(item.get("pubdate")),
        "author": clean_html(item.get("author")),
        "mid": _int(item.get("mid") or item.get("uid")),
        "play": _int(item.get("play")),
        "danmaku": _int(item.get("video_review") or item.get("danmaku")),
        "favorites": _int(item.get("favorites")),
        "like": _int(item.get("like")),
        "tag": clean_html(item.get("tag")),
        "typename": _text(item.get("typename")),
        "url": _video_url(bvid, aid),
    }


def _search_user(item: Mapping[str, Any]) -> dict[str, Any]:
    mid = _int(item.get("mid"))
    return {
        "mid": mid,
        "name": clean_html(item.get("uname")),
        "sign": clean_html(item.get("usign")),
        "face": _normalize_url(item.get("upic") or item.get("face")),
        "fans": _int(item.get("fans")),
        "videos": _int(item.get("videos")),
        "level": _int(item.get("level")),
        "gender": _gender(item.get("gender")),
        "url": f"https://space.bilibili.com/{mid}" if mid else "",
    }


def _search_bangumi(item: Mapping[str, Any]) -> dict[str, Any]:
    score_raw = item.get("score")
    if isinstance(score_raw, Mapping):
        score_raw = score_raw.get("score")
    return {
        "season_id": _int(item.get("season_id")),
        "media_id": _int(item.get("media_id")),
        "title": clean_html(item.get("title")),
        "org_title": clean_html(item.get("org_title")),
        "desc": clean_html(item.get("desc"), collapse=False),
        "cover": _normalize_url(item.get("cover")),
        "url": _normalize_url(item.get("url") or item.get("goto_url")),
        "areas": _text(item.get("areas")),
        "cv": clean_html(item.get("cv"), collapse=False),
        "staff": clean_html(item.get("staff"), collapse=False),
        "ep_size": _int(item.get("ep_size")),
        "pubtime": _int(item.get("pubtime")),
        "pubtime_text": format_timestamp(item.get("pubtime")),
        "score": _opt_float(score_raw),
        "index_show": _text(item.get("index_show")),
        "styles": _text(item.get("styles")),
    }


_SEARCH_PARSERS["video"] = _search_video
_SEARCH_PARSERS["bili_user"] = _search_user
_SEARCH_PARSERS["media_bangumi"] = _search_bangumi


def parse_search(
    payload: Mapping[str, Any],
    search_type: str,
    *,
    limit: int | None = None,
) -> dict[str, Any]:
    """Parse /x/web-interface/wbi/search/type for video, bili_user or media_bangumi."""
    parser = _SEARCH_PARSERS.get(search_type)
    if parser is None:
        raise ValueError(f"未支持的搜索类型：{search_type}")
    data = _mapping(_mapping(payload).get("data"))
    raw = data.get("result")
    items = raw if isinstance(raw, list) else []
    parsed = [parser(item) for item in items if isinstance(item, Mapping)]
    return {
        "total": _int(data.get("numResults")),
        "page": _int(data.get("page"), 1),
        "pages": _int(data.get("numPages")),
        "page_size": _int(data.get("pagesize")),
        "items": _limit_items(parsed, limit),
    }


# ------------------------------------------------------------------------ replies


def parse_replies(payload: Mapping[str, Any], *, limit: int | None = None) -> dict[str, Any]:
    """Parse /x/v2/reply."""
    data = _mapping(_mapping(payload).get("data"))
    raw = data.get("replies")
    items = raw if isinstance(raw, list) else []
    parsed: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        member = _mapping(item.get("member"))
        content = _mapping(item.get("content"))
        level = _mapping(member.get("level_info"))
        parsed.append(
            {
                "rpid": _int(item.get("rpid")),
                "mid": _int(item.get("mid")),
                "uname": clean_html(member.get("uname")),
                "level": _int(level.get("current_level")),
                "like": _int(item.get("like")),
                "replies": _int(item.get("rcount")),
                "ctime": _int(item.get("ctime")),
                "ctime_text": format_timestamp(item.get("ctime")),
                "message": clean_html(content.get("message")),
            }
        )
    page = _mapping(data.get("page"))
    return {
        "count": _int(page.get("count")),
        "page": _int(page.get("num"), 1),
        "items": _limit_items(parsed, limit),
    }


# ---------------------------------------------------------------------- subtitles


def parse_subtitles(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Parse the `subtitle` block of /x/player/wbi/v2."""
    data = _mapping(_mapping(payload).get("data"))
    subtitle = _mapping(data.get("subtitle"))
    raw = subtitle.get("subtitles")
    items = raw if isinstance(raw, list) else []
    parsed: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        parsed.append(
            {
                "lan": _text(item.get("lan")),
                "lan_doc": _text(item.get("lan_doc")),
                "url": _normalize_url(item.get("subtitle_url")),
            }
        )
    return {
        "available": bool(parsed),
        "need_login": bool(data.get("need_login_subtitle")),
        "lan": _text(subtitle.get("lan")),
        "lan_doc": _text(subtitle.get("lan_doc")),
        "items": parsed,
    }


# ------------------------------------------------------------------------ popular


def parse_popular(payload: Mapping[str, Any], *, limit: int | None = None) -> dict[str, Any]:
    """Parse /x/web-interface/popular."""
    data = _mapping(_mapping(payload).get("data"))
    raw = data.get("list")
    items = raw if isinstance(raw, list) else []
    parsed: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        bvid = _text(item.get("bvid"))
        aid = _int(item.get("aid"))
        duration = _int(item.get("duration"))
        reason = _mapping(item.get("rcmd_reason"))
        parsed.append(
            {
                "aid": aid,
                "bvid": bvid,
                "title": clean_html(item.get("title")),
                "desc": clean_html(item.get("desc"), collapse=False),
                "pic": _normalize_url(item.get("pic")),
                "duration": duration,
                "duration_text": format_duration(duration),
                "pubdate": _int(item.get("pubdate")),
                "pubdate_text": format_timestamp(item.get("pubdate")),
                "tname": _text(item.get("tname")),
                "reason": clean_html(reason.get("content")),
                "owner": _owner(item.get("owner")),
                "stat": _stat(item.get("stat")),
                "url": _video_url(bvid, aid),
            }
        )
    return {"no_more": bool(data.get("no_more")), "items": _limit_items(parsed, limit)}


# --------------------------------------------------------------------------- user


def parse_user_profile(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Parse /x/space/wbi/acc/info or the /x/space/acc/info fallback."""
    data = _mapping(_mapping(payload).get("data"))
    official = _mapping(data.get("official") or data.get("Official"))
    vip = _mapping(data.get("vip"))
    vip_label = _mapping(vip.get("label"))
    live = _mapping(data.get("live_room"))
    mid = _int(data.get("mid"))
    return {
        "mid": mid,
        "name": clean_html(data.get("name")),
        "sex": _text(data.get("sex")),
        "level": _int(data.get("level")),
        "sign": clean_html(data.get("sign")),
        "face": _normalize_url(data.get("face")),
        "birthday": _text(data.get("birthday")),
        "fans": _opt_int(data.get("fans")),
        "attention": _opt_int(data.get("attention")),
        "archive_count": _opt_int(data.get("archive_count")),
        "article_count": _opt_int(data.get("article_count")),
        "official": (
            {
                "title": clean_html(official.get("title")),
                "desc": clean_html(official.get("desc")),
                "type": _int(official.get("type")),
            }
            if official
            else None
        ),
        "vip": (
            {
                "status": _int(vip.get("status")),
                "label": clean_html(vip_label.get("text")),
            }
            if vip
            else None
        ),
        "live_room": (
            {
                "roomid": _int(live.get("roomid")),
                "live_status": _int(
                    live.get("liveStatus") if "liveStatus" in live else live.get("live_status")
                ),
                "title": clean_html(live.get("title")),
                "url": _normalize_url(live.get("url")),
            }
            if live
            else None
        ),
        "url": f"https://space.bilibili.com/{mid}" if mid else "",
    }


def parse_user_videos(payload: Mapping[str, Any], *, limit: int | None = None) -> dict[str, Any]:
    """Parse /x/space/wbi/arc/search."""
    data = _mapping(_mapping(payload).get("data"))
    raw = _mapping(data.get("list")).get("vlist")
    items = raw if isinstance(raw, list) else []
    parsed: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        bvid = _text(item.get("bvid"))
        aid = _int(item.get("aid"))
        parsed.append(
            {
                "aid": aid,
                "bvid": bvid,
                "title": clean_html(item.get("title")),
                "desc": clean_html(item.get("description") or item.get("desc"), collapse=False),
                "pic": _normalize_url(item.get("pic")),
                "author": clean_html(item.get("author")),
                "mid": _int(item.get("mid")),
                "created": _int(item.get("created")),
                "created_text": format_timestamp(item.get("created")),
                "duration": _duration_seconds(item.get("length")),
                "duration_text": format_duration(item.get("length")),
                "play": _int(item.get("play")),
                "danmaku": _int(item.get("video_review")),
                "favorites": _int(item.get("favorites")),
                "comment": _int(item.get("comment")),
                "url": _video_url(bvid, aid),
            }
        )
    page = _mapping(data.get("page"))
    return {
        "count": _int(page.get("count")),
        "page": _int(page.get("pn"), 1),
        "items": _limit_items(parsed, limit),
    }


# --------------------------------------------------------------------------- feed


def _feed_archive(raw: object) -> dict[str, Any] | None:
    archive = _mapping(raw)
    if not archive:
        return None
    stat = _mapping(archive.get("stat"))
    bvid = _text(archive.get("bvid"))
    aid = _int(archive.get("aid"))
    return {
        "aid": aid,
        "bvid": bvid,
        "title": clean_html(archive.get("title")),
        "desc": clean_html(archive.get("desc"), collapse=False),
        "cover": _normalize_url(archive.get("cover")),
        "duration_text": _text(archive.get("duration_text")) or format_duration(archive.get("duration")),
        "play": _int(stat.get("play")),
        "danmaku": _int(stat.get("danmaku")),
        "reply": _int(stat.get("reply")),
        "url": _normalize_url(archive.get("jump_url")) or _video_url(bvid, aid),
    }


def _feed_images(major: Mapping[str, Any]) -> list[str]:
    raw = _mapping(major.get("draw")).get("items")
    items = raw if isinstance(raw, list) else []
    return [
        _normalize_url(_mapping(item).get("src")) for item in items if isinstance(item, Mapping)
    ]


def parse_feed(payload: Mapping[str, Any], *, limit: int | None = None) -> dict[str, Any]:
    """Parse /x/polymer/web-dynamic/v1/feed/all."""
    data = _mapping(_mapping(payload).get("data"))
    raw = data.get("items")
    items = raw if isinstance(raw, list) else []
    parsed: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        modules = _mapping(item.get("modules"))
        author = _mapping(modules.get("module_author"))
        dynamic = _mapping(modules.get("module_dynamic"))
        desc = _mapping(dynamic.get("desc"))
        major = _mapping(dynamic.get("major"))
        stat = _mapping(modules.get("module_stat"))
        basic = _mapping(item.get("basic"))
        archive = _feed_archive(major.get("archive"))
        parsed.append(
            {
                "id": _text(item.get("id_str") or item.get("id")),
                "type": _text(item.get("type")),
                "author": {
                    "mid": _int(author.get("mid")),
                    "name": clean_html(author.get("name")),
                    "face": _normalize_url(author.get("face")),
                },
                "pub_ts": _int(author.get("pub_ts")),
                "pub_time": _text(author.get("pub_time")) or format_timestamp(author.get("pub_ts")),
                "text": clean_html(desc.get("text"), collapse=False),
                "archive": archive,
                "images": _feed_images(major),
                "stat": {
                    "like": _int(_mapping(stat.get("like")).get("count")),
                    "comment": _int(_mapping(stat.get("comment")).get("count")),
                    "forward": _int(_mapping(stat.get("forward")).get("count")),
                },
                "url": (archive or {}).get("url") or _normalize_url(basic.get("jump_url")),
            }
        )
    return {
        "has_more": bool(data.get("has_more")),
        "offset": _text(data.get("offset")),
        "items": _limit_items(parsed, limit),
    }


# --------------------------------------------------------------------- favorites


def parse_favorite_folders(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Parse /x/v3/fav/folder/created/list-all."""
    data = _mapping(_mapping(payload).get("data"))
    raw = data.get("list")
    items = raw if isinstance(raw, list) else []
    parsed: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        mid = _int(item.get("mid"))
        fid = _int(item.get("fid"))
        parsed.append(
            {
                "id": _int(item.get("id")),
                "fid": fid,
                "mid": mid,
                "title": clean_html(item.get("title")),
                "intro": clean_html(item.get("intro"), collapse=False),
                "cover": _normalize_url(item.get("cover")),
                "media_count": _int(item.get("media_count")),
                "type": _int(item.get("type")),
                "ctime": _int(item.get("ctime")),
                "ctime_text": format_timestamp(item.get("ctime")),
                "mtime": _int(item.get("mtime")),
                "url": f"https://space.bilibili.com/{mid}/favlist?fid={fid}" if mid else "",
            }
        )
    return {"count": _int(data.get("count"), len(parsed)), "items": parsed}


def parse_favorite_resources(
    payload: Mapping[str, Any], *, limit: int | None = None
) -> dict[str, Any]:
    """Parse /x/v3/fav/resource/list."""
    data = _mapping(_mapping(payload).get("data"))
    info = _mapping(data.get("info"))
    raw = data.get("medias")
    items = raw if isinstance(raw, list) else []
    parsed: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        upper = _mapping(item.get("upper"))
        cnt = _mapping(item.get("cnt_info"))
        bvid = _text(item.get("bvid") or item.get("bv_id"))
        media_id = _int(item.get("id"))
        duration = _int(item.get("duration"))
        parsed.append(
            {
                "id": media_id,
                "bvid": bvid,
                "title": clean_html(item.get("title")),
                "intro": clean_html(item.get("intro"), collapse=False),
                "cover": _normalize_url(item.get("cover")),
                "duration": duration,
                "duration_text": format_duration(duration),
                "upper": {
                    "mid": _int(upper.get("mid")),
                    "name": clean_html(upper.get("name")),
                    "face": _normalize_url(upper.get("face")),
                },
                "play": _int(cnt.get("play")),
                "danmaku": _int(cnt.get("danmaku")),
                "reply": _int(cnt.get("reply")),
                "collect": _int(cnt.get("collect")),
                "pubtime": _int(item.get("pubtime")),
                "pubtime_text": format_timestamp(item.get("pubtime")),
                "fav_time": _int(item.get("fav_time")),
                "fav_time_text": format_timestamp(item.get("fav_time")),
                "url": _normalize_url(item.get("link")) or _video_url(bvid, media_id),
            }
        )
    return {
        "folder": (
            {
                "id": _int(info.get("id")),
                "title": clean_html(info.get("title")),
                "intro": clean_html(info.get("intro"), collapse=False),
                "cover": _normalize_url(info.get("cover")),
                "media_count": _int(info.get("media_count")),
            }
            if info
            else None
        ),
        "total": _int(data.get("total_count"), len(parsed)),
        "has_more": bool(data.get("has_more")),
        "items": _limit_items(parsed, limit),
    }


# ------------------------------------------------------------------- watch later


def parse_watch_later(payload: Mapping[str, Any], *, limit: int | None = None) -> dict[str, Any]:
    """Parse /x/v2/history/toview/web."""
    data = _mapping(_mapping(payload).get("data"))
    raw = data.get("list")
    items = raw if isinstance(raw, list) else []
    parsed: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        bvid = _text(item.get("bvid"))
        aid = _int(item.get("aid"))
        duration = _int(item.get("duration"))
        parsed.append(
            {
                "aid": aid,
                "bvid": bvid,
                "cid": _int(item.get("cid")),
                "title": clean_html(item.get("title")),
                "pic": _normalize_url(item.get("pic")),
                "duration": duration,
                "duration_text": format_duration(duration),
                "owner": _owner(item.get("owner")),
                "stat": _stat(item.get("stat")),
                "pubdate": _int(item.get("pubdate")),
                "pubdate_text": format_timestamp(item.get("pubdate")),
                "add_at": _int(item.get("add_at")),
                "add_at_text": format_timestamp(item.get("add_at")),
                "url": _video_url(bvid, aid),
            }
        )
    return {"count": _int(data.get("count"), len(parsed)), "items": _limit_items(parsed, limit)}


# ---------------------------------------------------------------------------- nav


def parse_nav(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Parse /x/web-interface/nav (anonymous responses carry code -101)."""
    data = _mapping(_mapping(payload).get("data"))
    level = _mapping(data.get("level_info"))
    return {
        "is_login": bool(data.get("isLogin")),
        "mid": _opt_int(data.get("mid")),
        "uname": clean_html(data.get("uname")),
        "level": _opt_int(level.get("current_level")),
        "wbi_keys": bool(_mapping(data.get("wbi_img")).get("img_url")),
    }
