"""Shared fixtures: synthetic Zhihu payloads and offline doubles.

No test touches the network or the real user config directory.
"""

from __future__ import annotations

import io
import json
import urllib.error
from typing import Any

import pytest

from zhihu_cli.config import Credentials

# --- synthetic payloads ----------------------------------------------------

HOT_APP: dict[str, Any] = {
    "data": [
        {
            "type": "hot_list_feed",
            "card_id": "Q_1001",
            "feed_specific": {"answer_count": 12},
            "target": {
                "title_area": {"text": "问题一"},
                "excerpt_area": {"text": "摘要一"},
                "image_area": {"url": "https://pic.example/1.jpg"},
                "metrics_area": {"text": "100 万热度"},
                "link": {"url": "https://www.zhihu.com/question/1001"},
            },
        },
        {
            "type": "hot_list_feed",
            "card_id": "A_2002",
            "target": {
                "title_area": {"text": "回答标题"},
                "excerpt_area": {"text": "摘要二"},
                "metrics_area": {"text": "50 万热度"},
                "link": {"url": "https://www.zhihu.com/question/1001/answer/2002"},
            },
        },
    ],
    "paging": {"is_end": True, "totals": 0, "next": ""},
    "fresh_text": "热榜已更新",
}

HOT_WEB: dict[str, Any] = {
    "data": [
        {
            "detail_text": "1234 万热度",
            "target": {
                "type": "answer",
                "id": 3003,
                "title": "网页标题",
                "excerpt": "网页摘要",
                "url": "https://www.zhihu.com/question/1/answer/3003",
                "answer_count": 7,
                "author": {"name": "作者甲", "url_token": "jia"},
            },
        }
    ],
    "paging": {"is_end": False, "totals": 50, "next": "https://www.zhihu.com/api/next"},
}

FEED: dict[str, Any] = {
    "data": [
        {
            "id": "0_1",
            "type": "feed",
            "verb": "ANSWER_VOTE_UP",
            "action_text": "赞同了回答",
            "created_time": 1700000000,
            "actor": {"name": "用户甲", "url_token": "jia", "headline": "签名"},
            "target": {
                "type": "answer",
                "id": 4004,
                "url": "https://www.zhihu.com/question/1/answer/4004",
                "excerpt": "回答摘要",
                "voteup_count": 12,
                "comment_count": 3,
                "author": {"name": "作者乙", "url_token": "yi"},
                "question": {"id": 1, "title": "问题标题"},
            },
        }
    ],
    "paging": {"is_end": True, "totals": 1, "next": ""},
}

SEARCH: dict[str, Any] = {
    "data": [
        {
            "type": "search_result",
            "object": {
                "type": "answer",
                "id": 5005,
                "title": '<em class="Highlight">知乎</em>搜索结果',
                "excerpt": "包含<em>关键词</em>的摘要",
                "url": "https://www.zhihu.com/question/1/answer/5005",
                "voteup_count": 8,
                "author": {"name": "作者丙"},
                "question": {"id": 1, "title": "<em>知乎</em>问题"},
            },
        }
    ],
    "paging": {"is_end": False, "totals": 100, "next": "https://www.zhihu.com/api/next"},
}

QUESTION: dict[str, Any] = {
    "id": 1001,
    "type": "question",
    "title": "问题标题",
    "detail": "<p>详细<strong>说明</strong></p>",
    "excerpt": "问题摘要",
    "answer_count": 12,
    "follower_count": 34,
    "visit_count": 5678,
    "comment_count": 5,
    "created": 1700000000,
    "updated_time": 1700000100,
    "topics": [{"id": 1, "name": "话题一"}, {"id": 2, "name": "话题二"}],
    "author": {"name": "提问者", "url_token": "asker"},
    "url": "https://www.zhihu.com/question/1001",
}

ANSWER: dict[str, Any] = {
    "id": 4004,
    "type": "answer",
    "url": "https://www.zhihu.com/question/1001/answer/4004",
    "content": "<p>正文段落</p><ul><li>要点</li></ul>",
    "excerpt": "回答摘要",
    "voteup_count": 12,
    "comment_count": 3,
    "created_time": 1700000000,
    "updated_time": 1700000200,
    "author": {"name": "作者乙", "url_token": "yi", "headline": "签名"},
    "question": {"id": 1001, "title": "问题标题"},
}

