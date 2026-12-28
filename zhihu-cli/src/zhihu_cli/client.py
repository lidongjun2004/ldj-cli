"""HTTP client for Zhihu's JSON endpoints (read + guarded lightweight write).

Read endpoints strictly issue GET requests. Lightweight write endpoints
(vote, thank, collect add/remove, follow/unfollow) issue POST / DELETE to
https://www.zhihu.com with Cookie + x-xsrftoken headers. Zhihu's error bodies
are mapped onto the `errors` hierarchy so callers can branch on `AUTH_REQUIRED`,
`AUTH_EXPIRED` and `RISK_CONTROL` without parsing Chinese messages.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from zhihu_cli import __version__
from zhihu_cli.config import Credentials
from zhihu_cli.errors import (
    ApiError,
    AuthExpiredError,
    AuthRequiredError,
    InvalidArgumentError,
    NetworkError,
    NotFoundError,
    RiskControlError,
    ZhihuCLIError,
)

WEB_BASE = "https://www.zhihu.com"
API_BASE = "https://api.zhihu.com"

DEFAULT_TIMEOUT = 15.0
READ_METHODS = frozenset({"GET"})
WRITE_METHODS = frozenset({"POST", "DELETE"})
ALLOWED_METHODS = READ_METHODS | WRITE_METHODS
ALLOWED_HOST_SUFFIX = "zhihu.com"

VOTE_TYPES = ("up", "down", "neutral")

DEFAULT_USER_AGENT = f"zhihu-cli/{__version__} (+https://github.com/lidongjun2004/zhihu-cli)"
ENV_USER_AGENT = "ZHIHU_CLI_USER_AGENT"
ENV_TIMEOUT = "ZHIHU_CLI_TIMEOUT"

BASE_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "x-requested-with": "fetch",
    "x-zse-93": "101_3_3.0",
    "x-api-version": "3.0.91",
}

# Zhihu error codes observed in the wild.
AUTH_CODES = frozenset({101})
RISK_CODES = frozenset({10003, 40362})
NOT_FOUND_CODES = frozenset({404})
BAD_REQUEST_CODES = frozenset({10001})
UNHUMAN_MARKER = "unhuman"

QUESTION_INCLUDE = (
    "detail,excerpt,answer_count,follower_count,visit_count,created,updated_time,topics,author"
)
ANSWERS_INCLUDE = (
    "data[*].is_normal,content,excerpt,voteup_count,comment_count,created_time,updated_time,author"
)
ANSWER_INCLUDE = (
    "content,excerpt,voteup_count,comment_count,created_time,updated_time,question,author,is_normal"
)
ARTICLE_INCLUDE = (
    "content,excerpt,title,author,created,updated,voteup_count,comment_count,topics,column"
)
COLLECTION_INCLUDE = "description,answer_count,follower_count,created,updated,creator,is_public"

_RISK_HINT = "请求被知乎风控拦截：请降低频率、稍后重试，或配置已登录的 Cookie。"
_AUTH_HINT = "执行 zhihu-cli auth login 一键登录，或执行 zhihu-cli auth guide 查看手动导入方式。"
_XSRF_HINT = (
    "轻量写操作需要 _xsrf / x-xsrftoken："
    "请重新执行 zhihu-cli auth login，或通过 zhihu-cli auth set 导入包含 _xsrf 的完整 Cookie。"
)


@dataclass(frozen=True, slots=True)
class WriteRequestSpec:
    """Description of a lightweight HTTP write request (shared by dry-run and execution)."""

    action: str
    method: str
    url: str
    params: dict[str, Any] | None = None
    json_body: dict[str, Any] | None = None
    referer: str | None = None

    @property
    def full_url(self) -> str:
        return build_url(self.url, self.params)

    def to_preview(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "protocol": "http_xsrf",
            "tier": "light",
            "method": self.method,
            "url": self.full_url,
            "body": self.json_body,
            "referer": self.referer or f"{WEB_BASE}/",
            "requires_headers": ["Cookie", "x-xsrftoken"],
        }


def build_vote_request(answer_id: int, vote_type: str) -> WriteRequestSpec:
    if vote_type not in VOTE_TYPES:
        raise InvalidArgumentError(
            f"不支持的投票类型：{vote_type!r}，仅支持 up / down / neutral。"
        )
    return WriteRequestSpec(
        action=f"vote_{vote_type}",
        method="POST",
        url=f"{WEB_BASE}/api/v4/answers/{answer_id}/voters",
        json_body={"type": vote_type},
        referer=f"{WEB_BASE}/answer/{answer_id}",
    )


def build_thank_request(answer_id: int, *, undo: bool = False) -> WriteRequestSpec:
    return WriteRequestSpec(
        action="unthank" if undo else "thank",
        method="DELETE" if undo else "POST",
        url=f"{WEB_BASE}/api/v4/answers/{answer_id}/thankers",
        referer=f"{WEB_BASE}/answer/{answer_id}",
    )


def build_collect_add_request(
    collection_id: int, content_id: int, *, content_type: str = "answer"
) -> WriteRequestSpec:
    if content_type not in ("answer", "article"):
        raise InvalidArgumentError(f"不支持的收藏类型：{content_type!r}")
    return WriteRequestSpec(
        action="collect_add",
        method="POST",
        url=f"{WEB_BASE}/api/v4/collections/{collection_id}/contents",
        json_body={"content_id": str(content_id), "content_type": content_type},
        referer=f"{WEB_BASE}/collection/{collection_id}",
    )


def build_collect_remove_request(
    collection_id: int, content_id: int, *, content_type: str = "answer"
) -> WriteRequestSpec:
    if content_type not in ("answer", "article"):
        raise InvalidArgumentError(f"不支持的收藏类型：{content_type!r}")
    return WriteRequestSpec(
        action="collect_remove",
        method="DELETE",
        url=f"{WEB_BASE}/api/v4/collections/{collection_id}/contents/{content_id}",
        params={"content_type": content_type},
        referer=f"{WEB_BASE}/collection/{collection_id}",
    )


def build_follow_request(url_token: str, *, follow: bool = True) -> WriteRequestSpec:
    return WriteRequestSpec(
        action="follow" if follow else "unfollow",
        method="POST" if follow else "DELETE",
        url=f"{WEB_BASE}/api/v4/members/{url_token}/followers",
        referer=f"{WEB_BASE}/people/{url_token}",
    )


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    text = str(value).strip()
    return int(text) if text.lstrip("-").isdigit() else None


def _env_timeout() -> float:
    raw = os.environ.get(ENV_TIMEOUT, "").strip()
    if not raw:
        return DEFAULT_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_TIMEOUT
    return value if value > 0 else DEFAULT_TIMEOUT


def build_url(url: str, params: dict[str, Any] | None = None) -> str:
    """Append non-empty query parameters to a URL."""
    query = {key: value for key, value in (params or {}).items() if value is not None}
    if not query:
        return url
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}{urllib.parse.urlencode(query)}"


def _ensure_zhihu_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https":
        raise ApiError(f"只允许 HTTPS 请求：{url}")
    if host != ALLOWED_HOST_SUFFIX and not host.endswith("." + ALLOWED_HOST_SUFFIX):
        raise ApiError(f"只允许访问知乎域名：{host or url}")


def _extract_error(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    error = payload.get("error")
    if isinstance(error, dict):
        return error
    if isinstance(error, str):
        return {"message": error}
    if "code" in payload or "message" in payload:
        return payload
    return {}


def _looks_like_error(payload: Any) -> bool:
    """Detect error bodies returned with HTTP 200."""
    if not isinstance(payload, dict):
        return False
    if isinstance(payload.get("error"), dict | str):
        return True
    code = payload.get("code")
    if not isinstance(code, int) or isinstance(code, bool):
        return False
    return code in (AUTH_CODES | RISK_CODES | NOT_FOUND_CODES | BAD_REQUEST_CODES)


def classify_error(
    *,
    status: int,
    payload: Any,
    final_url: str = "",
    authenticated: bool = False,
) -> ZhihuCLIError:
    """Map an HTTP status plus Zhihu error body onto a typed error."""
    info = _extract_error(payload)
    code = _as_int(info.get("code"))
    message = str(info.get("message") or info.get("name") or "").strip()
    redirect = str(info.get("redirect") or "")
    need_login = bool(info.get("need_login"))
    haystack = f"{redirect} {final_url}".lower()

    if UNHUMAN_MARKER in haystack:
        return RiskControlError(
            message or "知乎要求完成安全验证（unhuman）后才能继续访问。",
            hint=_RISK_HINT,
        )
    if code in RISK_CODES or status == 429:
        return RiskControlError(
            message or f"知乎拒绝了本次请求（HTTP {status}，错误码 {code}）。",
            hint=_RISK_HINT,
        )
    if status == 401 or code in AUTH_CODES or need_login:
        if authenticated:
            return AuthExpiredError(
                message or "知乎拒绝了当前 Cookie，登录可能已失效。",
                hint="请重新获取 z_c0 / d_c0 后执行 zhihu-cli auth set 或 zhihu-cli auth login。",
            )
        return AuthRequiredError(
            message or "该接口需要登录 Cookie。",
            hint=_AUTH_HINT,
        )
    if status == 404 or code in NOT_FOUND_CODES:
        return NotFoundError(message or "知乎未找到该内容（可能已删除或 ID 有误）。")
    if status == 400 or code in BAD_REQUEST_CODES:
        return InvalidArgumentError(message or "知乎认为请求参数有误。")
    return ApiError(message or f"知乎返回了未预期的响应（HTTP {status}）。")


def _header(obj: Any, name: str) -> str:
    headers = getattr(obj, "headers", None)
    if headers is None:
        return ""
    try:
        value = headers.get(name, "")
    except AttributeError:
        return ""
    return value if isinstance(value, str) else str(value or "")


class ZhihuClient:
    """JSON client for Zhihu web/app read endpoints and lightweight XSRF writes."""

    def __init__(
        self,
        credentials: Credentials | None = None,
        *,
        timeout: float | None = None,
        user_agent: str | None = None,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self.credentials = credentials or Credentials()
        self.timeout = timeout if timeout is not None else _env_timeout()
        self.user_agent = (
            user_agent or os.environ.get(ENV_USER_AGENT, "").strip() or DEFAULT_USER_AGENT
        )
        self._opener = opener or urllib.request.urlopen

    @property
    def authenticated(self) -> bool:
        return self.credentials.configured

    def _headers(self, url: str) -> dict[str, str]:
        headers = dict(BASE_HEADERS)
        headers["User-Agent"] = self.user_agent
        if url.startswith(WEB_BASE):
            headers["Referer"] = f"{WEB_BASE}/"
        cookie = self.credentials.cookie_header()
        if cookie:
            headers["Cookie"] = cookie
        return headers

    def _write_headers(
        self, url: str, *, has_body: bool, referer: str | None = None
    ) -> dict[str, str]:
        if not self.authenticated:
            raise AuthRequiredError("写操作需要已登录的知乎 Cookie（z_c0）。", hint=_AUTH_HINT)
        xsrf = self.credentials.xsrf_token
        if not xsrf:
            raise AuthRequiredError("缺少 _xsrf / x-xsrftoken，无法发送轻量写请求。", hint=_XSRF_HINT)

        headers = self._headers(url)
        headers["Origin"] = WEB_BASE
        headers["Referer"] = referer or f"{WEB_BASE}/"
        headers["x-xsrftoken"] = xsrf
        if has_body:
            headers["Content-Type"] = "application/json; charset=utf-8"
        return headers

    def _send(
        self,
        request: urllib.request.Request,
        *,
        full_url: str,
        allow_empty_body: bool = False,
    ) -> Any:
        try:
            with self._opener(request, timeout=self.timeout) as response:
                status = int(getattr(response, "status", None) or response.getcode())
                final_url = response.geturl() or full_url
                content_type = _header(response, "Content-Type")
                raw = response.read()
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            final_url = exc.geturl() or full_url
            content_type = _header(exc, "Content-Type")
            raw = exc.read() if exc.fp is not None else b""
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise NetworkError(f"请求 {full_url} 失败：{exc}") from exc

        _ensure_zhihu_url(final_url)
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
        payload: Any = None
        parsed = False
        if text.strip():
            try:
                payload = json.loads(text)
                parsed = True
            except json.JSONDecodeError:
                parsed = False

        if status >= 400 or (parsed and _looks_like_error(payload)):
            raise classify_error(
                status=status,
                payload=payload if parsed else None,
                final_url=final_url,
                authenticated=self.authenticated,
            )
        if not text.strip() and (allow_empty_body or status == 204):
            return {}
        if not parsed:
            raise self._non_json_error(status, final_url, content_type, text)
        if payload is None:
            raise ApiError(f"知乎返回了空响应（HTTP {status}）。")
        return payload

    def get_json(self, url: str, params: dict[str, Any] | None = None) -> Any:
        """Issue one GET request and return the decoded JSON body."""
        full_url = build_url(url, params)
        _ensure_zhihu_url(full_url)
        request = urllib.request.Request(full_url, headers=self._headers(full_url), method="GET")
        if request.get_method() not in READ_METHODS:  # pragma: no cover - defensive
            raise ApiError("get_json 只允许发送 GET 请求。")
        return self._send(request, full_url=full_url, allow_empty_body=False)

    def execute_write(self, spec: WriteRequestSpec) -> Any:
        """Issue one lightweight POST / DELETE request with Cookie + x-xsrftoken."""
        if spec.method not in WRITE_METHODS:
            raise ApiError(f"不允许的写请求方法：{spec.method}")
        full_url = spec.full_url
        _ensure_zhihu_url(full_url)
        data = (
            json.dumps(spec.json_body, ensure_ascii=False).encode("utf-8")
            if spec.json_body is not None
            else None
        )
        headers = self._write_headers(full_url, has_body=data is not None, referer=spec.referer)
        request = urllib.request.Request(full_url, data=data, headers=headers, method=spec.method)
        return self._send(request, full_url=full_url, allow_empty_body=True)

    def _non_json_error(
        self, status: int, final_url: str, content_type: str, text: str
    ) -> ZhihuCLIError:
        lowered = f"{final_url} {text[:2000]}".lower()
        if UNHUMAN_MARKER in lowered:
            return RiskControlError("知乎返回了安全验证页面（unhuman）。", hint=_RISK_HINT)
        if "/signin" in lowered or "/login" in lowered:
            if self.authenticated:
                return AuthExpiredError("知乎将请求重定向到登录页，当前 Cookie 可能已失效。")
            return AuthRequiredError("知乎将请求重定向到登录页。", hint=_AUTH_HINT)
        return ApiError(
            f"知乎返回了非 JSON 响应（HTTP {status}，Content-Type：{content_type or '未知'}）。"
        )

    # --- read endpoints --------------------------------------------------

    def fetch_hot(self, *, limit: int = 20) -> Any:
        return self.get_json(f"{API_BASE}/topstory/hot-lists/total", {"limit": limit})

    def fetch_me(self) -> Any:
        return self.get_json(f"{WEB_BASE}/api/v4/me")

    def fetch_feed(self, *, limit: int = 20, offset: int = 0) -> Any:
        return self.get_json(f"{WEB_BASE}/api/v3/moments", {"limit": limit, "offset": offset})

    def fetch_search(
        self, query: str, *, search_type: str = "general", limit: int = 20, offset: int = 0
    ) -> Any:
        return self.get_json(
            f"{WEB_BASE}/api/v4/search_v3",
            {
                "t": search_type,
                "q": query,
                "correction": 1,
                "offset": offset,
                "limit": limit,
            },
        )

    def fetch_question(self, question_id: int) -> Any:
        return self.get_json(
            f"{WEB_BASE}/api/v4/questions/{question_id}", {"include": QUESTION_INCLUDE}
        )

    def fetch_question_answers(
        self, question_id: int, *, limit: int = 20, offset: int = 0, sort_by: str = "default"
    ) -> Any:
        return self.get_json(
            f"{WEB_BASE}/api/v4/questions/{question_id}/answers",
            {
                "limit": limit,
                "offset": offset,
                "sort_by": sort_by,
                "include": ANSWERS_INCLUDE,
            },
        )

    def fetch_answer(self, answer_id: int) -> Any:
        return self.get_json(
            f"{WEB_BASE}/api/v4/answers/{answer_id}", {"include": ANSWER_INCLUDE}
        )

    def fetch_article(self, article_id: int) -> Any:
        return self.get_json(
            f"{WEB_BASE}/api/v4/articles/{article_id}", {"include": ARTICLE_INCLUDE}
        )

    def fetch_collection(self, collection_id: int) -> Any:
        return self.get_json(
            f"{WEB_BASE}/api/v4/collections/{collection_id}", {"include": COLLECTION_INCLUDE}
        )

    def fetch_collection_items(self, collection_id: int, *, limit: int = 20, offset: int = 0) -> Any:
        return self.get_json(
            f"{WEB_BASE}/api/v4/collections/{collection_id}/items",
            {"limit": limit, "offset": offset},
        )

    def fetch_my_collections(self, *, limit: int = 20, offset: int = 0) -> Any:
        return self.get_json(
            f"{WEB_BASE}/api/v4/people/self/collections", {"limit": limit, "offset": offset}
        )

    # --- lightweight write endpoints (Cookie + x-xsrftoken) --------------

    def vote_answer(self, answer_id: int, vote_type: str) -> Any:
        return self.execute_write(build_vote_request(answer_id, vote_type))

    def thank_answer(self, answer_id: int, *, undo: bool = False) -> Any:
        return self.execute_write(build_thank_request(answer_id, undo=undo))

    def add_to_collection(
        self, collection_id: int, content_id: int, *, content_type: str = "answer"
    ) -> Any:
        return self.execute_write(
            build_collect_add_request(collection_id, content_id, content_type=content_type)
        )

    def remove_from_collection(
        self, collection_id: int, content_id: int, *, content_type: str = "answer"
    ) -> Any:
        return self.execute_write(
            build_collect_remove_request(collection_id, content_id, content_type=content_type)
        )

    def follow_member(self, url_token: str) -> Any:
        return self.execute_write(build_follow_request(url_token, follow=True))

    def unfollow_member(self, url_token: str) -> Any:
        return self.execute_write(build_follow_request(url_token, follow=False))
