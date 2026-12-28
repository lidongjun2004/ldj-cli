"""Official Bilibili web QR-code login (GET only, passport/api hosts only).

Flow: GET /x/passport-login/web/qrcode/generate -> render the QR code -> poll
GET /x/passport-login/web/qrcode/poll until the app confirms -> store cookies.
No cookie value is ever printed.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import segno

from bili_cli.client import (
    DEFAULT_TIMEOUT,
    DEFAULT_USER_AGENT,
    BiliClient,
    ensure_read_only,
)
from bili_cli.config import COOKIE_FIELDS, Credentials
from bili_cli.errors import (
    BiliCLIError,
    NetworkError,
    QrExpiredError,
    QrLoginError,
    QrTimeoutError,
)
from bili_cli.formatting import display_width
from bili_cli.parsers import parse_nav

PASSPORT_BASE = "https://passport.bilibili.com"
PATH_GENERATE = "/x/passport-login/web/qrcode/generate"
PATH_POLL = "/x/passport-login/web/qrcode/poll"
ALLOWED_HOSTS = frozenset({"passport.bilibili.com", "api.bilibili.com"})
ALLOWED_METHOD = "GET"

CODE_SUCCESS = 0
CODE_PENDING = 86101
CODE_SCANNED = 86090
CODE_EXPIRED = 86038
WAITING_CODES = frozenset({CODE_PENDING, CODE_SCANNED})

STATUS_HINTS = {
    CODE_PENDING: "请使用 B 站 App 扫描二维码。",
    CODE_SCANNED: "已扫码，请在 B 站 App 上点击确认登录。",
}

DEFAULT_POLL_INTERVAL = 2.0
DEFAULT_LOGIN_TIMEOUT = 180.0
DEFAULT_REQUEST_TIMEOUT = DEFAULT_TIMEOUT
PAGE_MODE = 0o600
FALLBACK_COLUMNS = 80

_COOKIE_TO_FIELD = {cookie: field for field, cookie in COOKIE_FIELDS.items()}


@dataclass(frozen=True)
class HttpResponse:
    """One HTTP response: status, raw header pairs (Set-Cookie may repeat) and body."""

    status: int
    headers: tuple[tuple[str, str], ...]
    body: bytes


@dataclass(frozen=True)
class QrSession:
    """The login URL to encode as a QR code plus the key used to poll its status."""

    url: str
    qrcode_key: str


@dataclass(frozen=True)
class PollOutcome:
    """One poll answer: the business status code, its message and any cookies."""

    code: int
    message: str
    url: str
    cookies: dict[str, str]


QrTransport = Callable[[urllib.request.Request, float], HttpResponse]


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: a 3xx keeps its own Set-Cookie headers and stays on the whitelist."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


def default_transport(request: urllib.request.Request, timeout: float) -> HttpResponse:
    """Perform one GET and return status, headers and body; 3xx/4xx are returned, not raised."""
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        with opener.open(request, timeout=timeout) as response:
            return HttpResponse(
                int(response.status), tuple(response.headers.items()), response.read()
            )
    except urllib.error.HTTPError as exc:
        headers = tuple(exc.headers.items()) if exc.headers else ()
        return HttpResponse(int(exc.code), headers, exc.read() or b"")
    except urllib.error.URLError as exc:
        raise NetworkError(f"网络请求失败：{exc.reason}") from exc
    except TimeoutError as exc:
        raise NetworkError(f"网络请求超时（{timeout}s）。") from exc
    except OSError as exc:
        raise NetworkError(f"网络请求失败：{exc}") from exc


def ensure_allowed_url(url: str) -> str:
    """Reject anything that is not an https URL on a whitelisted Bilibili host."""
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or host not in ALLOWED_HOSTS:
        raise BiliCLIError(
            f"拒绝访问非白名单地址（scheme={parts.scheme or '空'} host={host or '空'}）。",
            code="UNSAFE_HOST",
        )
    return url


def _decode(response: HttpResponse) -> dict[str, Any]:
    text = response.body.decode("utf-8", "replace")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        raise QrLoginError(f"登录接口返回非 JSON 响应（HTTP {response.status}）。") from None
    if not isinstance(payload, dict):
        raise QrLoginError("登录接口返回结构异常：顶层不是 JSON 对象。")
    return payload


def cookies_from_headers(headers: Sequence[tuple[str, str]]) -> dict[str, str]:
    """Pick the known cookie fields out of Set-Cookie response headers (values kept verbatim)."""
    found: dict[str, str] = {}
    for name, value in headers:
        if name.lower() != "set-cookie":
            continue
        pair = value.split(";", 1)[0]
        cookie_name, _, cookie_value = pair.partition("=")
        field = _COOKIE_TO_FIELD.get(cookie_name.strip())
        if field and cookie_value.strip():
            found[field] = cookie_value.strip()
    return found


def cookies_from_url(url: str) -> dict[str, str]:
    """Pick the known cookie fields out of the query string of the login redirect URL."""
    if not url:
        return {}
    query = urllib.parse.urlsplit(url).query
    found: dict[str, str] = {}
    for name, values in urllib.parse.parse_qs(query, keep_blank_values=False).items():
        field = _COOKIE_TO_FIELD.get(name)
        if field and values and values[0].strip():
            found[field] = values[0].strip()
    return found


def extract_cookies(headers: Sequence[tuple[str, str]], url: str) -> dict[str, str]:
    """Merge both cookie sources; Set-Cookie wins because it is exactly what a browser stores."""
    merged = cookies_from_url(url)
    merged.update(cookies_from_headers(headers))
    return merged


class QrLoginClient:
    """GET-only client for the passport QR-code login endpoints."""

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
        user_agent: str = DEFAULT_USER_AGENT,
        transport: QrTransport | None = None,
    ) -> None:
        self.timeout = timeout
        self.user_agent = user_agent
        self._transport: QrTransport = transport or default_transport

    def _get(self, url: str) -> HttpResponse:
        ensure_read_only(ALLOWED_METHOD)
        ensure_allowed_url(url)
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": self.user_agent,
                "Referer": "https://passport.bilibili.com/login",
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9",
            },
            method=ALLOWED_METHOD,
        )
        return self._transport(request, self.timeout)

    def generate(self) -> QrSession:
        """Ask for a fresh login QR code; returns its URL and polling key."""
        payload = _decode(self._get(f"{PASSPORT_BASE}{PATH_GENERATE}"))
        code = payload.get("code")
        if code != CODE_SUCCESS:
            message = str(payload.get("message") or payload.get("msg") or "")
            raise QrLoginError(f"获取登录二维码失败（code {code}：{message}）。")
        data = payload.get("data")
        data = data if isinstance(data, Mapping) else {}
        url = str(data.get("url") or "").strip()
        qrcode_key = str(data.get("qrcode_key") or "").strip()
        if not url or not qrcode_key:
            raise QrLoginError("二维码接口未返回 url 或 qrcode_key。")
        return QrSession(url=url, qrcode_key=qrcode_key)

    def poll(self, qrcode_key: str) -> PollOutcome:
        """Ask once for the scan status of a QR code."""
        query = urllib.parse.urlencode({"qrcode_key": qrcode_key})
        response = self._get(f"{PASSPORT_BASE}{PATH_POLL}?{query}")
        payload = _decode(response)
        data = payload.get("data")
        data = data if isinstance(data, Mapping) else {}
        raw_code = data.get("code")
        try:
            code = int(raw_code)
        except (TypeError, ValueError):
            raise QrLoginError("登录轮询响应缺少 data.code 字段。") from None
        message = str(data.get("message") or payload.get("message") or "")
        url = str(data.get("url") or "")
        return PollOutcome(
            code=code,
            message=message,
            url=url,
            cookies=extract_cookies(response.headers, url),
        )


def wait_for_login(
    client: QrLoginClient,
    session: QrSession,
    *,
    interval: float = DEFAULT_POLL_INTERVAL,
    timeout: float = DEFAULT_LOGIN_TIMEOUT,
    on_status: Callable[[int], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, str]:
    """Poll until the app confirms the login; returns the cookie fields to persist."""
    deadline = clock() + max(0.0, float(timeout))
    announced: int | None = None
    while True:
        outcome = client.poll(session.qrcode_key)
        if outcome.code == CODE_SUCCESS:
            if not outcome.cookies.get("sessdata"):
                raise QrLoginError("扫码已确认，但响应中没有 SESSDATA，无法完成登录。")
            return outcome.cookies
        if outcome.code == CODE_EXPIRED:
            raise QrExpiredError("二维码已过期，请重新执行 `bili-cli auth login`。")
        if outcome.code not in WAITING_CODES:
            raise QrLoginError(f"扫码登录失败（code {outcome.code}：{outcome.message}）。")
        if outcome.code != announced:
            announced = outcome.code
            if on_status is not None:
                on_status(outcome.code)
        if clock() >= deadline:
            raise QrTimeoutError(
                f"等待扫码超时（{float(timeout):g} 秒），请重新执行 `bili-cli auth login`。"
            )
        sleep(interval)


# ------------------------------------------------------------------- rendering


def render_terminal_qr(url: str) -> str:
    """Render a compact, high-contrast UTF-8 QR code for the terminal."""
    buffer = io.StringIO()
    segno.make(url).terminal(buffer, compact=True)
    return buffer.getvalue().rstrip("\n")


def render_qr_svg(url: str) -> str:
    """Render the QR code as an inline SVG document (no external resources)."""
    return segno.make(url).svg_inline(scale=6, border=2)


def terminal_columns() -> int:
    """Current terminal width in columns, falling back to 80 when unknown."""
    try:
        return int(shutil.get_terminal_size().columns)
    except (OSError, ValueError):
        return FALLBACK_COLUMNS


def qr_fits(text: str, columns: int) -> bool:
    """True when every rendered QR line fits into the given terminal width."""
    widths = (display_width(line) for line in text.splitlines())
    return max(widths, default=0) <= columns


def _page_html(url: str) -> str:
    return (
        "<!doctype html>\n"
        '<html lang="zh-CN"><head><meta charset="utf-8">'
        "<title>bili-cli 扫码登录</title>"
        "<style>body{margin:0;padding:32px;background:#fff;color:#111;"
        "font-family:system-ui,sans-serif;text-align:center}"
        "svg{image-rendering:pixelated}p{word-break:break-all}</style></head>"
        "<body><h1>使用 B 站 App 扫码登录</h1>"
        f"{render_qr_svg(url)}"
        "<p>扫码后在 App 内点击确认登录，页面可随时关闭。</p>"
        f"<p><code>{url}</code></p>"
        "</body></html>\n"
    )


def write_login_page(url: str) -> Path:
    """Write a minimal local HTML page with an inline SVG QR code (mode 0600)."""
    fd, name = tempfile.mkstemp(prefix="bili-cli-login-", suffix=".html")
    path = Path(name)
    try:
        os.fchmod(fd, PAGE_MODE)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(_page_html(url))
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return path


def open_login_page(url: str, *, opener: Callable[[str], Any] = webbrowser.open) -> Path:
    """Write the temporary page and open it in the default browser."""
    path = write_login_page(url)
    try:
        opener(path.as_uri())
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return path


# ---------------------------------------------------------------- verification


def verify_login(
    cookies: Mapping[str, str],
    *,
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
    client_factory: Callable[[Credentials], BiliClient] | None = None,
) -> dict[str, Any]:
    """Call /x/web-interface/nav once and return the parsed account summary."""
    credentials = Credentials(**{name: str(cookies.get(name) or "") for name in COOKIE_FIELDS})
    factory = client_factory or (lambda creds: BiliClient(creds, timeout=timeout))
    nav = parse_nav(factory(credentials).nav())
    if not nav["is_login"]:
        raise QrLoginError("凭证已写入，但 /x/web-interface/nav 未识别到登录态，请重试登录。")
    return nav
