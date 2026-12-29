"""Sunshine Sports Check-in (`ygdk.buaa.edu.cn`) READ-ONLY records & progress query.

Strictly read-only query of check-in progress, semester summaries and historical
records. Never fabricates GPS tracks or automates TD running submissions.

Live-verified 2026-12 protocol:
- OAuth entry: `https://app.buaa.edu.cn/uc/api/oauth/index?...&appid=200230221144501510`
- Business login: `GET https://ygdk.buaa.edu.cn/api/Front/Clockin/User/campusAppLogin?code=<code>`
  - Upstream returns a URL-encoded `token` that MUST be decoded via `urllib.parse.unquote`
    before form-encoding into subsequent POST calls (matching `decodeURIComponent` in SPA).
- Classify / term / count / items / records:
  - `POST /api/Front/Clockin/Classify/getList`
  - `POST /api/Front/Clockin/Term/get`
  - `POST /api/Front/Clockin/Clockin/getCount`
  - `POST /api/Front/Clockin/Item/getList`
  - `POST /api/Front/Clockin/Clockin/getList`
"""

from __future__ import annotations

import urllib.parse
from typing import Any

from buaa_cli.errors import ApiError, AuthExpiredError
from buaa_cli.transport import BuaaTransport

YGDK_BASE = "https://ygdk.buaa.edu.cn"
YGDK_OAUTH_URL = (
    "https://app.buaa.edu.cn/uc/api/oauth/index"
    "?redirect=https%3A%2F%2Fygdk.buaa.edu.cn%2F%23%2Fhome"
    "&appid=200230221144501510&state=STATE&qrcode=1"
)
YGDK_LOGIN_URL = f"{YGDK_BASE}/api/Front/Clockin/User/campusAppLogin"


