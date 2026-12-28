"""Parsers: id extraction plus every endpoint payload shape."""

from __future__ import annotations

import pytest
from conftest import (
    ANSWER,
    ANSWERS,
    ARTICLE,
    COLLECTION,
    COLLECTION_ITEMS,
    COLLECTIONS,
    FEED,
    HOT_APP,
    HOT_WEB,
    QUESTION,
    SEARCH,
)

from zhihu_cli.errors import ApiError, InvalidArgumentError
from zhihu_cli.parsers import (
    canonical_url,
    extract_id,
    normalize_object,
    parse_answer,
    parse_answers,
    parse_article,
    parse_collection,
    parse_collection_items,
    parse_collections,
    parse_feed,
    parse_hot,
    parse_question,
    parse_search,
)


@pytest.mark.parametrize(
    ("raw", "kind", "expected"),
    [
        ("1001", "question", 1001),
        (" 1001 ", "question", 1001),
        ("https://www.zhihu.com/question/1001", "question", 1001),
        ("www.zhihu.com/question/1001", "question", 1001),
        ("https://www.zhihu.com/question/1001/answer/4004", "question", 1001),
        ("https://www.zhihu.com/question/1001/answer/4004", "answer", 4004),
        ("https://www.zhihu.com/answer/4004", "answer", 4004),
        ("https://zhuanlan.zhihu.com/p/6006", "article", 6006),
        ("https://www.zhihu.com/p/6006", "article", 6006),
        ("https://www.zhihu.com/collection/7007", "collection", 7007),
        ("https://www.zhihu.com/question/1001?utm_source=x", "question", 1001),
    ],
)
def test_extract_id(raw, kind, expected):
    assert extract_id(raw, kind) == expected


@pytest.mark.parametrize(
    ("raw", "kind"),
    [
        ("", "question"),
        ("   ", "question"),
        ("https://www.zhihu.com/people/someone", "question"),
        ("abc", "answer"),
    ],
)
def test_extract_id_rejects_bad_input(raw, kind):
    with pytest.raises(InvalidArgumentError):
        extract_id(raw, kind)


def test_extract_id_rejects_unknown_kind():
    with pytest.raises(InvalidArgumentError):
        extract_id("1001", "topic")


def test_canonical_url():
    assert canonical_url("question", 1) == "https://www.zhihu.com/question/1"
    assert canonical_url("answer", 2) == "https://www.zhihu.com/answer/2"
    assert canonical_url("article", 3) == "https://zhuanlan.zhihu.com/p/3"
    assert canonical_url("collection", 4) == "https://www.zhihu.com/collection/4"
    assert canonical_url("question", None) is None
    assert canonical_url("topic", 5) is None


def test_parse_hot_app_shape():
    parsed = parse_hot(HOT_APP)
    assert parsed["count"] == 2
    assert parsed["fresh_text"] == "热榜已更新"

    first, second = parsed["items"]
    assert first["rank"] == 1
    assert first["title"] == "问题一"
    assert first["excerpt"] == "摘要一"
    assert first["hot"] == "100 万热度"
    assert first["answer_count"] == 12
    assert first["type"] == "question"
    assert first["id"] == 1001
    assert first["url"] == "https://www.zhihu.com/question/1001"

    assert second["rank"] == 2
    assert second["type"] == "answer"
    assert second["id"] == 2002
    assert second["answer_count"] is None


def test_parse_hot_web_shape():
    parsed = parse_hot(HOT_WEB)
    item = parsed["items"][0]
    assert item["hot"] == "1234 万热度"
    assert item["title"] == "网页标题"
    assert item["type"] == "answer"
    assert item["id"] == 3003
    assert item["answer_count"] == 7
    assert parsed["paging"]["is_end"] is False
    assert parsed["paging"]["totals"] == 50


def test_parse_hot_skips_non_dict_items():
    parsed = parse_hot({"data": [None, "x", {"target": {}}]})
    assert parsed["count"] == 1
    assert parsed["items"][0]["title"] is None
    assert parsed["items"][0]["url"] is None


def test_parse_feed():
    parsed = parse_feed(FEED)
    item = parsed["items"][0]
    assert item["verb"] == "ANSWER_VOTE_UP"
    assert item["action_text"] == "赞同了回答"
    assert item["created_time"] == "2023-11-14T22:13:20+00:00"
    assert item["actor"]["name"] == "用户甲"
    assert item["actor"]["url"] == "https://www.zhihu.com/people/jia"

    target = item["target"]
    assert target["type"] == "answer"
    assert target["id"] == 4004
    assert target["title"] == "问题标题"
    assert target["voteup_count"] == 12
    assert target["author"]["name"] == "作者乙"
    assert parsed["paging"]["is_end"] is True


