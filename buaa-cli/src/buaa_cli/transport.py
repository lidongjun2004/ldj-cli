"""Dual-route HTTP transport with truststore TLS and isolated CookieJar slots.

Key guarantees:
1. System CA trust via `truststore` (fixes missing GlobalSign Root R46 chain on
   `d.buaa.edu.cn` and `bhpan.buaa.edu.cn` without ever disabling TLS verify).
2. Two strictly isolated CookieJar slots: `direct` and `webvpn`.
3. Explicit domain routing table:
   - `DIRECT_ONLY`: never routed through WebVPN.
   - `INTRANET_WEBVPN_FALLBACK`: tries Direct first in `auto` mode, falls back
     to WebVPN transparently when off-campus (or raises `VPN_REQUIRED` if no
     WebVPN ticket is present).
4. Bounded redirect following with CAS SSO login detection and optional silent
   auto-renewal using user-saved credentials.
"""

from __future__ import annotations

import http.client
import http.cookiejar
import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import truststore

from buaa_cli.config import ConfigStore, CookieRecord, DualSlotSession
from buaa_cli.crypto import WEBVPN_HOST, from_webvpn_url, to_webvpn_url
from buaa_cli.errors import (
    ApiError,
    AuthExpiredError,
    AuthRequiredError,
    InvalidArgumentError,
    NetworkError,
    VpnRequiredError,
)

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

SSO_HOST = "sso.buaa.edu.cn"
SSO_LOGIN_URL = "https://sso.buaa.edu.cn/login"
WEBVPN_LOGIN_URL = "https://d.buaa.edu.cn/login?cas_login=true"

# Domains that must NEVER be wrapped through d.buaa.edu.cn WebVPN
DIRECT_ONLY_HOSTS: frozenset[str] = frozenset(
    {
        "bhpan.buaa.edu.cn",
        "space.lib.buaa.edu.cn",
        "shsd.buaa.edu.cn",
        "xylktsd.buaa.edu.cn",
        "news.buaa.edu.cn",
        "gw.buaa.edu.cn",
    }
)

# Campus-intranet-only domains: in `auto` mode, fallback to WebVPN when off-campus
INTRANET_WEBVPN_FALLBACK_HOSTS: frozenset[str] = frozenset(
    {
        "judge.buaa.edu.cn",
        "icw.buaa.edu.cn",
        "chaxun.icw.buaa.edu.cn",
        "cwc.buaa.edu.cn",
        "iclass.buaa.edu.cn",
        "i.buaa.edu.cn",
        "jiaowu.buaa.edu.cn",
    }
)

MAX_REDIRECTS = 10


def build_ssl_context() -> ssl.SSLContext:
    """Create a strict verifying SSLContext backed by the OS native trust store."""
    ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


@dataclass(slots=True)
class HttpResponse:
    """Normalized HTTP response returned by BuaaTransport."""

    status: int
    url: str
    logical_url: str
    headers: dict[str, str]
    body: bytes
    route: str

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        try:
            return json.loads(self.text)
        except json.JSONDecodeError as exc:
            snippet = self.text[:160].replace("\n", " ")
            raise ApiError(f"上游返回非 JSON 响应（HTTP {self.status}）：{snippet}") from exc

    def header(self, name: str, default: str = "") -> str:
        target = name.lower()
        for k, v in self.headers.items():
            if k.lower() == target:
                return v
        return default


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def _cookiejar_from_records(records: list[CookieRecord]) -> http.cookiejar.CookieJar:
    jar = http.cookiejar.CookieJar()
    for rec in records:
        domain = rec.domain
        domain_specified = bool(domain)
        domain_initial_dot = domain.startswith(".")
        cookie = http.cookiejar.Cookie(
            version=0,
            name=rec.name,
            value=rec.value,
            port=None,
            port_specified=False,
            domain=domain,
            domain_specified=domain_specified,
            domain_initial_dot=domain_initial_dot,
            path=rec.path or "/",
            path_specified=True,
            secure=rec.secure,
            expires=int(rec.expires) if rec.expires else None,
            discard=rec.expires is None,
            comment=None,
            comment_url=None,
            rest={"HttpOnly": None} if rec.http_only else {},
            rfc2109=False,
        )
        jar.set_cookie(cookie)
    return jar


def _sync_jar_to_session(jar: http.cookiejar.CookieJar, session: DualSlotSession, slot_name: str) -> None:
    for cookie in jar:
        session.upsert(
            slot_name,
            CookieRecord(
                name=cookie.name,
                value=cookie.value or "",
                domain=cookie.domain,
                path=cookie.path or "/",
                secure=bool(cookie.secure),
                http_only="httponly" in {k.lower() for k in getattr(cookie, "_rest", {})},
                expires=float(cookie.expires) if cookie.expires else None,
            ),
        )


