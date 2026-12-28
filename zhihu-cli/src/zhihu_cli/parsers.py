"""Response parsers for Zhihu API payloads.

Pure functions: they take already decoded JSON and return plain, JSON
serialisable dicts. All markup goes through `formatting`: `<em>` search
highlights are stripped, answer / article bodies become plain text.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

from zhihu_cli.errors import ApiError, InvalidArgumentError
from zhihu_cli.formatting import clean_highlight, format_timestamp, html_to_text

ID_KINDS = ("question", "answer", "article", "collection")

_DIGITS_RE = re.compile(r"^\d+$")
_URL_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_PEOPLE_URL_RE = re.compile(r"/(?:people|org)/([A-Za-z0-9][A-Za-z0-9_-]{0,127})(?:/|$)")

# Zhihu URL shapes: /question/1, /questions/1, /question/1/answer/2,
# /answer/2, /p/3 (zhuanlan), /articles/3, /collection/4, /collections/4.
_URL_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    "question": (re.compile(r"/questions?/(\d+)"),),
    "answer": (re.compile(r"/answers?/(\d+)"),),
    "article": (re.compile(r"/(?:p|articles?)/(\d+)"),),
    "collection": (re.compile(r"/collections?/(\d+)"),),
}
COLLECT_CONTENT_TYPES = ("answer", "article")
COMMENT_TARGET_TYPES = ("answer", "article")

_CARD_PREFIXES = {
    "q": "question",
    "a": "answer",
    "p": "article",
    "c": "collection",
    "t": "topic",
}

_CONTENT_TYPES = frozenset({"answer", "article", "question", "collection", "pin"})


def extract_id(raw: str, kind: str) -> int:
    """Extract a Zhihu object id from a bare id or any matching Zhihu URL."""
    if kind not in ID_KINDS:
        raise InvalidArgumentError(f"未知的 ID 类型：{kind}")
    text = (raw or "").strip()
    if not text:
        raise InvalidArgumentError(f"缺少 {kind} 的 ID 或链接。")
    if _DIGITS_RE.match(text):
        return int(text)

    parsed = urlparse(text if "://" in text else f"https://{text}")
    for pattern in _URL_PATTERNS[kind]:
        match = pattern.search(parsed.path or "")
        if match:
            return int(match.group(1))
    raise InvalidArgumentError(
        f"无法从 {text!r} 解析出 {kind} ID，请传入纯数字 ID 或对应的知乎链接。"
    )


def extract_url_token(raw: str) -> str:
    """Extract a Zhihu member url_token from a bare token or profile URL."""
    text = (raw or "").strip()
    if not text:
        raise InvalidArgumentError("缺少用户 url_token 或个人主页链接。")
    if _URL_TOKEN_RE.match(text):
        return text

    parsed = urlparse(text if "://" in text else f"https://{text}")
    match = _PEOPLE_URL_RE.search(parsed.path or "")
    if match:
        return match.group(1)
    raise InvalidArgumentError(
        f"无法从 {text!r} 解析出合法的用户 url_token，请传入纯 url_token 或知乎主页链接。"
    )


def extract_collect_target(raw: str, explicit_type: str | None = None) -> tuple[str, int]:
    """Resolve (content_type, content_id) for collect add/remove."""
    text = (raw or "").strip()
    if not text:
        raise InvalidArgumentError("缺少要收藏的内容 ID 或链接。")

    if explicit_type is not None and explicit_type not in COLLECT_CONTENT_TYPES:
        raise InvalidArgumentError(
            f"不支持的收藏内容类型：{explicit_type}，仅支持 answer 或 article。"
        )

    if _DIGITS_RE.match(text):
        return (explicit_type or "answer", int(text))

    parsed = urlparse(text if "://" in text else f"https://{text}")
    path = parsed.path or ""
    detected_kind: str | None = None
    detected_id: int | None = None
    for kind in COLLECT_CONTENT_TYPES:
        for pattern in _URL_PATTERNS[kind]:
            match = pattern.search(path)
            if match:
                detected_kind = kind
                detected_id = int(match.group(1))
                break
        if detected_kind is not None:
            break

    if detected_kind is None or detected_id is None:
        raise InvalidArgumentError(
            f"无法从 {text!r} 解析出回答或文章 ID，请传入纯数字 ID 或对应的知乎链接。"
        )
    if explicit_type is not None and explicit_type != detected_kind:
        raise InvalidArgumentError(
            f"链接类型为 {detected_kind}，与显式指定的 --type {explicit_type} 不一致。"
        )
    return (detected_kind, detected_id)


def extract_comment_target(kind: str, raw: str) -> tuple[str, int]:
    """Validate comment target kind (answer|article) and extract its numeric ID."""
    normalized_kind = (kind or "").strip().lower()
    if normalized_kind not in COMMENT_TARGET_TYPES:
        raise InvalidArgumentError(
            f"不支持的评论目标类型：{kind!r}，仅支持 answer 或 article。"
        )
    return (normalized_kind, extract_id(raw, normalized_kind))


def canonical_url(kind: str, object_id: int | None) -> str | None:
    """Build the canonical web URL for an object id."""
    if object_id is None:
        return None
    if kind == "question":
        return f"https://www.zhihu.com/question/{object_id}"
    if kind == "answer":
        return f"https://www.zhihu.com/answer/{object_id}"
    if kind == "article":
        return f"https://zhuanlan.zhihu.com/p/{object_id}"
    if kind == "collection":
        return f"https://www.zhihu.com/collection/{object_id}"
    return None


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    text = str(value).strip()
    return int(text) if _DIGITS_RE.match(text) else None


def _clean(value: Any) -> str | None:
    """Strip highlight / HTML markup from a short text field."""
    if not isinstance(value, str):
        return None
    return clean_highlight(value) or None


def _area_text(value: Any) -> str | None:
    """Read `{"text": ...}` areas used by the app hot-list API."""
    if isinstance(value, dict):
        return _clean(value.get("text"))
    return _clean(value)


def _area_url(value: Any) -> str | None:
    """Read `{"url": ...}` areas used by the app hot-list API."""
    if isinstance(value, dict):
        value = value.get("url")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _author(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    name = _clean(value.get("name"))
    token = value.get("url_token")
    token = token.strip() if isinstance(token, str) and token.strip() else None
    if not name and not token:
        return None
    return {
        "name": name,
        "url_token": token,
        "headline": _clean(value.get("headline")),
        "url": _area_url(value.get("url")) or (f"https://www.zhihu.com/people/{token}" if token else None),
        "avatar_url": _area_url(value.get("avatar_url")),
    }


def _topics(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    names: list[str] = []
    for item in value:
        if isinstance(item, dict):
            name = _clean(item.get("name"))
            if name:
                names.append(name)
    return names


def _paging(payload: Any) -> dict[str, Any]:
    raw = payload.get("paging") if isinstance(payload, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    return {
        "is_end": raw.get("is_end") if isinstance(raw.get("is_end"), bool) else None,
        "totals": _as_int(raw.get("totals")),
        "next": raw.get("next") or None,
    }


def _data_list(payload: Any) -> list[Any]:
    if not isinstance(payload, dict):
        raise ApiError("知乎响应格式异常：缺少 JSON 对象。")
    data = payload.get("data")
    if data is None:
        return []
    if not isinstance(data, list):
        raise ApiError("知乎响应格式异常：data 不是数组。")
    return data


def _require_dict(payload: Any, what: str) -> dict[str, Any]:
    if not isinstance(payload, dict) or not payload:
        raise ApiError(f"知乎返回的 {what} 数据为空或格式异常。")
    return payload


def _split_card_id(card_id: Any) -> tuple[str | None, int | None]:
    if not isinstance(card_id, str) or "_" not in card_id:
        return None, None
    prefix, _, rest = card_id.partition("_")
    return _CARD_PREFIXES.get(prefix.lower()), _as_int(rest)


def normalize_object(obj: Any, *, with_body: bool = False) -> dict[str, Any] | None:
    """Normalise one answer / article / question / user / collection object."""
    if not isinstance(obj, dict):
        return None
    inner = obj.get("content")
    if isinstance(inner, dict) and str(obj.get("type") or "").lower() in _CONTENT_TYPES:
        obj = inner

    ctype = str(obj.get("type") or "").lower() or None
    object_id = _as_int(obj.get("id"))
    result: dict[str, Any] = {
        "type": ctype,
        "id": object_id,
        "title": _clean(obj.get("title")),
        "excerpt": _clean(obj.get("excerpt")),
        "url": _area_url(obj.get("url")) or canonical_url(ctype, object_id),
        "author": _author(obj.get("author") or obj.get("creator")),
        "voteup_count": _as_int(obj.get("voteup_count")),
        "comment_count": _as_int(obj.get("comment_count")),
        "created_time": format_timestamp(obj.get("created_time") or obj.get("created")),
        "updated_time": format_timestamp(obj.get("updated_time") or obj.get("updated")),
    }

    question = obj.get("question")
    if isinstance(question, dict):
        question_id = _as_int(question.get("id"))
        result["question"] = {
            "id": question_id,
            "title": _clean(question.get("title")),
            "url": _area_url(question.get("url")) or canonical_url("question", question_id),
        }
        if not result["title"]:
            result["title"] = result["question"]["title"]

    if ctype == "question":
        result["answer_count"] = _as_int(obj.get("answer_count"))
        result["follower_count"] = _as_int(obj.get("follower_count"))
        result["visit_count"] = _as_int(obj.get("visit_count"))
    elif ctype in ("people", "user"):
        result["name"] = _clean(obj.get("name"))
        result["headline"] = _clean(obj.get("headline"))
        result["url_token"] = obj.get("url_token") or None
        result["follower_count"] = _as_int(obj.get("follower_count"))
    elif ctype == "topic":
        result["name"] = _clean(obj.get("name"))
    elif ctype == "collection":
        result["description"] = _clean(obj.get("description"))
        result["answer_count"] = _as_int(obj.get("answer_count"))
        result["follower_count"] = _as_int(obj.get("follower_count"))
        result["is_public"] = obj.get("is_public") if isinstance(obj.get("is_public"), bool) else None

    topics = _topics(obj.get("topics"))
    if topics:
        result["topics"] = topics

    column = obj.get("column")
    if isinstance(column, dict):
        result["column"] = {
            "id": _as_int(column.get("id")),
            "title": _clean(column.get("title")),
            "url": _area_url(column.get("url")),
        }

    if with_body:
        body = obj.get("content") if isinstance(obj.get("content"), str) else None
        detail = obj.get("detail") if isinstance(obj.get("detail"), str) else None
        result["content_text"] = html_to_text(body or detail) or None

    return result


def parse_hot(payload: Any) -> dict[str, Any]:
    """Parse the hot list (app API areas and web API `detail_text` shapes)."""
    items: list[dict[str, Any]] = []
    for index, item in enumerate(_data_list(payload), start=1):
        if not isinstance(item, dict):
            continue
        target = item.get("target") if isinstance(item.get("target"), dict) else {}
        card_type, card_object_id = _split_card_id(item.get("card_id"))
        ctype = str(target.get("type") or "").lower() or card_type
        object_id = _as_int(target.get("id"))
        if object_id is None:
            object_id = card_object_id

        feed_specific = item.get("feed_specific") if isinstance(item.get("feed_specific"), dict) else {}
        answer_count = _as_int(feed_specific.get("answer_count"))
        if answer_count is None:
            answer_count = _as_int(target.get("answer_count"))

        items.append(
            {
                "rank": index,
                "title": _area_text(target.get("title_area")) or _clean(target.get("title")),
                "excerpt": _area_text(target.get("excerpt_area")) or _clean(target.get("excerpt")),
                "url": _area_url(target.get("link")) or _area_url(target.get("url")) or canonical_url(ctype, object_id),
                "hot": _area_text(target.get("metrics_area")) or _clean(item.get("detail_text")),
                "answer_count": answer_count,
                "type": ctype,
                "id": object_id,
            }
        )

    fresh_text = _clean(payload.get("fresh_text")) if isinstance(payload, dict) else None
    return {
        "items": items,
        "count": len(items),
        "fresh_text": fresh_text,
        "paging": _paging(payload),
    }


def parse_feed(payload: Any) -> dict[str, Any]:
    """Parse `/api/v3/moments` timeline items."""
    items: list[dict[str, Any]] = []
    for item in _data_list(payload):
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id")
        items.append(
            {
                "id": raw_id if isinstance(raw_id, str | int) and not isinstance(raw_id, bool) else None,
                "verb": item.get("verb") or None,
                "action_text": _clean(item.get("action_text")),
                "created_time": format_timestamp(item.get("created_time")),
                "actor": _author(item.get("actor")),
                "target": normalize_object(item.get("target")),
            }
        )
    return {"items": items, "count": len(items), "paging": _paging(payload)}


def parse_search(payload: Any) -> dict[str, Any]:
    """Parse `/api/v4/search_v3` results, removing `<em>` highlights."""
    items: list[dict[str, Any]] = []
    for item in _data_list(payload):
        if not isinstance(item, dict):
            continue
        obj = item.get("object") if isinstance(item.get("object"), dict) else item
        normalized = normalize_object(obj)
        if normalized is not None:
            items.append(normalized)
    return {"items": items, "count": len(items), "paging": _paging(payload)}


def parse_question(payload: Any) -> dict[str, Any]:
    """Parse `/api/v4/questions/{id}`."""
    data = _require_dict(payload, "问题")
    question_id = _as_int(data.get("id"))
    return {
        "id": question_id,
        "title": _clean(data.get("title")),
        "detail_text": html_to_text(data.get("detail")) or None,
        "excerpt": _clean(data.get("excerpt")),
        "url": _area_url(data.get("url")) or canonical_url("question", question_id),
        "answer_count": _as_int(data.get("answer_count")),
        "follower_count": _as_int(data.get("follower_count")),
        "visit_count": _as_int(data.get("visit_count")),
        "comment_count": _as_int(data.get("comment_count")),
        "created_time": format_timestamp(data.get("created")),
        "updated_time": format_timestamp(data.get("updated_time")),
        "topics": _topics(data.get("topics")),
        "author": _author(data.get("author")),
    }


def parse_answers(payload: Any, *, with_body: bool = False) -> dict[str, Any]:
    """Parse `/api/v4/questions/{id}/answers`."""
    items: list[dict[str, Any]] = []
    for item in _data_list(payload):
        normalized = normalize_object(item, with_body=with_body)
        if normalized is not None:
            items.append(normalized)
    return {"items": items, "count": len(items), "paging": _paging(payload)}


def parse_answer(payload: Any) -> dict[str, Any]:
    """Parse `/api/v4/answers/{id}` including the full body text."""
    data = _require_dict(payload, "回答")
    normalized = normalize_object(data, with_body=True)
    if normalized is None:  # pragma: no cover - _require_dict guarantees a dict
        raise ApiError("知乎返回的回答数据格式异常。")
    return normalized


def parse_article(payload: Any) -> dict[str, Any]:
    """Parse `/api/v4/articles/{id}` including the full body text."""
    data = _require_dict(payload, "文章")
    normalized = normalize_object(data, with_body=True)
    if normalized is None:  # pragma: no cover - _require_dict guarantees a dict
        raise ApiError("知乎返回的文章数据格式异常。")
    return normalized


def parse_collection(payload: Any) -> dict[str, Any]:
    """Parse `/api/v4/collections/{id}` metadata."""
    data = _require_dict(payload, "收藏夹")
    normalized = normalize_object({**data, "type": data.get("type") or "collection"})
    if normalized is None:  # pragma: no cover - _require_dict guarantees a dict
        raise ApiError("知乎返回的收藏夹数据格式异常。")
    return normalized


def parse_collection_items(payload: Any) -> dict[str, Any]:
    """Parse `/api/v4/collections/{id}/items`."""
    items: list[dict[str, Any]] = []
    for item in _data_list(payload):
        normalized = normalize_object(item)
        if normalized is not None:
            items.append(normalized)
    return {"items": items, "count": len(items), "paging": _paging(payload)}


def parse_collections(payload: Any) -> dict[str, Any]:
    """Parse a collection list such as `/api/v4/people/self/collections`."""
    items: list[dict[str, Any]] = []
    for item in _data_list(payload):
        if not isinstance(item, dict):
            continue
        normalized = normalize_object({**item, "type": item.get("type") or "collection"})
        if normalized is not None:
            items.append(normalized)
    return {"items": items, "count": len(items), "paging": _paging(payload)}