def test_parse_search_strips_highlights():
    parsed = parse_search(SEARCH)
    item = parsed["items"][0]
    assert "<em" not in item["title"]
    assert "<em" not in item["excerpt"]
    assert "知乎" in item["title"]
    assert item["type"] == "answer"
    assert item["id"] == 5005
    assert parsed["paging"]["totals"] == 100


def test_parse_question():
    parsed = parse_question(QUESTION)
    assert parsed["id"] == 1001
    assert parsed["title"] == "问题标题"
    assert parsed["detail_text"] == "详细**说明**"
    assert parsed["answer_count"] == 12
    assert parsed["follower_count"] == 34
    assert parsed["visit_count"] == 5678
    assert parsed["topics"] == ["话题一", "话题二"]
    assert parsed["author"]["name"] == "提问者"
    assert parsed["created_time"] == "2023-11-14T22:13:20+00:00"


def test_parse_answers_without_body():
    parsed = parse_answers(ANSWERS)
    item = parsed["items"][0]
    assert item["id"] == 4004
    assert item["title"] == "问题标题"
    assert item["question"]["id"] == 1001
    assert "content_text" not in item
    assert parsed["paging"]["totals"] == 2


def test_parse_answers_with_body():
    item = parse_answers(ANSWERS, with_body=True)["items"][0]
    assert item["content_text"] == "正文段落\n\n- 要点"


def test_parse_answer():
    parsed = parse_answer(ANSWER)
    assert parsed["id"] == 4004
    assert parsed["content_text"] == "正文段落\n\n- 要点"
    assert parsed["author"]["name"] == "作者乙"
    assert parsed["voteup_count"] == 12
    assert parsed["updated_time"] == "2023-11-14T22:16:40+00:00"


def test_parse_article():
    parsed = parse_article(ARTICLE)
    assert parsed["id"] == 6006
    assert parsed["title"] == "文章标题"
    assert parsed["content_text"] == "## 小节\n\n正文"
    assert parsed["topics"] == ["话题三"]
    assert parsed["column"] == {
        "id": 77,
        "title": "专栏名",
        "url": "https://zhuanlan.zhihu.com/c/77",
    }


def test_parse_collection():
    parsed = parse_collection(COLLECTION)
    assert parsed["type"] == "collection"
    assert parsed["id"] == 7007
    assert parsed["title"] == "收藏夹标题"
    assert parsed["description"] == "收藏夹说明"
    assert parsed["answer_count"] == 5
    assert parsed["is_public"] is True
    assert parsed["author"]["name"] == "创建者"
    assert parsed["url"] == "https://www.zhihu.com/collection/7007"


def test_parse_collection_items_unwraps_content():
    parsed = parse_collection_items(COLLECTION_ITEMS)
    assert parsed["count"] == 2
    assert parsed["items"][0]["type"] == "answer"
    assert parsed["items"][0]["id"] == 4004
    assert parsed["items"][1]["type"] == "article"
    assert parsed["items"][1]["id"] == 6006


def test_parse_collections():
    parsed = parse_collections(COLLECTIONS)
    item = parsed["items"][0]
    assert item["type"] == "collection"
    assert item["id"] == 7007
    assert item["url"] == "https://www.zhihu.com/collection/7007"


def test_normalize_object_ignores_non_dict():
    assert normalize_object("x") is None
    assert normalize_object(None) is None


@pytest.mark.parametrize(
    "parser",
    [
        parse_hot,
        parse_feed,
        parse_search,
        parse_answers,
        parse_collection_items,
        parse_collections,
    ],
)
def test_list_parsers_reject_non_object_payload(parser):
    with pytest.raises(ApiError):
        parser([1, 2, 3])


def test_list_parsers_reject_non_list_data():
    with pytest.raises(ApiError):
        parse_hot({"data": {"nope": 1}})


@pytest.mark.parametrize("parser", [parse_question, parse_answer, parse_article, parse_collection])
@pytest.mark.parametrize("payload", [{}, None, []])
def test_object_parsers_reject_unusable_payload(parser, payload):
    with pytest.raises(ApiError):
        parser(payload)