def resolve_route_for_host(
    host: str,
    *,
    requested: str = "auto",
    has_webvpn_ticket: bool = False,
) -> str:
    """Decide whether a request to `host` uses `direct` or `webvpn`."""
    h = host.lower()
    if requested not in ("auto", "direct", "webvpn"):
        raise InvalidArgumentError(f"无效路由模式：{requested}（可选 auto/direct/webvpn）")

    if h in DIRECT_ONLY_HOSTS:
        if requested == "webvpn":
            raise InvalidArgumentError(
                f"主机 {h} 属于 DIRECT_ONLY 域名，禁止经 WebVPN 访问。",
                hint="请使用 --route auto 或 --route direct。",
            )
        return "direct"

    if requested == "direct":
        return "direct"
    if requested == "webvpn":
        return "webvpn"

    # auto mode
    if h in INTRANET_WEBVPN_FALLBACK_HOSTS and has_webvpn_ticket:
        return "webvpn"
    return "direct"


class BuaaTransport:
    """Route-aware HTTP client with dual-slot CookieJar and CAS SSO handling."""

    def __init__(
        self,
        *,
        store: ConfigStore | None = None,
        session: DualSlotSession | None = None,
        route: str = "auto",
        timeout: float = 20.0,
        user_agent: str = DEFAULT_USER_AGENT,
        reauth_callback: Callable[[BuaaTransport], bool] | None = None,
        raw_sender: Callable[..., HttpResponse] | None = None,
    ) -> None:
        self.store = store
        self.session = session if session is not None else (store.load_session() if store else DualSlotSession())
        self.route = route
        self.timeout = timeout
        self.user_agent = user_agent
        self.reauth_callback = reauth_callback
        self._raw_sender = raw_sender
        self._ssl_ctx = build_ssl_context()
        self._jars: dict[str, http.cookiejar.CookieJar] = {
            "direct": _cookiejar_from_records(self.session.direct),
            "webvpn": _cookiejar_from_records(self.session.webvpn),
        }
        self._reauth_attempted = False

    def jar(self, slot_name: str) -> http.cookiejar.CookieJar:
        return self._jars[slot_name]

    def get_cookie(self, name: str, *, route: str = "direct", domain_contains: str = "") -> str | None:
        for c in self._jars[route]:
            if c.name == name and (not domain_contains or domain_contains.lower() in c.domain.lower()):
                return c.value
        return None

    def set_cookie(self, slot_name: str, record: CookieRecord) -> None:
        self.session.upsert(slot_name, record)
        self._jars[slot_name] = _cookiejar_from_records(self.session.slot(slot_name))

    def persist_session(self) -> None:
        _sync_jar_to_session(self._jars["direct"], self.session, "direct")
        _sync_jar_to_session(self._jars["webvpn"], self.session, "webvpn")
        if self.store is not None:
            self.store.save_session(self.session)

    def require_auth(self, *, route: str | None = None) -> None:
        r = route or self.route
        if not self.session.has_castgc():
            if self.reauth_callback and not self._reauth_attempted:
                self._reauth_attempted = True
                if self.reauth_callback(self) and self.session.has_castgc():
                    self._jars["direct"] = _cookiejar_from_records(self.session.direct)
                    self._jars["webvpn"] = _cookiejar_from_records(self.session.webvpn)
                    return
            raise AuthRequiredError(
                "尚未登录北航统一身份认证（缺少 CASTGC）。",
                hint="运行 `buaa-cli auth login` 弹窗登录，或 `buaa-cli auth login --username <学号> --password-stdin`。",
            )
        if r == "webvpn" and not self.session.has_webvpn_ticket():
            raise VpnRequiredError(
                "当前操作指定走 WebVPN，但会话中缺少 wengine_vpn_ticketd_buaa_edu_cn。",
                hint="请重新运行 `buaa-cli auth login`（默认同时激活 WebVPN）。",
            )

    def wire_url(self, logical_url: str, *, effective_route: str) -> str:
        if effective_route == "webvpn":
            return to_webvpn_url(logical_url)
        return logical_url

    def _send_once(
        self,
        method: str,
        wire_url: str,
        *,
        effective_route: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
        isolated_jar: http.cookiejar.CookieJar | None = None,
    ) -> HttpResponse:
        if self._raw_sender is not None:
            return self._raw_sender(
                method=method,
                url=wire_url,
                route=effective_route,
                headers=headers,
                body=body,
                timeout=timeout,
            )

        jar = isolated_jar if isolated_jar is not None else self._jars[effective_route]
        opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(jar),
            urllib.request.HTTPSHandler(context=self._ssl_ctx),
            _NoRedirectHandler(),
        )
        req = urllib.request.Request(wire_url, data=body, headers=headers, method=method.upper())
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read()
                resp_headers = dict(resp.headers.items())
                status = resp.status
                final_url = resp.geturl()
        except urllib.error.HTTPError as exc:
            raw = exc.read() if exc.fp is not None else b""
            resp_headers = dict(exc.headers.items()) if exc.headers else {}
            status = exc.code
            final_url = wire_url
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
            raise NetworkError(f"网络请求失败（{wire_url}）：{exc}") from exc

        if isolated_jar is None:
            _sync_jar_to_session(jar, self.session, effective_route)
        logical = from_webvpn_url(final_url) if effective_route == "webvpn" else final_url
        return HttpResponse(
            status=status,
            url=final_url,
            logical_url=logical,
            headers=resp_headers,
            body=raw,
            route=effective_route,
        )

    def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | list[tuple[str, Any]] | None = None,
        headers: dict[str, str] | None = None,
        form: dict[str, Any] | list[tuple[str, Any]] | None = None,
        json_body: Any = None,
        data: bytes | None = None,
        route: str | None = None,
        follow_redirects: bool = True,
        max_redirects: int = MAX_REDIRECTS,
        timeout: float | None = None,
        isolated_jar: http.cookiejar.CookieJar | None = None,
    ) -> HttpResponse:
        """Perform an HTTP request with domain routing, optional auto-WebVPN fallback and redirects."""
        if params:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}{urllib.parse.urlencode(params, doseq=True)}"

        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        requested_route = route or self.route
        eff_route = resolve_route_for_host(
            host,
            requested=requested_route,
            has_webvpn_ticket=self.session.has_webvpn_ticket(),
        )

        req_headers = {"User-Agent": self.user_agent}
        if headers:
            req_headers.update(headers)

        body_bytes: bytes | None = data
        if json_body is not None:
            body_bytes = json.dumps(json_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json; charset=utf-8")
        elif form is not None:
            body_bytes = urllib.parse.urlencode(form, doseq=True).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded; charset=utf-8")

        req_timeout = timeout or self.timeout
        if eff_route == "direct" and requested_route == "auto" and host in INTRANET_WEBVPN_FALLBACK_HOSTS:
            # Fast intranet probe before reporting VPN_REQUIRED
            req_timeout = min(req_timeout, 4.0)

        try:
            resp = self._send_following(
                method,
                url,
                effective_route=eff_route,
                headers=req_headers,
                body=body_bytes,
                follow_redirects=follow_redirects,
                max_redirects=max_redirects,
                timeout=req_timeout,
                isolated_jar=isolated_jar,
            )
            return resp
        except NetworkError:
            if (
                eff_route == "direct"
                and requested_route == "auto"
                and host in INTRANET_WEBVPN_FALLBACK_HOSTS
            ):
                if not self.session.has_webvpn_ticket():
                    raise VpnRequiredError(
                        f"校外无法直连校内主机 {host}，且当前会话未激活 WebVPN。",
                        hint="请连接校园网，或执行 `buaa-cli auth login` 激活 d.buaa.edu.cn WebVPN 会话。",
                    ) from None
                return self._send_following(
                    method,
                    url,
                    effective_route="webvpn",
                    headers=req_headers,
                    body=body_bytes,
                    follow_redirects=follow_redirects,
                    max_redirects=max_redirects,
                    timeout=timeout or self.timeout,
                    isolated_jar=isolated_jar,
                )
            raise

    def _send_following(
        self,
        method: str,
        logical_url: str,
        *,
        effective_route: str,
        headers: dict[str, str],
        body: bytes | None,
        follow_redirects: bool,
        max_redirects: int,
        timeout: float,
        isolated_jar: http.cookiejar.CookieJar | None,
    ) -> HttpResponse:
        cur_method = method.upper()
        cur_logical = logical_url
        cur_body = body
        cur_headers = dict(headers)

        for _ in range(max_redirects + 1):
            wire = self.wire_url(cur_logical, effective_route=effective_route)
            resp = self._send_once(
                cur_method,
                wire,
                effective_route=effective_route,
                headers=cur_headers,
                body=cur_body,
                timeout=timeout,
                isolated_jar=isolated_jar,
            )
            if not follow_redirects or resp.status not in (301, 302, 303, 307, 308):
                return resp
            loc = resp.header("Location")
            if not loc:
                return resp

            resolved_wire = urllib.parse.urljoin(wire, loc)
            if effective_route == "webvpn":
                resolved_parsed = urllib.parse.urlsplit(resolved_wire)
                if (resolved_parsed.hostname or "").lower() == WEBVPN_HOST:
                    cur_logical = from_webvpn_url(resolved_wire)
                else:
                    cur_logical = resolved_wire
            else:
                cur_logical = resolved_wire

            if resp.status in (301, 302, 303):
                cur_method = "GET"
                cur_body = None
                cur_headers.pop("Content-Type", None)

        raise ApiError(f"重定向次数超过上限（{max_redirects}）：{logical_url}")

    def _cas_exchange_once(
        self,
        service_url: str,
        *,
        route: str | None = None,
        isolated_jar: http.cookiejar.CookieJar | None = None,
    ) -> HttpResponse:
        parsed_service = urllib.parse.urlsplit(service_url)
        service_host = (parsed_service.hostname or "").lower()
        requested_route = route or self.route
        target_route = resolve_route_for_host(
            service_host,
            requested=requested_route,
            has_webvpn_ticket=self.session.has_webvpn_ticket(),
        )
        login_url = f"{SSO_LOGIN_URL}?service={urllib.parse.quote(service_url, safe='')}"

        if target_route == "webvpn":
            # Obtain CAS ST directly from sso.buaa.edu.cn (which always holds valid CASTGC
            # in direct slot), then redeem that ticket on the target host via WebVPN.
            sso_resp = self.request("GET", login_url, route="direct", follow_redirects=False)
            loc = sso_resp.header("Location")
            if sso_resp.status in (301, 302, 303, 307, 308) and loc:
                ticket_url = urllib.parse.urljoin(login_url, loc)
                return self.request(
                    "GET",
                    ticket_url,
                    route="webvpn",
                    follow_redirects=True,
                    isolated_jar=isolated_jar,
                )
            return sso_resp

        return self.request(
            "GET",
            login_url,
            route=target_route,
            follow_redirects=True,
            isolated_jar=isolated_jar,
        )

    def cas_activate(
        self,
        service_url: str,
        *,
        route: str | None = None,
        isolated_jar: http.cookiejar.CookieJar | None = None,
    ) -> HttpResponse:
        """Follow CAS SSO ticket exchange for a target business service URL."""
        self.require_auth(route=route)
        resp = self._cas_exchange_once(service_url, route=route, isolated_jar=isolated_jar)
        if self.is_sso_login_response(resp):
            # Attempt silent renewal once if user saved credentials
            if self.reauth_callback and not self._reauth_attempted:
                self._reauth_attempted = True
                if self.reauth_callback(self):
                    self._jars["direct"] = _cookiejar_from_records(self.session.direct)
                    self._jars["webvpn"] = _cookiejar_from_records(self.session.webvpn)
                    resp = self._cas_exchange_once(service_url, route=route, isolated_jar=isolated_jar)
                    if not self.is_sso_login_response(resp):
                        return resp
            raise AuthExpiredError(
                "北航统一身份认证会话已过期（CAS 退回登录页）。",
                hint="请运行 `buaa-cli auth login` 重新认证，或使用 `--save-credentials` 开启自动续票。",
            )
        return resp

    @staticmethod
    def is_sso_login_response(resp: HttpResponse) -> bool:
        parsed = urllib.parse.urlsplit(resp.logical_url)
        host = (parsed.hostname or "").lower()
        if host == SSO_HOST and parsed.path.startswith("/login"):
            return True
        if host == WEBVPN_HOST and parsed.path.startswith("/login"):
            return True
        if resp.status == 401:
            return True
        if resp.status == 200 and 'name="execution"' in resp.text and "sso.buaa.edu.cn" in resp.text:
            return True
        return False


def probe_url(url: str, *, timeout: float = 6.0) -> dict[str, Any]:
    """Perform one unauthenticated HEAD/GET connectivity probe with system TLS."""
    ctx = build_ssl_context()
    req = urllib.request.Request(url, headers={"User-Agent": DEFAULT_USER_AGENT}, method="GET")
    started = time.monotonic()
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ctx),
        _NoRedirectHandler(),
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = resp.status
            loc = resp.headers.get("Location")
    except urllib.error.HTTPError as exc:
        status = exc.code
        loc = exc.headers.get("Location") if exc.headers else None
    except Exception as exc:
        return {
            "url": url,
            "reachable": False,
            "error": str(exc),
            "latency_ms": round((time.monotonic() - started) * 1000, 1),
        }
    return {
        "url": url,
        "reachable": True,
        "status": status,
        "location": loc,
        "latency_ms": round((time.monotonic() - started) * 1000, 1),
    }
