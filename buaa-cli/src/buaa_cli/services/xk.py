"""Course selection (`byxk.buaa.edu.cn`) query, search, select & drop with safety guards.

Protocol aligned with `fontlos/buaa-api/src/api/srs` 2026:
- CAS login: `https://byxk.buaa.edu.cn/xsxk/auth/cas` (sets `token` cookie used in `Authorization`)
  - Outside active selection rounds, CAS redirects to an HTML notice ("学生不在选课轮次中，暂时不能登录").
- Student/batch info: POST `/xsxk/web/studentInfo?token=<token>`
- Search classes: POST `/xsxk/elective/buaa/clazz/list`
- Selected classes: POST `/xsxk/elective/select` (and `/xsxk/volunteer/select` for pre-selection)
- Select class: POST `/xsxk/elective/buaa/clazz/add` (guarded by --dry-run / --yes)
- Drop class: POST `/xsxk/elective/clazz/del` (guarded by --dry-run / --yes)
"""

from __future__ import annotations

from typing import Any

from buaa_cli.errors import ApiError, InvalidArgumentError
from buaa_cli.formatting import strip_html
from buaa_cli.guard import WritePlan, guard_write
from buaa_cli.transport import BuaaTransport

BYXK_BASE = "https://byxk.buaa.edu.cn"
BYXK_CAS = f"{BYXK_BASE}/xsxk/auth/cas"
BYXK_STUDENT_INFO = f"{BYXK_BASE}/xsxk/web/studentInfo"
BYXK_LIST_URL = f"{BYXK_BASE}/xsxk/elective/buaa/clazz/list"
BYXK_SELECTED_URL = f"{BYXK_BASE}/xsxk/elective/select"
BYXK_PRE_SELECTED_URL = f"{BYXK_BASE}/xsxk/volunteer/select"
BYXK_ADD_URL = f"{BYXK_BASE}/xsxk/elective/buaa/clazz/add"
BYXK_DEL_URL = f"{BYXK_BASE}/xsxk/elective/clazz/del"

CAMPUS_CODE = {"xueyuanlu": 1, "shahe": 2}
VALID_SCOPES = ("TJKC", "FANKC", "XGXK", "TYKC", "CXKC", "ALL")

_OUT_OF_ROUND_MARKERS = ("不在选课轮次", "暂时不能登录", "选课未开放", "不在选课时间")


def _detect_out_of_round_notice(html: str) -> str | None:
    if not html:
        return None
    for marker in _OUT_OF_ROUND_MARKERS:
        if marker in html:
            text = " ".join(ln.strip() for ln in strip_html(html).splitlines() if ln.strip())
            return text[:160] or "学生不在选课轮次中，暂时不能登录"
    return None


def _activate_byxk(transport: BuaaTransport) -> tuple[str, str | None]:
    resp = transport.cas_activate(BYXK_CAS)
    notice = _detect_out_of_round_notice(resp.text)
    token = transport.get_cookie("token", route="direct", domain_contains="byxk.buaa.edu.cn")
    if not token:
        token = transport.get_cookie("token", route="webvpn", domain_contains="byxk.buaa.edu.cn") or ""
    return token, notice


def _xk_post(
    transport: BuaaTransport,
    url: str,
    *,
    token: str,
    json_body: Any = None,
    form: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    headers = {"Authorization": token} if token else {}
    resp = transport.request(
        "POST",
        url,
        params=params,
        json_body=json_body,
        form=form,
        headers=headers,
    )
    payload = resp.json()
    if not isinstance(payload, dict):
        raise ApiError("选课系统返回非对象 JSON。")
    if payload.get("code") not in (200, "200", 0, None):
        raise ApiError(f"选课系统报错（code={payload.get('code')}）：{payload.get('msg') or payload}")
    return payload


def list_selected_courses(transport: BuaaTransport, *, pre_select: bool = False) -> dict[str, Any]:
    """List currently selected (or pre-selected) courses."""
    token, notice = _activate_byxk(transport)
    if notice and not token:
        return {
            "mode": "pre_select" if pre_select else "selected",
            "in_round": False,
            "count": 0,
            "items": [],
            "note": notice,
            "verification": "live-verified",
        }
    url = BYXK_PRE_SELECTED_URL if pre_select else BYXK_SELECTED_URL
    payload = _xk_post(transport, url, token=token)
    raw = payload.get("data") or []
    items: list[dict[str, Any]] = []
    if isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, list):
                for sub in entry:
                    if isinstance(sub, dict):
                        items.append(_normalize_xk_course(sub))
            elif isinstance(entry, dict):
                items.append(_normalize_xk_course(entry))
    return {
        "mode": "pre_select" if pre_select else "selected",
        "in_round": True,
        "count": len(items),
        "items": items,
        "verification": "live-verified",
    }


