"""BUAA Library loans (`space.lib.buaa.edu.cn`, DIRECT_ONLY) & seat booking (`booking.lib.buaa.edu.cn`).

Protocol aligned with UBAA 2026-11-29:
- Book loans (DIRECT_ONLY):
  - CAS: `https://space.lib.buaa.edu.cn:443/meta-local/opac/cas/rosetta`
  - List: `GET /meta-local/opac/users/loans?page=N&pageSize=20`
  - Renew: `POST /meta-local/opac/users/batch_renew` (guarded by --dry-run / --yes)
- Seat booking (`booking.lib.buaa.edu.cn/v4/`):
  - CAS: `/v4/login/cas` -> `cas` code -> `POST /v4/login/user` -> bearer token
  - Query seats: `POST /v4/space/pcTopFor`, `/v4/Space/seat`, `/v4/member/seat`
  - Reserve: `POST /v4/Space/confirm` with date-keyed AES-128-CBC `aesjson` (guarded)
  - Cancel: `POST /v4/member/cancel` (guarded)
"""

from __future__ import annotations

import urllib.parse
from datetime import datetime
from typing import Any

from buaa_cli.crypto import libbook_encrypt_reserve
from buaa_cli.errors import ApiError, AuthExpiredError, InvalidArgumentError
from buaa_cli.formatting import CST
from buaa_cli.guard import WritePlan, guard_write
from buaa_cli.transport import BuaaTransport

SPACE_LIB_BASE = "https://space.lib.buaa.edu.cn"
SPACE_LIB_CAS = "https://space.lib.buaa.edu.cn:443/meta-local/opac/cas/rosetta"
SPACE_LIB_LOANS = f"{SPACE_LIB_BASE}/meta-local/opac/users/loans"
SPACE_LIB_RENEW = f"{SPACE_LIB_BASE}/meta-local/opac/users/batch_renew"

BOOKING_BASE = "https://booking.lib.buaa.edu.cn/v4"
BOOKING_CAS = f"{BOOKING_BASE}/login/cas"
BOOKING_USER_LOGIN = f"{BOOKING_BASE}/login/user"


def _space_lib_headers() -> dict[str, str]:
    return {
        "Accept": "application/json",
        "X-Hw-Lang": "chi",
        "X-Hw-explorer": "m",
        "X-CSRF-TOKEN": "",
    }


def fetch_library_loans(transport: BuaaTransport, *, page: int = 1, page_size: int = 20) -> dict[str, Any]:
    """Fetch current borrowed books from `space.lib.buaa.edu.cn` (DIRECT_ONLY)."""
    transport.require_auth(route="direct")
    resp = transport.request(
        "GET",
        SPACE_LIB_LOANS,
        params={"page": page, "pageSize": page_size},
        headers=_space_lib_headers(),
        route="direct",
    )
    if resp.status in (401, 403) or transport.is_sso_login_response(resp):
        transport.cas_activate(SPACE_LIB_CAS, route="direct")
        resp = transport.request(
            "GET",
            SPACE_LIB_LOANS,
            params={"page": page, "pageSize": page_size},
            headers=_space_lib_headers(),
            route="direct",
        )
    if resp.status != 200:
        raise ApiError(f"图书馆借阅列表返回 HTTP {resp.status}。")
    payload = resp.json()
    if not isinstance(payload, dict) or payload.get("code") != 0:
        raise ApiError(f"图书馆借阅接口报错：{payload}")
    data = payload.get("data") or {}
    raw_items = data.get("items") or []
    items = []
    for r in raw_items if isinstance(raw_items, list) else []:
        if not isinstance(r, dict):
            continue
        item_obj = r.get("item") if isinstance(r.get("item"), dict) else {}
        items.append(
            {
                "loan_id": str(r.get("loanId") or ""),
                "title": str(r.get("title") or ""),
                "author": str(r.get("author") or ""),
                "barcode": str(item_obj.get("barCode") or ""),
                "location": str(r.get("location") or ""),
                "loan_date": str(r.get("loanDate") or ""),
                "due_date": str(r.get("dueDate") or ""),
                "renew_times": r.get("renewTimes", 0),
                "status": str(r.get("loanStatus") or ""),
            }
        )
    return {
        "page": page,
        "total": data.get("total", len(items)),
        "count": len(items),
        "items": items,
        "verification": "protocol-aligned-pending-auth-test",
    }


def _activate_booking(transport: BuaaTransport) -> str:
    resp = transport.cas_activate(BOOKING_CAS)
    parsed = urllib.parse.urlsplit(resp.logical_url)
    qs = urllib.parse.parse_qs(parsed.query)
    cas_code = (qs.get("cas") or [""])[0]
    if not cas_code and "?" in parsed.fragment:
        fqs = urllib.parse.parse_qs(parsed.fragment.split("?", 1)[1])
        cas_code = (fqs.get("cas") or [""])[0]
    if not cas_code:
        raise AuthExpiredError("图书馆座位预约 CAS 未返回 cas 参数。")
    login_resp = transport.request("POST", BOOKING_USER_LOGIN, json_body={"cas": cas_code})
    payload = login_resp.json()
    member = ((payload.get("data") or {}).get("member") or {}) if isinstance(payload, dict) else {}
    token = str(member.get("token") or "")
    if not token:
        raise AuthExpiredError(f"图书馆座位预约业务登录未返回 token：{payload}")
    return token