def _extract_oauth_code(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    qs = urllib.parse.parse_qs(parsed.query)
    code = (qs.get("code") or [""])[0]
    if not code and "?" in parsed.fragment:
        fqs = urllib.parse.parse_qs(parsed.fragment.split("?", 1)[1])
        code = (fqs.get("code") or [""])[0]
    return code


def _activate_ygdk(transport: BuaaTransport) -> tuple[str, str]:
    transport.require_auth()
    resp = transport.request("GET", YGDK_OAUTH_URL, follow_redirects=True)
    if transport.is_sso_login_response(resp):
        raise AuthExpiredError("阳光打卡 OAuth 跳转退回 SSO 登录页。", hint="请执行 buaa-cli auth login。")
    code = _extract_oauth_code(resp.logical_url)
    if not code:
        raise ApiError("阳光打卡 OAuth 回调未包含 code 参数。")

    login_resp = transport.request("GET", YGDK_LOGIN_URL, params={"code": code})
    payload = login_resp.json()
    if not isinstance(payload, dict) or payload.get("code") != 1:
        raise ApiError(f"阳光打卡业务登录失败：{payload}")
    result = payload.get("result") or payload.get("data") or {}
    if isinstance(result, dict) and isinstance(result.get("data"), dict):
        result = result["data"]
    uid = str((result if isinstance(result, dict) else {}).get("uid") or "")
    raw_token = str((result if isinstance(result, dict) else {}).get("token") or "")
    token = urllib.parse.unquote(raw_token)
    if not uid or not token:
        raise ApiError("阳光打卡业务登录未返回 uid 或 token。")
    return uid, token


def _ygdk_post(
    transport: BuaaTransport,
    path: str,
    *,
    uid: str,
    token: str,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    form = {"uid": uid, "token": token, **(extra or {})}
    resp = transport.request(
        "POST",
        f"{YGDK_BASE}{path}",
        form=form,
        headers={
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"{YGDK_BASE}/",
            "Origin": YGDK_BASE,
        },
    )
    payload = resp.json()
    if not isinstance(payload, dict):
        raise ApiError(f"阳光打卡接口 {path} 返回格式异常。")
    code = payload.get("code")
    if code == -98:
        raise AuthExpiredError("阳光打卡业务令牌已失效（code=-98）。")
    if code != 1:
        raise ApiError(f"阳光打卡接口 {path} 报错（code={code}）：{payload.get('msg') or payload}")
    res = payload.get("result")
    return res if isinstance(res, dict) else {"raw": res}


def fetch_ygdk_overview(transport: BuaaTransport) -> dict[str, Any]:
    """Query Sunshine Sports check-in categories, current term and target progress."""
    uid, token = _activate_ygdk(transport)
    classifies = _ygdk_post(transport, "/api/Front/Clockin/Classify/getList", uid=uid, token=token)
    c_list = classifies.get("list") if isinstance(classifies.get("list"), list) else []
    selected = next(
        (c for c in c_list if isinstance(c, dict) and "体育" in str(c.get("name") or "")),
        c_list[0] if c_list and isinstance(c_list[0], dict) else {},
    )
    classify_id = selected.get("classify_id") or selected.get("id") or 1

    items_res = _ygdk_post(
        transport,
        "/api/Front/Clockin/Item/getList",
        uid=uid,
        token=token,
        extra={"classify_id": str(classify_id), "page": "1", "limit": "100"},
    )

    term_info: dict[str, Any] = {}
    try:
        term_info = _ygdk_post(
            transport,
            "/api/Front/Clockin/Term/get",
            uid=uid,
            token=token,
            extra={"classify_id": str(classify_id)},
        )
    except Exception:
        term_info = {}

    summary: dict[str, Any] = {}
    try:
        summary = _ygdk_post(
            transport,
            "/api/Front/Clockin/Clockin/getCount",
            uid=uid,
            token=token,
            extra={"classify_id": str(classify_id)},
        )
    except Exception:
        try:
            summary = _ygdk_post(
                transport,
                "/api/Front/Clockin/Clockin/getSummary",
                uid=uid,
                token=token,
                extra={"classify_id": str(classify_id), "user_id": uid},
            )
        except Exception:
            summary = {}

    return {
        "read_only": True,
        "classify_id": classify_id,
        "classify_name": str(selected.get("name") or ""),
        "term_name": str(term_info.get("name") or ""),
        "summary": summary,
        "item_count": len(items_res.get("list") or []) if isinstance(items_res.get("list"), list) else 0,
        "items": items_res.get("list") or [],
        "verification": "live-verified",
    }


def fetch_ygdk_records(
    transport: BuaaTransport,
    *,
    classify_id: int | None = None,
    page: int = 1,
    limit: int = 20,
) -> dict[str, Any]:
    """Query personal Sunshine Sports check-in history records (read-only)."""
    uid, token = _activate_ygdk(transport)
    cid = classify_id
    if cid is None:
        classifies = _ygdk_post(transport, "/api/Front/Clockin/Classify/getList", uid=uid, token=token)
        c_list = classifies.get("list") if isinstance(classifies.get("list"), list) else []
        selected = next(
            (c for c in c_list if isinstance(c, dict) and "体育" in str(c.get("name") or "")),
            c_list[0] if c_list and isinstance(c_list[0], dict) else {},
        )
        cid = int(selected.get("classify_id") or selected.get("id") or 1)

    res = _ygdk_post(
        transport,
        "/api/Front/Clockin/Clockin/getList",
        uid=uid,
        token=token,
        extra={
            "classify_id": str(cid),
            "user_id": uid,
            "page": str(page),
            "limit": str(limit),
        },
    )
    rows = res.get("list") if isinstance(res.get("list"), list) else []
    records = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        state_val = r.get("state") if "state" in r else r.get("status")
        valid = (
            bool(r["is_valid"])
            if "is_valid" in r
            else state_val in (1, "1", "有效", "通过")
        )
        status_label = str(
            r.get("status_text")
            or ("有效" if state_val in (1, "1") else (str(state_val) if state_val is not None else ""))
        )
        records.append(
            {
                "record_id": str(r.get("record_id") or r.get("id") or ""),
                "item_name": str(r.get("item_name") or r.get("item_fmt") or r.get("title") or ""),
                "place": str(r.get("place") or r.get("address") or ""),
                "time": str(
                    r.get("start_time_fmt")
                    or r.get("create_time_fmt")
                    or r.get("create_time")
                    or r.get("clock_time")
                    or ""
                ),
                "status": status_label,
                "valid": valid,
            }
        )
    return {
        "read_only": True,
        "classify_id": cid,
        "page": page,
        "total": res.get("total", len(records)),
        "count": len(records),
        "records": records,
        "verification": "live-verified",
    }
