"""Campus venues & study rooms (`cgyy.buaa.edu.cn`) read & guarded write client.

Live-verified 2026-12 protocol:
- SSO activation: `GET /venue-zhjs-server/sso/manageLogin` -> cookie `sso_buaa_zhjs_token`
  (issued with `Domain=buaa.edu.cn`, Path=`/`)
- Business login: `POST /api/login` with `Sso-Token` -> `data.token.access_token` (`cgAuthorization`)
- Every API call carries MD5 `sign`, `app-key`, `timestamp`, and `nocache`
- Read: `/api/front/website/venues` (`data.content` page), `/api/reservation/day/info`, `/api/orders/mine`
- Write: `/api/reservation/order/submit` & `/api/orders/new/cancel/{id}` (guarded)
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from typing import Any

from buaa_cli.crypto import CGYY_APP_KEY, cgyy_sign
from buaa_cli.errors import ApiError, AuthExpiredError, InvalidArgumentError
from buaa_cli.formatting import CST
from buaa_cli.guard import WritePlan, guard_write
from buaa_cli.transport import BuaaTransport

CGYY_BASE = "https://cgyy.buaa.edu.cn"
CGYY_SERVER = f"{CGYY_BASE}/venue-zhjs-server"
CGYY_SSO_ENTRY = f"{CGYY_SERVER}/sso/manageLogin"
CGYY_REFERER = f"{CGYY_BASE}/venue-zhjs/"


def _cgyy_signed_headers(
    path: str,
    params: dict[str, Any],
    *,
    access_token: str | None = None,
    sso_token: str | None = None,
) -> dict[str, str]:
    ts = int(time.time() * 1000)
    sign = cgyy_sign(path, params, ts)
    hdrs = {
        "Accept": "application/json, text/plain, */*",
        "Referer": CGYY_REFERER,
        "app-key": CGYY_APP_KEY,
        "timestamp": str(ts),
        "sign": sign,
    }
    if access_token:
        hdrs["cgAuthorization"] = access_token
    if sso_token:
        hdrs["Sso-Token"] = sso_token
    return hdrs


def _activate_cgyy(transport: BuaaTransport) -> str:
    last_payload: Any = None
    for attempt in range(2):
        transport.cas_activate(CGYY_SSO_ENTRY)
        sso_token = transport.get_cookie("sso_buaa_zhjs_token", route="direct", domain_contains="buaa.edu.cn")
        if not sso_token:
            sso_token = transport.get_cookie("sso_buaa_zhjs_token", route="webvpn", domain_contains="buaa.edu.cn")
        if not sso_token:
            raise AuthExpiredError("场馆系统未下发 sso_buaa_zhjs_token Cookie。")

        path = "/api/login"
        hdrs = _cgyy_signed_headers(path, {}, sso_token=sso_token)
        resp = transport.request("POST", f"{CGYY_SERVER}{path}", form={}, headers=hdrs)
        payload = resp.json()
        if isinstance(payload, dict) and payload.get("code") == 200:
            token = str(((payload.get("data") or {}).get("token") or {}).get("access_token") or "")
            if not token:
                raise AuthExpiredError("场馆登录未返回 access_token。")
            return token
        last_payload = payload
        if attempt == 0 and isinstance(payload, dict) and payload.get("code") == 500:
            continue
        break
    raise ApiError(f"场馆业务登录失败：{last_payload}")


def _cgyy_get(transport: BuaaTransport, path: str, params: dict[str, Any], *, token: str) -> Any:
    q = {**params, "nocache": str(int(time.time() * 1000))}
    hdrs = _cgyy_signed_headers(path, q, access_token=token)
    resp = transport.request("GET", f"{CGYY_SERVER}{path}", params=q, headers=hdrs)
    payload = resp.json()
    if not isinstance(payload, dict) or payload.get("code") != 200:
        raise ApiError(f"场馆接口 {path} 返回错误：{payload}")
    return payload.get("data")


def list_venues(transport: BuaaTransport) -> dict[str, Any]:
    """List available campus venues and study room sites."""
    token = _activate_cgyy(transport)
    data = _cgyy_get(
        transport,
        "/api/front/website/venues",
        {"page": -1, "size": -1, "reservationRoleId": 3},
        token=token,
    )
    if isinstance(data, dict):
        venue_rows = data.get("content") or data.get("list") or []
    elif isinstance(data, list):
        venue_rows = data
    else:
        venue_rows = []

    sites: list[dict[str, Any]] = []
    for v in venue_rows:
        if not isinstance(v, dict):
            continue
        sub = v.get("siteList")
        if isinstance(sub, list) and sub:
            for s in sub:
                if isinstance(s, dict):
                    sites.append(
                        {
                            "site_id": s.get("id"),
                            "site_name": str(s.get("siteName") or s.get("name") or ""),
                            "venue_name": str(v.get("venueName") or ""),
                            "campus_name": str(v.get("campusName") or ""),
                        }
                    )
        else:
            sites.append(
                {
                    "site_id": v.get("id"),
                    "site_name": str(v.get("siteName") or v.get("venueName") or ""),
                    "venue_name": str(v.get("venueName") or ""),
                    "campus_name": str(v.get("campusName") or ""),
                }
            )
    return {
        "count": len(sites),
        "items": sites,
        "verification": "live-verified",
    }


def list_venue_slots(
    transport: BuaaTransport,
    *,
    site_id: str,
    date_str: str | None = None,
) -> dict[str, Any]:
    """Query daily slot availability for a venue/study room site."""
    if not site_id.strip():
        raise InvalidArgumentError("site_id 不能为空。")
    day = date_str or datetime.now(CST).strftime("%Y-%m-%d")
    token = _activate_cgyy(transport)
    data = _cgyy_get(
        transport,
        "/api/reservation/day/info",
        {"searchDate": day, "venueSiteId": site_id.strip()},
        token=token,
    )
    return {
        "site_id": site_id.strip(),
        "date": day,
        "data": data if isinstance(data, dict) else {},
        "verification": "live-verified",
    }


def book_venue(
    transport: BuaaTransport,
    *,
    site_id: str,
    space_id: str,
    time_ids: list[str],
    date_str: str,
    phone: str,
    theme: str = "学习研讨",
    purpose_type: str = "1",
    joiner_num: int = 1,
    dry_run: bool = False,
    yes: bool = False,
) -> dict[str, Any]:
    """Submit a venue/study room reservation (guarded by --dry-run / --yes)."""
    if not site_id.strip() or not space_id.strip() or not time_ids:
        raise InvalidArgumentError("site_id、space_id 与至少一个 time_id 均必填。")
    order_json = json.dumps(
        [{"spaceId": space_id, "timeId": tid} for tid in time_ids],
        separators=(",", ":"),
    )
    form = {
        "venueSiteId": site_id,
        "reservationDate": date_str,
        "reservationOrderJson": order_json,
        "phone": phone,
        "theme": theme,
        "purposeType": purpose_type,
        "joinerNum": str(joiner_num),
        "activityContent": theme,
        "isPhilosophySocialSciences": "0",
        "isOffSchoolJoiner": "0",
    }
    plan = WritePlan(
        action="venue.book",
        target=f"site={site_id} space={space_id} date={date_str} times={','.join(time_ids)}",
        method="POST",
        url=f"{CGYY_SERVER}/api/reservation/order/submit",
        summary=f"预约场馆/研讨室（站点 {site_id}，房间 {space_id}，日期 {date_str}）",
        payload={**form, "phone": "***"},
    )
    preview = guard_write(plan, dry_run=dry_run, yes=yes)
    if preview is not None:
        return preview

    token = _activate_cgyy(transport)
    path = "/api/reservation/order/submit"
    hdrs = _cgyy_signed_headers(path, form, access_token=token)
    resp = transport.request("POST", f"{CGYY_SERVER}{path}", form=form, headers=hdrs)
    payload = resp.json()
    if not isinstance(payload, dict) or payload.get("code") != 200:
        raise ApiError(f"场馆预约提交失败：{payload}")
    return {
        "dry_run": False,
        "executed": True,
        "site_id": site_id,
        "space_id": space_id,
        "date": date_str,
        "response": payload,
    }


def cancel_venue_order(
    transport: BuaaTransport,
    *,
    order_id: int,
    dry_run: bool = False,
    yes: bool = False,
) -> dict[str, Any]:
    """Cancel an existing venue/study room order (guarded by --dry-run / --yes)."""
    if order_id <= 0:
        raise InvalidArgumentError("order_id 必须为正整数。")
    path = f"/api/orders/new/cancel/{order_id}"
    plan = WritePlan(
        action="venue.cancel",
        target=f"order_id={order_id}",
        method="POST",
        url=f"{CGYY_SERVER}{path}",
        summary=f"取消场馆/研讨室订单 #{order_id}",
        payload={"order_id": order_id},
        irreversible=True,
    )
    preview = guard_write(plan, dry_run=dry_run, yes=yes)
    if preview is not None:
        return preview

    token = _activate_cgyy(transport)
    hdrs = _cgyy_signed_headers(path, {}, access_token=token)
    resp = transport.request("POST", f"{CGYY_SERVER}{path}", form={}, headers=hdrs)
    payload = resp.json()
    if not isinstance(payload, dict) or payload.get("code") != 200:
        raise ApiError(f"取消场馆订单失败：{payload}")
    return {
        "dry_run": False,
        "executed": True,
        "order_id": order_id,
        "response": payload,
    }