def search_xk_courses(
    transport: BuaaTransport,
    *,
    keyword: str = "",
    campus: str = "shahe",
    scope: str = "TJKC",
    page: int = 1,
    size: int = 20,
    hide_conflict: bool = False,
) -> dict[str, Any]:
    """Search selectable classes in `byxk.buaa.edu.cn`."""
    c_key = campus.strip().lower()
    if c_key not in CAMPUS_CODE:
        raise InvalidArgumentError(f"无效校区：{campus}（可选 xueyuanlu / shahe）")
    if scope not in VALID_SCOPES:
        raise InvalidArgumentError(f"无效课程范围：{scope}（可选 {', '.join(VALID_SCOPES)}）")

    token, notice = _activate_byxk(transport)
    if notice and not token:
        return {
            "keyword": keyword,
            "campus": c_key,
            "scope": scope,
            "page": page,
            "in_round": False,
            "count": 0,
            "items": [],
            "note": notice,
            "verification": "live-verified",
        }

    body: dict[str, Any] = {
        "teachingClassType": scope,
        "pageNumber": page,
        "pageSize": size,
        "campus": CAMPUS_CODE[c_key],
    }
    if keyword.strip():
        body["KEY"] = keyword.strip()
    if hide_conflict:
        body["SFCT"] = "0"

    payload = _xk_post(transport, BYXK_LIST_URL, token=token, json_body=body)
    data = payload.get("data")
    rows = data.get("rows", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
    items = [_normalize_xk_course(r) for r in rows if isinstance(r, dict)]
    return {
        "keyword": keyword,
        "campus": c_key,
        "scope": scope,
        "page": page,
        "in_round": True,
        "count": len(items),
        "items": items,
        "verification": "live-verified",
    }


def select_xk_course(
    transport: BuaaTransport,
    *,
    clazz_id: str,
    secret_val: str,
    clazz_type: str = "TJKC",
    batch_id: str | None = None,
    volunteer_index: int | None = None,
    dry_run: bool = False,
    yes: bool = False,
) -> dict[str, Any]:
    """Select one class (guarded by --dry-run / --yes)."""
    form: dict[str, Any] = {
        "clazzType": clazz_type,
        "clazzId": clazz_id,
        "secretVal": secret_val,
    }
    if batch_id:
        form["chooseVolunteer"] = str(volunteer_index or 1)
        form["batchId"] = batch_id

    plan = WritePlan(
        action="xk.select",
        target=f"clazzId={clazz_id} ({clazz_type})",
        method="POST",
        url=BYXK_ADD_URL,
        summary=f"本科教务选课：教学班 {clazz_id}（类型 {clazz_type}）",
        payload={k: ("***" if k == "secretVal" else v) for k, v in form.items()},
        irreversible=False,
    )
    preview = guard_write(plan, dry_run=dry_run, yes=yes)
    if preview is not None:
        return preview

    token, notice = _activate_byxk(transport)
    if notice and not token:
        raise ApiError(f"当前无法选课：{notice}")
    resp = _xk_post(transport, BYXK_ADD_URL, token=token, form=form)
    return {
        "dry_run": False,
        "executed": True,
        "clazz_id": clazz_id,
        "response": resp,
    }


def drop_xk_course(
    transport: BuaaTransport,
    *,
    clazz_id: str,
    secret_val: str,
    clazz_type: str = "TJKC",
    dry_run: bool = False,
    yes: bool = False,
) -> dict[str, Any]:
    """Drop one selected class (strictly guarded by --dry-run / --yes)."""
    form = {
        "clazzType": clazz_type,
        "clazzId": clazz_id,
        "secretVal": secret_val,
    }
    plan = WritePlan(
        action="xk.drop",
        target=f"clazzId={clazz_id} ({clazz_type})",
        method="POST",
        url=BYXK_DEL_URL,
        summary=f"退选本科课程：教学班 {clazz_id}（类型 {clazz_type}）",
        payload={k: ("***" if k == "secretVal" else v) for k, v in form.items()},
        irreversible=True,
    )
    preview = guard_write(plan, dry_run=dry_run, yes=yes)
    if preview is not None:
        return preview

    token, notice = _activate_byxk(transport)
    if notice and not token:
        raise ApiError(f"当前无法退课：{notice}")
    resp = _xk_post(transport, BYXK_DEL_URL, token=token, form=form)
    return {
        "dry_run": False,
        "executed": True,
        "clazz_id": clazz_id,
        "response": resp,
    }


def _normalize_xk_course(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "clazz_id": str(raw.get("JXBID") or raw.get("clazzId") or ""),
        "course_code": str(raw.get("KCH") or raw.get("courseCode") or ""),
        "course_name": str(raw.get("KCM") or raw.get("courseName") or ""),
        "teacher": str(raw.get("SKJS") or raw.get("teacherName") or ""),
        "credit": raw.get("XF") or raw.get("credit"),
        "schedule": str(raw.get("YPSJDD") or raw.get("schedule") or ""),
        "capacity": raw.get("KRL") or raw.get("capacity"),
        "selected_count": raw.get("YXRS") or raw.get("selectedCount"),
        "secret_val": str(raw.get("secretVal") or ""),
    }
