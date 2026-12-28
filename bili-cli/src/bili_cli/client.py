"""HTTP client for the Bilibili web API (GET reads + whitelisted CSRF POST writes)."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from bili_cli.config import Credentials
from bili_cli.errors import (
    ApiError,
    AuthRequiredError,
    BiliCLIError,
    CsrfRequiredError,
    InvalidArgumentError,
    NetworkError,
    NotFoundError,
    RiskControlError,
)
from bili_cli.wbi import WbiKeyCache, extract_buvid, sign_params

API_BASE = "https://api.bilibili.com"
DEFAULT_TIMEOUT = 20.0
DEFAULT_ORIGIN = "https://www.bilibili.com"
DEFAULT_REFERER = "https://www.bilibili.com/"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)
ALLOWED_METHOD = "GET"

# Read endpoints (GET)
PATH_SPI = "/x/frontend/finger/spi"
PATH_NAV = "/x/web-interface/nav"
PATH_SEARCH = "/x/web-interface/wbi/search/type"
PATH_VIEW = "/x/web-interface/wbi/view"
PATH_REPLY = "/x/v2/reply"
PATH_PLAYER = "/x/player/wbi/v2"
PATH_POPULAR = "/x/web-interface/popular"
PATH_SPACE_ACC_INFO_WBI = "/x/space/wbi/acc/info"
PATH_SPACE_ACC_INFO = "/x/space/acc/info"
PATH_SPACE_ARC_SEARCH = "/x/space/wbi/arc/search"
PATH_FEED = "/x/polymer/web-dynamic/v1/feed/all"
PATH_FAV_FOLDERS = "/x/v3/fav/folder/created/list-all"
PATH_FAV_RESOURCES = "/x/v3/fav/resource/list"
PATH_TOVIEW = "/x/v2/history/toview/web"

# Whitelisted write endpoints (POST application/x-www-form-urlencoded + csrf=bili_jct)
PATH_TOVIEW_ADD = "/x/v2/history/toview/add"
PATH_TOVIEW_DEL = "/x/v2/history/toview/del"
PATH_FAV_DEAL = "/x/v3/fav/resource/deal"
PATH_ARCHIVE_LIKE = "/x/web-interface/archive/like"
PATH_COIN_ADD = "/x/web-interface/coin/add"
PATH_RELATION_MODIFY = "/x/relation/modify"
PATH_REPLY_ADD = "/x/v2/reply/add"

WRITE_PATHS = frozenset(
    {
        PATH_TOVIEW_ADD,
        PATH_TOVIEW_DEL,
        PATH_FAV_DEAL,
        PATH_ARCHIVE_LIKE,
        PATH_COIN_ADD,
        PATH_RELATION_MODIFY,
        PATH_REPLY_ADD,
    }
)

AUTH_CODES = frozenset({-101})
CSRF_ERROR_CODES = frozenset({-111})
RISK_CONTROL_CODES = frozenset({-352, -412, -799})
NOT_FOUND_CODES = frozenset({-404})
INVALID_ARGUMENT_CODES = frozenset({-400})

Transport = Callable[[urllib.request.Request, float], tuple[int, bytes]]


def ensure_read_only(method: str) -> str:
    """Reject anything but GET on read-only paths (including QR login)."""
    normalized = (method or "").strip().upper()
    if normalized != ALLOWED_METHOD:
        raise BiliCLIError(
            f"只读请求路径拒绝 {normalized or '空'} 方法（仅允许 {ALLOWED_METHOD}）。",
            code="READ_ONLY_VIOLATION",
        )
    return normalized


def ensure_allowed_write_path(path: str) -> str:
    """Allow POST writes only to the explicit Bilibili API whitelist."""
    if path not in WRITE_PATHS:
        raise BiliCLIError(
            f"拒绝向非白名单接口发起写请求：{path!r}。",
            code="DISALLOWED_WRITE_PATH",
        )
    return path


def error_for_code(code: int, message: str) -> BiliCLIError:
    """Map a Bilibili business code onto the bili-cli exception hierarchy."""
    text = message.strip() if isinstance(message, str) else ""
    detail = f"（code {code}：{text}）" if text else f"（code {code}）"
    if code in AUTH_CODES:
        return AuthRequiredError(
            f"该接口需要登录态 SESSDATA{detail}。请先执行 `bili-cli auth login` 扫码登录。"
        )
    if code in CSRF_ERROR_CODES:
        return CsrfRequiredError(
            f"CSRF Token（bili_jct）校验失败{detail}。请执行 `bili-cli auth login` 重新扫码登录。"
        )
    if code in RISK_CONTROL_CODES:
        return RiskControlError(
            f"触发 B 站风控{detail}。可稍后重试；配置 SESSDATA 通常能显著降低风控概率。",
            api_code=code,
        )
    if code in NOT_FOUND_CODES:
        return NotFoundError(f"目标资源不存在{detail}。", api_code=code)
    if code in INVALID_ARGUMENT_CODES:
        return InvalidArgumentError(f"接口拒绝了请求参数{detail}。")
    return ApiError(f"B 站接口返回错误{detail}。", api_code=code)


def _default_transport(request: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
    """Perform the HTTP request and return (status, body); errors bubble up to _send*."""
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return int(response.status), response.read()


def _parse_payload(status: int, body: bytes) -> dict[str, Any]:
    """Decode a JSON object body, mapping the risk-control HTML page to an error."""
    text = body.decode("utf-8", "replace")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        if status == 412:
            raise RiskControlError("触发 B 站风控（HTTP 412）：请求被拒绝。", api_code=-412) from None
        raise ApiError(f"接口返回非 JSON 响应（HTTP {status}）：{text[:120]}") from None
    if not isinstance(payload, dict):
        raise ApiError(f"接口返回结构异常（HTTP {status}）：顶层不是 JSON 对象。")
    return payload


def _decode_response(status: int, body: bytes, *, tolerate: frozenset[int] | tuple[int, ...] = ()) -> dict[str, Any]:
    payload = _parse_payload(status, body)
    code = payload.get("code")
    message = payload.get("message") or payload.get("msg") or ""
    if isinstance(code, int) and (code == 0 or code in tolerate):
        return payload
    if isinstance(code, int):
        raise error_for_code(code, str(message))
    if status == 412:
        raise RiskControlError("触发 B 站风控（HTTP 412）：请求被拒绝。", api_code=-412)
    if status >= 400:
        raise ApiError(f"接口返回 HTTP {status}：{str(message) or body[:120]!r}")
    raise ApiError("接口响应缺少 code 字段。")


class BiliClient:
    """Bilibili web API client: GET reads + whitelisted CSRF-protected POST writes.

    Anonymous requests get a buvid3/buvid4 fingerprint from /x/frontend/finger/spi
    (kept in memory only, never written to disk) and the WBI mixin key from
    /x/web-interface/nav. Configured login cookies are sent when present.
    """

    def __init__(
        self,
        credentials: Credentials | None = None,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        user_agent: str = DEFAULT_USER_AGENT,
        transport: Transport | None = None,
    ) -> None:
        self.credentials = credentials if credentials is not None else Credentials()
        self.timeout = timeout
        self.user_agent = user_agent
        self.warnings: list[str] = []
        self._transport: Transport = transport or _default_transport
        self._buvid3 = ""
        self._buvid4 = ""
        self._b_nut = ""
        self._fingerprint_ready = False
        self._wbi = WbiKeyCache(self._nav_payload)

    # ------------------------------------------------------------------ plumbing

    @property
    def fingerprint(self) -> tuple[str, str]:
        """Return the (buvid3, buvid4) pair currently in use."""
        return self._buvid3 or self.credentials.buvid3, self._buvid4 or self.credentials.buvid4

    def _cookie_header(self) -> str:
        creds = self.credentials
        buvid3, buvid4 = self.fingerprint
        parts: list[str] = []

        def add(name: str, value: str) -> None:
            if value:
                parts.append(f"{name}={value}")

        add("SESSDATA", creds.sessdata)
        add("bili_jct", creds.bili_jct)
        add("DedeUserID", creds.dedeuserid)
        add("buvid3", buvid3)
        add("buvid4", buvid4)
        if buvid3:
            add("b_nut", self._b_nut)
        return "; ".join(parts)

    def _headers(self, *, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        headers = {
            "User-Agent": self.user_agent,
            "Referer": DEFAULT_REFERER,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
        cookie = self._cookie_header()
        if cookie:
            headers["Cookie"] = cookie
        if extra:
            headers.update(extra)
        return headers

    def _dispatch(self, request: urllib.request.Request) -> tuple[int, bytes]:
        try:
            return self._transport(request, self.timeout)
        except urllib.error.HTTPError as exc:
            return int(exc.code), exc.read() or b""
        except urllib.error.URLError as exc:
            raise NetworkError(f"网络请求失败：{exc.reason}") from exc
        except TimeoutError as exc:
            raise NetworkError(f"网络请求超时（{self.timeout}s）。") from exc
        except OSError as exc:
            raise NetworkError(f"网络请求失败：{exc}") from exc

    def _send(self, url: str, *, method: str = ALLOWED_METHOD) -> tuple[int, bytes]:
        """Send one GET; HTTP error statuses are returned, transport failures mapped."""
        ensure_read_only(method)
        request = urllib.request.Request(url, headers=self._headers(), method=ALLOWED_METHOD)
        return self._dispatch(request)

    def _send_post(self, url: str, form_data: Mapping[str, Any]) -> tuple[int, bytes]:
        """Send one form-encoded POST request for a whitelisted write endpoint."""
        cleaned = {key: value for key, value in form_data.items() if value is not None}
        encoded = urllib.parse.urlencode(cleaned).encode("utf-8")
        headers = self._headers(
            extra={
                "Origin": DEFAULT_ORIGIN,
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            }
        )
        request = urllib.request.Request(url, data=encoded, headers=headers, method="POST")
        return self._dispatch(request)

    def _build_url(self, path: str, params: Mapping[str, Any] | None, *, signed: bool) -> str:
        query_params: dict[str, Any] = {
            key: value for key, value in (params or {}).items() if value is not None
        }
        if signed:
            query_params = sign_params(query_params, self._wbi.mixin())
        query = urllib.parse.urlencode(sorted(query_params.items()))
        base = f"{API_BASE}{path}"
        return f"{base}?{query}" if query else base

    def _request_json(
        self,
        path: str,
        params: Mapping[str, Any] | None = None,
        *,
        signed: bool = False,
        tolerate: frozenset[int] | tuple[int, ...] = (),
    ) -> dict[str, Any]:
        url = self._build_url(path, params, signed=signed)
        status, body = self._send(url)
        return _decode_response(status, body, tolerate=tolerate)

    def _require_write_credentials(self) -> str:
        """Ensure SESSDATA and bili_jct exist before sending any write request."""
        if not self.credentials.has_login:
            raise AuthRequiredError(
                "写操作需要登录态 SESSDATA，请先执行 `bili-cli auth login` 扫码登录。"
            )
        if not self.credentials.bili_jct:
            raise CsrfRequiredError(
                "写操作需要 bili_jct CSRF Token，当前会话缺少 bili_jct，"
                "请执行 `bili-cli auth login` 重新扫码登录。"
            )
        return self.credentials.bili_jct

    def ensure_fingerprint(self) -> tuple[str, str]:
        """Fetch buvid3/buvid4 once; a failure degrades to a warning, not an error."""
        if not self._fingerprint_ready:
            self._fingerprint_ready = True
            if self.credentials.buvid3 and self.credentials.buvid4:
                self._b_nut = str(int(time.time()))
            else:
                try:
                    payload = self._request_json(PATH_SPI)
                except BiliCLIError as exc:
                    self.warnings.append(
                        f"匿名指纹 buvid3/buvid4 获取失败（{exc.code}），部分接口可能更容易触发风控。"
                    )
                else:
                    b3, b4 = extract_buvid(payload)
                    if not b3:
                        self.warnings.append(
                            "匿名指纹接口未返回 buvid3，部分接口可能更容易触发风控。"
                        )
                    else:
                        self._buvid3 = b3
                        self._buvid4 = b4
                        self._b_nut = str(int(time.time()))
        return self.fingerprint

    def get_json(
        self,
        path: str,
        params: Mapping[str, Any] | None = None,
        *,
        signed: bool = False,
        tolerate: frozenset[int] | tuple[int, ...] = (),
    ) -> dict[str, Any]:
        """GET a Bilibili API path and return the decoded payload (code == 0)."""
        self.ensure_fingerprint()
        return self._request_json(path, params, signed=signed, tolerate=tolerate)

    def post_form(
        self,
        path: str,
        data: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """POST form data with bili_jct CSRF token to a whitelisted write endpoint."""
        ensure_allowed_write_path(path)
        csrf = self._require_write_credentials()
        self.ensure_fingerprint()
        form_data = {key: value for key, value in (data or {}).items() if value is not None}
        form_data["csrf"] = csrf
        url = f"{API_BASE}{path}"
        status, body = self._send_post(url, form_data)
        return _decode_response(status, body)

    def _nav_payload(self) -> dict[str, Any]:
        # Anonymous nav answers code -101 but still carries data.wbi_img.
        return self._request_json(PATH_NAV, tolerate=AUTH_CODES)

    # ------------------------------------------------------------ read endpoints

    def spi(self) -> dict[str, Any]:
        return self.get_json(PATH_SPI)

    def nav(self) -> dict[str, Any]:
        return self.get_json(PATH_NAV, tolerate=AUTH_CODES)

    def search(
        self,
        keyword: str,
        *,
        search_type: str = "video",
        page: int = 1,
        page_size: int = 20,
        order: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "search_type": search_type,
            "keyword": keyword,
            "page": page,
            "page_size": page_size,
        }
        if order:
            params["order"] = order
        return self.get_json(PATH_SEARCH, params, signed=True)

    def view(self, *, bvid: str | None = None, aid: int | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if bvid:
            params["bvid"] = bvid
        if aid is not None:
            params["aid"] = aid
        return self.get_json(PATH_VIEW, params, signed=True)

    def reply(
        self,
        oid: int,
        *,
        page: int = 1,
        page_size: int = 20,
        sort: int = 2,
    ) -> dict[str, Any]:
        params = {"type": 1, "oid": oid, "sort": sort, "ps": page_size, "pn": page}
        return self.get_json(PATH_REPLY, params)

    def player(self, *, bvid: str, cid: int) -> dict[str, Any]:
        return self.get_json(PATH_PLAYER, {"bvid": bvid, "cid": cid}, signed=True)

    def popular(self, *, page: int = 1, page_size: int = 20) -> dict[str, Any]:
        return self.get_json(PATH_POPULAR, {"ps": page_size, "pn": page})

    def space_acc_info_wbi(self, mid: int) -> dict[str, Any]:
        return self.get_json(PATH_SPACE_ACC_INFO_WBI, {"mid": mid}, signed=True)

    def space_acc_info(self, mid: int) -> dict[str, Any]:
        return self.get_json(PATH_SPACE_ACC_INFO, {"mid": mid})

    def space_arc_search(
        self,
        mid: int,
        *,
        page: int = 1,
        page_size: int = 20,
        order: str = "pubdate",
    ) -> dict[str, Any]:
        params = {"mid": mid, "ps": page_size, "pn": page, "order": order}
        return self.get_json(PATH_SPACE_ARC_SEARCH, params, signed=True)

    def feed(self, *, page: int = 1) -> dict[str, Any]:
        return self.get_json(PATH_FEED, {"type": "all", "page": page})

    def fav_folders(self, up_mid: int) -> dict[str, Any]:
        return self.get_json(PATH_FAV_FOLDERS, {"up_mid": up_mid})

    def fav_resources(self, media_id: int, *, page: int = 1, page_size: int = 20) -> dict[str, Any]:
        return self.get_json(
            PATH_FAV_RESOURCES, {"media_id": media_id, "pn": page, "ps": page_size}
        )

    def watch_later(self) -> dict[str, Any]:
        return self.get_json(PATH_TOVIEW)

    # ----------------------------------------------------------- write endpoints

    def watch_later_add(self, *, bvid: str | None = None, aid: int | None = None) -> dict[str, Any]:
        form: dict[str, Any] = {}
        if bvid:
            form["bvid"] = bvid
        elif aid is not None:
            form["aid"] = aid
        else:
            raise InvalidArgumentError("添加稍后再看必须提供 bvid 或 aid。")
        return self.post_form(PATH_TOVIEW_ADD, form)

    def watch_later_remove(self, aid: int) -> dict[str, Any]:
        return self.post_form(PATH_TOVIEW_DEL, {"aid": aid})

    def fav_deal(
        self,
        rid: int,
        *,
        add_media_ids: Sequence[int] = (),
        del_media_ids: Sequence[int] = (),
    ) -> dict[str, Any]:
        form = {
            "rid": rid,
            "type": 2,
            "add_media_ids": ",".join(str(item) for item in add_media_ids),
            "del_media_ids": ",".join(str(item) for item in del_media_ids),
            "platform": "web",
        }
        return self.post_form(PATH_FAV_DEAL, form)

    def like_video(
        self,
        *,
        bvid: str | None = None,
        aid: int | None = None,
        undo: bool = False,
    ) -> dict[str, Any]:
        form: dict[str, Any] = {"like": 2 if undo else 1}
        if bvid:
            form["bvid"] = bvid
        elif aid is not None:
            form["aid"] = aid
        else:
            raise InvalidArgumentError("点赞操作必须提供 bvid 或 aid。")
        return self.post_form(PATH_ARCHIVE_LIKE, form)

    def coin_video(
        self,
        *,
        bvid: str | None = None,
        aid: int | None = None,
        multiply: int = 1,
        select_like: bool = False,
    ) -> dict[str, Any]:
        if multiply not in (1, 2):
            raise InvalidArgumentError(f"投币数必须是 1 或 2（当前 {multiply}）。")
        form: dict[str, Any] = {
            "multiply": multiply,
            "select_like": 1 if select_like else 0,
            "cross_domain": "true",
        }
        if bvid:
            form["bvid"] = bvid
        elif aid is not None:
            form["aid"] = aid
        else:
            raise InvalidArgumentError("投币操作必须提供 bvid 或 aid。")
        return self.post_form(PATH_COIN_ADD, form)

    def modify_relation(self, fid: int, *, act: int, re_src: int = 11) -> dict[str, Any]:
        if act not in (1, 2):
            raise InvalidArgumentError(f"不支持的关系操作 act={act}（仅支持 1=关注 / 2=取关）。")
        return self.post_form(PATH_RELATION_MODIFY, {"fid": fid, "act": act, "re_src": re_src})

    def post_comment(
        self,
        oid: int,
        message: str,
        *,
        reply_type: int = 1,
        plat: int = 1,
    ) -> dict[str, Any]:
        text = (message or "").strip()
        if not text:
            raise InvalidArgumentError("评论内容不能为空。")
        return self.post_form(
            PATH_REPLY_ADD,
            {"oid": oid, "type": reply_type, "message": text, "plat": plat},
        )
