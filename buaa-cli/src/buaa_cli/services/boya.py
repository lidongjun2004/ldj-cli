"""Boya general-education courses (`bykc.buaa.edu.cn/sscv`) read & guarded write client.

Protocol aligned with UBAA & fontlos/buaa-api 2026:
- CAS login: `https://bykc.buaa.edu.cn/sscv/cas/login` -> captures `cas-login?token=...`
- Every `/sscv/*` POST request uses random AES-128-ECB body + RSA PKCS#1 v1.5 `Ak`/`Sk` headers
- Endpoints:
  - `getAllConfig`, `queryStudentSemesterCourseByPage`, `queryCourseById`
  - `queryChosenCourse`, `queryStatisticByUserId`
  - `choseCourse` (enroll, guarded by --dry-run / --yes)
  - `delChosenCourse` (drop, guarded by --dry-run / --yes)
"""

from __future__ import annotations

import json
import time
import urllib.parse
from datetime import datetime
from typing import Any

from buaa_cli.crypto import boya_decrypt_response, boya_encrypt_request
from buaa_cli.errors import ApiError, AuthExpiredError, InvalidArgumentError
from buaa_cli.formatting import CST
from buaa_cli.guard import WritePlan, guard_write
from buaa_cli.transport import BuaaTransport

BOYA_BASE = "https://bykc.buaa.edu.cn/sscv"
BOYA_CAS_SERVICE = f"{BOYA_BASE}/cas/login"


def _activate_boya(transport: BuaaTransport) -> str:
    """Authenticate to Boya via CAS and extract `token` from `cas-login?token=...`."""
    resp = transport.cas_activate(BOYA_CAS_SERVICE)
    parsed = urllib.parse.urlsplit(resp.logical_url)
    qs = urllib.parse.parse_qs(parsed.query)
    token = (qs.get("token") or [""])[0]
    if not token and "?" in parsed.fragment:
        fqs = urllib.parse.parse_qs(parsed.fragment.split("?", 1)[1])
        token = (fqs.get("token") or [""])[0]
    if not token:
        raise AuthExpiredError(
            "博雅 CAS 登录未返回业务 token。",
            hint="请重新运行 `buaa-cli auth login`。",
        )
    return token


def _boya_call(
    transport: BuaaTransport,
    endpoint: str,
    payload: dict[str, Any],
    *,
    token: str,
) -> Any:
    url = f"{BOYA_BASE}/{endpoint.lstrip('/')}"
    body_b64, ak, sk, aes_key = boya_encrypt_request(payload)
    ts = str(int(time.time() * 1000))
    headers = {
        "Authtoken": token,
        "Auth_token": token,
        "Ak": ak,
        "Sk": sk,
        "Ts": ts,
        "Content-Type": "application/json; charset=utf-8",
    }
    # Boya expects the JSON-encoded Base64 string as the raw HTTP body
    resp = transport.request(
        "POST",
        url,
        data=json.dumps(body_b64).encode("utf-8"),
        headers=headers,
    )
    if resp.status != 200:
        raise ApiError(f"博雅接口 {endpoint} 返回 HTTP {resp.status}。")
    decrypted = boya_decrypt_response(resp.body, aes_key)
    if isinstance(decrypted, dict):
        status = decrypted.get("status")
        if status not in (0, "0", 200, "200", None):
            raise ApiError(f"博雅接口 {endpoint} 业务报错（status={status}）：{decrypted.get('errmsg') or decrypted}")
        return decrypted.get("data", decrypted)
    return decrypted


def _select_current_semester(config_data: Any) -> dict[str, str]:
    semesters = config_data.get("semester") if isinstance(config_data, dict) else config_data
    if not isinstance(semesters, list) or not semesters:
        raise ApiError("无法获取博雅学期配置。")
    now = datetime.now(CST).replace(tzinfo=None)
    chosen = None
    for sem in semesters:
        if not isinstance(sem, dict):
            continue
        start_s = str(sem.get("semesterStartDate") or sem.get("startDate") or "")
        end_s = str(sem.get("semesterEndDate") or sem.get("endDate") or "")
        try:
            st = datetime.fromisoformat(start_s.replace(" ", "T")[:19])
            ed = datetime.fromisoformat(end_s.replace(" ", "T")[:19])
            if st <= now <= ed:
                chosen = {"startDate": start_s, "endDate": end_s, "name": str(sem.get("semesterName") or "")}
                break
        except ValueError:
            continue
    if chosen is None:
        first = semesters[0] if isinstance(semesters[0], dict) else {}
        chosen = {
            "startDate": str(first.get("semesterStartDate") or first.get("startDate") or ""),
            "endDate": str(first.get("semesterEndDate") or first.get("endDate") or ""),
            "name": str(first.get("semesterName") or ""),
        }
    return chosen