def _booking_post(transport: BuaaTransport, path: str, body: dict[str, Any], *, token: str) -> Any:
    url = f"{BOOKING_BASE}/{path.lstrip('/')}"
    resp = transport.request(
        "POST",
        url,
        json_body=body,
        headers={
            "Authorization": f"bearer{token}",
            "Accept": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": "https://booking.lib.buaa.edu.cn",
            "Referer": "https://booking.lib.buaa.edu.cn/",
        },
    )
    payload = resp.json()
    if not isinstance(payload, dict):
        raise ApiError("图书馆座位接口返回格式异常。")
    code = payload.get("code")
    if code == 500 and payload.get("data") is None:
        raise ApiError("当前不在图书馆座位预约开放时段（08:00–20:00）。")
    if code not in (0, 1, "0", "1"):
        raise ApiError(f"图书馆座位接口报错（code={code}）：{payload.get('msg') or payload}")
    return payload.get("data")


def fetch_library_seats(
    transport: BuaaTransport,
    *,
    area_id: str | None = None,
    segment: str | None = None,
    day: str | None = None,
) -> dict[str, Any]:
    """Query library areas (when area_id omitted) or available seats in an area."""
    token = _activate_booking(transport)
    target_day = day or datetime.now(CST).strftime("%Y-%m-%d")
    if not area_id:
        data = _booking_post(transport, "space/pcTopFor", {"day": target_day}, token=token)
        return {
            "mode": "areas",
            "day": target_day,
            "areas": data if isinstance(data, list) else (data or {}),
            "verification": "protocol-aligned-pending-auth-test",
        }
    data = _booking_post(
        transport,
        "Space/seat",
        {"area": area_id, "segment": segment or "", "day": target_day, "startTime": "", "endTime": ""},
        token=token,
    )
    rows = data if isinstance(data, list) else (data.get("list", []) if isinstance(data, dict) else [])
    seats = []
    for s in rows:
        if not isinstance(s, dict):
            continue
        seats.append(
            {
                "seat_id": str(s.get("id") or ""),
                "name": str(s.get("name") or s.get("no") or ""),
                "available": s.get("status") == 1,
                "status": s.get("status"),
            }
        )
    return {
        "mode": "seats",
        "day": target_day,
        "area_id": area_id,
        "total": len(seats),
        "available_count": sum(1 for s in seats if s["available"]),
        "seats": seats,
        "verification": "protocol-aligned-pending-auth-test",
    }


def reserve_library_seat(
    transport: BuaaTransport,
    *,
    seat_id: str,
    segment: str,
    day: str,
    dry_run: bool = False,
    yes: bool = False,
) -> dict[str, Any]:
    """Reserve a library seat using AES-128-CBC `aesjson` (guarded by --dry-run / --yes)."""
    aesjson = libbook_encrypt_reserve(seat_id=seat_id, segment=segment, day=day)
    plan = WritePlan(
        action="library.reserve",
        target=f"seat={seat_id} segment={segment} day={day}",
        method="POST",
        url=f"{BOOKING_BASE}/Space/confirm",
        summary=f"预约图书馆座位 {seat_id}（日期 {day}，时段 {segment}）",
        payload={"seat_id": seat_id, "segment": segment, "day": day, "aesjson_len": len(aesjson)},
    )
    preview = guard_write(plan, dry_run=dry_run, yes=yes)
    if preview is not None:
        return preview

    token = _activate_booking(transport)
    res = _booking_post(transport, "Space/confirm", {"aesjson": aesjson}, token=token)
    return {
        "dry_run": False,
        "executed": True,
        "seat_id": seat_id,
        "day": day,
        "response": res,
    }


def cancel_library_reservation(
    transport: BuaaTransport,
    *,
    reservation_id: str,
    dry_run: bool = False,
    yes: bool = False,
) -> dict[str, Any]:
    """Cancel an existing library seat reservation (guarded by --dry-run / --yes)."""
    if not reservation_id.strip():
        raise InvalidArgumentError("reservation_id 不能为空。")
    plan = WritePlan(
        action="library.cancel",
        target=f"reservation={reservation_id}",
        method="POST",
        url=f"{BOOKING_BASE}/member/cancel",
        summary=f"取消图书馆座位预约 {reservation_id}",
        payload={"id": reservation_id},
        irreversible=True,
    )
    preview = guard_write(plan, dry_run=dry_run, yes=yes)
    if preview is not None:
        return preview

    token = _activate_booking(transport)
    res = _booking_post(transport, "member/cancel", {"id": reservation_id}, token=token)
    return {
        "dry_run": False,
        "executed": True,
        "reservation_id": reservation_id,
        "response": res,
    }