ANSWERS: dict[str, Any] = {
    "data": [ANSWER],
    "paging": {"is_end": False, "totals": 2, "next": "https://www.zhihu.com/api/next"},
}

ARTICLE: dict[str, Any] = {
    "id": 6006,
    "type": "article",
    "title": "文章标题",
    "content": "<h2>小节</h2><p>正文</p>",
    "excerpt": "文章摘要",
    "author": {"name": "作者丁"},
    "created": 1700000000,
    "updated": 1700000300,
    "voteup_count": 20,
    "comment_count": 4,
    "url": "https://zhuanlan.zhihu.com/p/6006",
    "topics": [{"name": "话题三"}],
    "column": {"id": 77, "title": "专栏名", "url": "https://zhuanlan.zhihu.com/c/77"},
}

COLLECTION: dict[str, Any] = {
    "id": 7007,
    "title": "收藏夹标题",
    "description": "收藏夹说明",
    "answer_count": 5,
    "follower_count": 6,
    "created": 1700000000,
    "updated": 1700000400,
    "creator": {"name": "创建者", "url_token": "creator"},
    "is_public": True,
}

COLLECTION_ITEMS: dict[str, Any] = {
    "data": [
        {"type": "answer", "content": ANSWER},
        {"type": "article", "content": ARTICLE},
    ],
    "paging": {"is_end": True, "totals": 2, "next": ""},
}

COLLECTIONS: dict[str, Any] = {
    "data": [
        {
            "id": 7007,
            "title": "收藏夹标题",
            "description": "收藏夹说明",
            "answer_count": 5,
            "follower_count": 6,
            "url": "https://www.zhihu.com/collection/7007",
        }
    ],
    "paging": {"is_end": True, "totals": 1, "next": ""},
}

# --- offline HTTP doubles --------------------------------------------------


class FakeResponse:
    """Minimal stand-in for the object returned by urlopen."""

    def __init__(
        self,
        *,
        status: int = 200,
        body: bytes = b"{}",
        url: str = "https://www.zhihu.com/api",
        content_type: str = "application/json",
    ) -> None:
        self.status = status
        self._body = body
        self._url = url
        self.headers = {"Content-Type": content_type}

    def read(self) -> bytes:
        return self._body

    def geturl(self) -> str:
        return self._url

    def getcode(self) -> int:
        return self.status

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


def make_opener(
    *,
    status: int = 200,
    payload: Any = None,
    body: bytes | None = None,
    url: str = "https://www.zhihu.com/api",
    content_type: str = "application/json",
    error: Exception | None = None,
) -> tuple[Any, list[Any]]:
    """Return (opener, captured_requests) for ZhihuClient(opener=...)."""
    raw = body if body is not None else json.dumps(payload if payload is not None else {}).encode()
    requests: list[Any] = []

    def opener(request: Any, timeout: float | None = None) -> FakeResponse:
        requests.append(request)
        if error is not None:
            raise error
        if status >= 400:
            raise urllib.error.HTTPError(
                request.full_url,
                status,
                "error",
                {"Content-Type": content_type},
                io.BytesIO(raw),
            )
        return FakeResponse(status=status, body=raw, url=url, content_type=content_type)

    return opener, requests


