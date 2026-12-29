"""Smart Classroom / iClass (`iclass.buaa.edu.cn:8346/8347`) READ-ONLY schedule & sign-in status.

Strictly read-only query of today's classes and whether each class is already
signed in. Never performs spoofed-location check-in or automated attendance.

Live-verified 2026-12 flow:
- 8346 CAS bootstrap runs via `transport.cas_activate` (direct SSO ticket -> WebVPN
  redemption when off-campus) inside a dedicated isolated CookieJar so 8346
  `JSESSIONID` never collides with 8347 or poisons primary `session.json`.
- 8347 `login.action` & `get_stu_course_sched.action` run in their own isolated jar.
"""

from __future__ import annotations

import http.cookiejar
import urllib.parse
from datetime import datetime
from typing import Any

from buaa_cli.errors import ApiError, AuthExpiredError
from buaa_cli.formatting import CST
from buaa_cli.transport import BuaaTransport

ICLASS_8346_ENTRY = "https://iclass.buaa.edu.cn:8346/?type=jumpMyCenter"
ICLASS_8347_LOGIN = "https://iclass.buaa.edu.cn:8347/app/user/login.action"
ICLASS_8347_TODAY = "https://iclass.buaa.edu.cn:8347/app/course/get_stu_course_sched.action"
ICLASS_8347_TIMESTAMP = "https://iclass.buaa.edu.cn:8347/app/common/get_timestamp.action"


def _extract_login_name(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    qs = urllib.parse.parse_qs(parsed.query)
    return (qs.get("loginName") or [""])[0]


def _build_isolated_jar(transport: BuaaTransport) -> http.cookiejar.CookieJar:
    """Clone non-iclass cookies so 8346/8347 JSESSIONIDs stay strictly isolated."""
    isolated = http.cookiejar.CookieJar()
    for slot in ("direct", "webvpn"):
        for c in transport.jar(slot):
            if "iclass.buaa.edu.cn" not in c.domain.lstrip(".").lower():
                isolated.set_cookie(c)
    return isolated


def _resolve_iclass_session(
    transport: BuaaTransport,
) -> tuple[str, str, http.cookiejar.CookieJar]:
    """Bootstrap iClass 8346 -> 8347 and return `(user_id, session_id, jar_8347)`."""
    transport.require_auth()

    jar_8346 = _build_isolated_jar(transport)
    resp = transport.cas_activate(ICLASS_8346_ENTRY, isolated_jar=jar_8346)
    login_name = _extract_login_name(resp.logical_url)

    # WebVPN 8346 deadlock recovery: touch 8347 get_timestamp once and retry 8346
    if not login_name and resp.route == "webvpn" and resp.status == 200:
        transport.request("GET", ICLASS_8347_TIMESTAMP, route="webvpn", follow_redirects=False)
        resp = transport.cas_activate(ICLASS_8346_ENTRY, route="webvpn", isolated_jar=_build_isolated_jar(transport))
        login_name = _extract_login_name(resp.logical_url)

    if not login_name:
        if transport.is_sso_login_response(resp):
            raise AuthExpiredError("智慧教室 SSO 会话已过期。", hint="请执行 buaa-cli auth login。")
        raise ApiError("智慧教室 8346 引导未返回 loginName 参数（可能需要校园网或 WebVPN）。")

    jar_8347 = _build_isolated_jar(transport)
    login_resp = transport.request(
        "GET",
        ICLASS_8347_LOGIN,
        params={"phone": login_name, "password": "", "verificationType": "2", "verificationUrl": ""},
        isolated_jar=jar_8347,
    )
    payload = login_resp.json()
    if not isinstance(payload, dict) or str(payload.get("STATUS")) not in ("0", "200"):
        raise ApiError(f"智慧教室 8347 业务登录失败：{payload}")
    result = payload.get("result") or {}
    user_id = str(result.get("id") or "")
    session_id = str(result.get("sessionId") or "")
    if not user_id or not session_id:
        raise ApiError("智慧教室业务登录缺少 id 或 sessionId。")
    return user_id, session_id, jar_8347


def parse_iclass_today(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse 8347 `get_stu_course_sched.action` response into clean read-only records."""
    if not isinstance(payload, dict):
        raise ApiError("智慧教室今日课表返回格式异常。")
    status = str(payload.get("STATUS") or "")
    if status == "2":
        # Upstream uses STATUS="2" for empty daily schedule
        return []
    if status not in ("0", "200"):
        raise ApiError(f"智慧教室今日课表接口返回非成功状态 STATUS={status}: {payload.get('ERRMSG') or ''}")
    rows = payload.get("result")
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise ApiError("智慧教室今日课表 result 字段不是列表。")

    items: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_sign = row.get("signStatus")
        signed = str(raw_sign) in ("1", "true", "True", "已签到")
        items.append(
            {
                "schedule_id": str(row.get("id") or ""),
                "course_name": str(row.get("courseName") or ""),
                "teacher": str(row.get("teacherName") or ""),
                "classroom": str(row.get("classroomName") or ""),
                "begin_time": str(row.get("classBeginTime") or ""),
                "end_time": str(row.get("classEndTime") or ""),
                "signed": signed,
                "sign_status_raw": raw_sign,
                "sign_status_label": "已签到" if signed else ("未签到" if raw_sign is not None else "未知"),
            }
        )
    return items


def fetch_iclass_today(
    transport: BuaaTransport,
    *,
    date_str: str | None = None,
) -> dict[str, Any]:
    """Query today's iClass classes and read-only check-in status."""
    user_id, session_id, jar_8347 = _resolve_iclass_session(transport)
    compact_date = (date_str or datetime.now(CST).strftime("%Y-%m-%d")).replace("-", "")
    resp = transport.request(
        "GET",
        ICLASS_8347_TODAY,
        params={"id": user_id, "dateStr": compact_date},
        headers={"sessionId": session_id, "Accept": "application/json"},
        isolated_jar=jar_8347,
    )
    items = parse_iclass_today(resp.json())
    return {
        "date": date_str or datetime.now(CST).strftime("%Y-%m-%d"),
        "read_only": True,
        "count": len(items),
        "signed_count": sum(1 for x in items if x["signed"]),
        "unsigned_count": sum(1 for x in items if not x["signed"]),
        "items": items,
        "verification": "live-verified",
    }