def list_boya_courses(
    transport: BuaaTransport,
    *,
    page: int = 1,
    size: int = 20,
    include_expired: bool = False,
) -> dict[str, Any]:
    """List semester Boya courses."""
    token = _activate_boya(transport)
    data = _boya_call(
        transport,
        "queryStudentSemesterCourseByPage",
        {"pageNumber": page, "pageSize": size},
        token=token,
    )
    rows = data.get("content") if isinstance(data, dict) else (data if isinstance(data, list) else [])
    items = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        item = {
            "id": r.get("id"),
            "name": str(r.get("courseName") or ""),
            "position": str(r.get("coursePosition") or ""),
            "teacher": str(r.get("courseTeacher") or ""),
            "start_date": str(r.get("courseStartDate") or ""),
            "end_date": str(r.get("courseEndDate") or ""),
            "select_start": str(r.get("courseSelectStartDate") or ""),
            "select_end": str(r.get("courseSelectEndDate") or ""),
            "capacity": r.get("courseMaxCount"),
            "current_count": r.get("courseCurrentCount"),
            "selected": bool(r.get("selected", False)),
            "state": str(r.get("state") or ""),
        }
        if not include_expired and item["state"] in ("已过期", "选课结束"):
            continue
        items.append(item)
    return {
        "page": page,
        "size": size,
        "count": len(items),
        "items": items,
        "verification": "protocol-aligned-pending-auth-test",
    }


def list_my_boya(transport: BuaaTransport) -> dict[str, Any]:
    """List courses already enrolled by the user in the current Boya semester."""
    token = _activate_boya(transport)
    cfg = _boya_call(transport, "getAllConfig", {}, token=token)
    sem = _select_current_semester(cfg)
    data = _boya_call(
        transport,
        "queryChosenCourse",
        {"startDate": sem["startDate"], "endDate": sem["endDate"]},
        token=token,
    )
    rows = data.get("courseList") if isinstance(data, dict) else (data if isinstance(data, list) else [])
    items = []
    for entry in rows or []:
        if not isinstance(entry, dict):
            continue
        cinfo = entry.get("courseInfo") if isinstance(entry.get("courseInfo"), dict) else entry
        items.append(
            {
                "record_id": entry.get("id"),
                "course_id": cinfo.get("id"),
                "name": str(cinfo.get("courseName") or "未知课程"),
                "position": str(cinfo.get("coursePosition") or ""),
                "start_date": str(cinfo.get("courseStartDate") or ""),
                "end_date": str(cinfo.get("courseEndDate") or ""),
                "checkin": entry.get("checkin"),
                "pass_status": entry.get("pass"),
            }
        )
    return {
        "semester": sem,
        "count": len(items),
        "items": items,
        "verification": "protocol-aligned-pending-auth-test",
    }


def fetch_boya_stats(transport: BuaaTransport) -> dict[str, Any]:
    """Fetch personal Boya completion statistics."""
    token = _activate_boya(transport)
    data = _boya_call(transport, "queryStatisticByUserId", {}, token=token)
    return {
        "statistics": data,
        "verification": "protocol-aligned-pending-auth-test",
    }


def enroll_boya_course(
    transport: BuaaTransport,
    *,
    course_id: int,
    dry_run: bool = False,
    yes: bool = False,
) -> dict[str, Any]:
    """Enroll in a Boya course (guarded by --dry-run / --yes)."""
    if course_id <= 0:
        raise InvalidArgumentError("course_id 必须为正整数。")
    payload = {"courseId": course_id}
    plan = WritePlan(
        action="boya.enroll",
        target=f"courseId={course_id}",
        method="POST",
        url=f"{BOYA_BASE}/choseCourse",
        summary=f"选报博雅课程 ID={course_id}",
        payload=payload,
    )
    preview = guard_write(plan, dry_run=dry_run, yes=yes)
    if preview is not None:
        return preview

    token = _activate_boya(transport)
    res = _boya_call(transport, "choseCourse", payload, token=token)
    return {
        "dry_run": False,
        "executed": True,
        "course_id": course_id,
        "response": res,
    }


def drop_boya_course(
    transport: BuaaTransport,
    *,
    course_id: int,
    dry_run: bool = False,
    yes: bool = False,
) -> dict[str, Any]:
    """Drop an enrolled Boya course (strictly guarded by --dry-run / --yes)."""
    if course_id <= 0:
        raise InvalidArgumentError("course_id 必须为正整数。")
    payload = {"id": course_id}
    plan = WritePlan(
        action="boya.drop",
        target=f"id={course_id}",
        method="POST",
        url=f"{BOYA_BASE}/delChosenCourse",
        summary=f"退选博雅课程 ID={course_id}",
        payload=payload,
        irreversible=True,
    )
    preview = guard_write(plan, dry_run=dry_run, yes=yes)
    if preview is not None:
        return preview

    token = _activate_boya(transport)
    res = _boya_call(transport, "delChosenCourse", payload, token=token)
    return {
        "dry_run": False,
        "executed": True,
        "course_id": course_id,
        "response": res,
    }