class FakeClient:
    """Offline stand-in for ZhihuClient, recording calls and injecting errors."""

    def __init__(
        self,
        credentials: Credentials | None = None,
        *,
        errors: dict[str, Exception] | None = None,
        **kwargs: Any,
    ) -> None:
        self.credentials = credentials or Credentials()
        self.errors = errors or {}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def _respond(self, name: str, payload: Any, **kwargs: Any) -> Any:
        self.calls.append((name, kwargs))
        error = self.errors.get(name)
        if error is not None:
            raise error
        return payload

    def fetch_hot(self, *, limit: int = 20) -> Any:
        return self._respond("hot", HOT_APP, limit=limit)

    def fetch_feed(self, *, limit: int = 20, offset: int = 0) -> Any:
        return self._respond("feed", FEED, limit=limit, offset=offset)

    def fetch_search(
        self, query: str, *, search_type: str = "general", limit: int = 20, offset: int = 0
    ) -> Any:
        return self._respond(
            "search", SEARCH, query=query, search_type=search_type, limit=limit, offset=offset
        )

    def fetch_question(self, question_id: int) -> Any:
        return self._respond("question", QUESTION, question_id=question_id)

    def fetch_question_answers(
        self, question_id: int, *, limit: int = 20, offset: int = 0, sort_by: str = "default"
    ) -> Any:
        return self._respond(
            "answers",
            ANSWERS,
            question_id=question_id,
            limit=limit,
            offset=offset,
            sort_by=sort_by,
        )

    def fetch_answer(self, answer_id: int) -> Any:
        return self._respond("answer", ANSWER, answer_id=answer_id)

    def fetch_article(self, article_id: int) -> Any:
        return self._respond("article", ARTICLE, article_id=article_id)

    def fetch_collection(self, collection_id: int) -> Any:
        return self._respond("collection", COLLECTION, collection_id=collection_id)

    def fetch_collection_items(self, collection_id: int, *, limit: int = 20, offset: int = 0) -> Any:
        return self._respond(
            "collection_items", COLLECTION_ITEMS, collection_id=collection_id, limit=limit, offset=offset
        )

    @property
    def authenticated(self) -> bool:
        return self.credentials.configured

    def fetch_my_collections(self, *, limit: int = 20, offset: int = 0) -> Any:
        return self._respond("my_collections", COLLECTIONS, limit=limit, offset=offset)

    def vote_answer(self, answer_id: int, vote_type: str) -> Any:
        return self._respond(
            "vote",
            {"voting": 1 if vote_type == "up" else (-1 if vote_type == "down" else 0), "voteup_count": 13},
            answer_id=answer_id,
            vote_type=vote_type,
        )

    def thank_answer(self, answer_id: int, *, undo: bool = False) -> Any:
        return self._respond(
            "thank",
            {"is_thanked": not undo},
            answer_id=answer_id,
            undo=undo,
        )

    def add_to_collection(
        self, collection_id: int, content_id: int, *, content_type: str = "answer"
    ) -> Any:
        return self._respond(
            "collect_add",
            {"success": True},
            collection_id=collection_id,
            content_id=content_id,
            content_type=content_type,
        )

    def remove_from_collection(
        self, collection_id: int, content_id: int, *, content_type: str = "answer"
    ) -> Any:
        return self._respond(
            "collect_remove",
            {},
            collection_id=collection_id,
            content_id=content_id,
            content_type=content_type,
        )

    def follow_member(self, url_token: str) -> Any:
        return self._respond("follow", {"is_following": True}, url_token=url_token)

    def unfollow_member(self, url_token: str) -> Any:
        return self._respond("unfollow", {"is_following": False}, url_token=url_token)


# --- fixtures --------------------------------------------------------------


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    """Keep every test away from the real config dir and env credentials."""
    config_dir = tmp_path / "zhihu-cli-config"
    monkeypatch.setenv("ZHIHU_CLI_CONFIG_DIR", str(config_dir))
    for name in (
        "ZHIHU_CLI_Z_C0",
        "ZHIHU_CLI_D_C0",
        "ZHIHU_CLI_XSRF",
        "ZHIHU_CLI_COOKIE",
        "ZHIHU_CLI_TIMEOUT",
        "ZHIHU_CLI_USER_AGENT",
        "ZHIHU_CLI_DEBUG",
        "ZHIHU_CLI_BROWSER",
        "ZHIHU_CLI_MIN_WRITE_INTERVAL",
    ):
        monkeypatch.delenv(name, raising=False)
    return config_dir


@pytest.fixture
def install_client(monkeypatch):
    """Install FakeClient into zhihu_cli.cli and expose the created instance."""

    holder: dict[str, FakeClient] = {}

    def install(*, errors: dict[str, Exception] | None = None) -> dict[str, FakeClient]:
        def factory(credentials: Credentials | None = None, **kwargs: Any) -> FakeClient:
            client = FakeClient(credentials, errors=errors)
            holder["client"] = client
            return client

        monkeypatch.setattr("zhihu_cli.cli.ZhihuClient", factory)
        return holder

    return install


@pytest.fixture
def run_cli(capsys):
    """Run the CLI in-process and return (exit_code, stdout, stderr)."""

    def run(*argv: str) -> tuple[int, str, str]:
        from zhihu_cli.cli import main

        code = main(list(argv))
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    return run
