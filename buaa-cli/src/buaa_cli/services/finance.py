"""BUAA Finance incomes and reimbursements (`icw.buaa.edu.cn` -> `chaxun.icw.buaa.edu.cn`).

Live-verified 2026-12 protocol:
- Off-campus automatically routes via Wengine WebVPN (`INTRANET_WEBVPN_FALLBACK_HOSTS`)
- Flow: SSO (`http://icw.buaa.edu.cn/checkbuaa.aspx`) -> `GET /jump.aspx?sysid=wscx`
  -> unwrap WebVPN Location -> parse `Userid`/`Cypt`/`Stamp` -> `POST chaxun.icw/api-zhcx/login` -> JWT
- Student incomes: `POST /api-zhcx/getStudentSRCX` (with `lsh` incremental dedup)
- Private reimbursements: `POST /api-zhcx/bxkxx/getBxkdsList`
"""

from __future__ import annotations

import urllib.parse
from typing import Any

from buaa_cli.config import ConfigStore
from buaa_cli.crypto import from_webvpn_url
from buaa_cli.errors import ApiError, AuthExpiredError
from buaa_cli.transport import BuaaTransport

ICW_CHECK = "http://icw.buaa.edu.cn/checkbuaa.aspx"
ICW_JUMP = "https://icw.buaa.edu.cn/jump.aspx?sysid=wscx"
CHAXUN_LOGIN = "https://chaxun.icw.buaa.edu.cn/api-zhcx/login"
CHAXUN_INCOMES = "https://chaxun.icw.buaa.edu.cn/api-zhcx/getStudentSRCX"
CHAXUN_REIMBURSEMENTS = "https://chaxun.icw.buaa.edu.cn/api-zhcx/bxkxx/getBxkdsList"


def _activate_finance(transport: BuaaTransport) -> tuple[str, str]:
    """Authenticate to icw and exchange Cypt ticket for chaxun.icw JWT."""
    transport.cas_activate(ICW_CHECK)
    jump = transport.request("GET", ICW_JUMP, follow_redirects=False)
    raw_loc = jump.header("Location")
    loc = from_webvpn_url(raw_loc) if raw_loc else ""
    if jump.status not in (301, 302) or "Cypt" not in loc:
        raise AuthExpiredError(
            f"财务系统 jump.aspx 未返回 Cypt 票据（HTTP {jump.status}）。",
            hint="校外请确保已激活 WebVPN（buaa-cli auth login）。",
        )
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(loc).query)
    userid = (qs.get("Userid") or [""])[0]
    cypt = (qs.get("Cypt") or [""])[0]
    stamp = (qs.get("Stamp") or [""])[0]
    if not userid or not cypt:
        raise ApiError("财务系统跳转参数缺少 Userid 或 Cypt。")

    login_resp = transport.request(
        "POST",
        CHAXUN_LOGIN,
        form={"username": userid, "password": cypt, "yzm": "yzm", "stamp": stamp},
        headers={"Referer": loc},
    )
    payload = login_resp.json()
    if not isinstance(payload, dict) or payload.get("code") != 200:
        raise ApiError(f"财务查询 API 登录失败：{payload}")
    token = str((payload.get("data") or {}).get("token") or "")
    if not token:
        raise ApiError("财务查询 API 登录未返回 JWT token。")
    return userid, token


def fetch_finance_incomes(
    transport: BuaaTransport,
    *,
    store: ConfigStore | None = None,
    page_size: int = 100,
    only_new: bool = False,
) -> dict[str, Any]:
    """Fetch all student income records with incremental `lsh` deduplication."""
    userid, token = _activate_finance(transport)
    rows: list[dict[str, Any]] = []
    seen_in_run: set[str] = set()
    page = 1

    while True:
        resp = transport.request(
            "POST",
            CHAXUN_INCOMES,
            json_body={"userId": userid, "currentPage": page, "limit": page_size},
            headers={"Authorization": f"Bearer {token}"},
        )
        payload = resp.json()
        if not isinstance(payload, dict) or payload.get("code") != 200:
            raise ApiError(f"学生收入查询失败：{payload}")
        data = payload.get("data") or {}
        batch = data.get("mx") or data.get("data") or []
        total = int(data.get("total") or data.get("count") or 0)
        if not isinstance(batch, list) or not batch:
            break
        for row in batch:
            if not isinstance(row, dict):
                continue
            lsh = str(row.get("lsh") or row.get("LSH") or f"{row.get('lrrq')}-{row.get('sfje')}-{len(rows)}")
            if lsh in seen_in_run:
                continue
            seen_in_run.add(lsh)
            rows.append(
                {
                    "lsh": lsh,
                    "item": str(row.get("ffxmmc") or row.get("ffxm") or row.get("xmmc") or ""),
                    "summary": str(row.get("zy") or ""),
                    "gross_amount": row.get("je") if row.get("je") is not None else row.get("yfje"),
                    "tax": row.get("se"),
                    "net_amount": row.get("sfje"),
                    "department": str(row.get("bmmc") or ""),
                    "date": str(row.get("lrrq") or row.get("ffrq") or ""),
                }
            )
        if len(rows) >= total or len(batch) < page_size:
            break
        page += 1

    new_rows = rows
    if store is not None:
        cfg = store.load_config()
        known = set(cfg.get("seen_finance_ids") or [])
        new_rows = [r for r in rows if r["lsh"] not in known]
        if rows:
            cfg["seen_finance_ids"] = sorted(known | {r["lsh"] for r in rows})
            store.save_config(cfg)

    output_items = new_rows if only_new else rows
    return {
        "total_count": len(rows),
        "new_count": len(new_rows),
        "only_new": only_new,
        "items": output_items,
        "verification": "live-verified",
    }


def fetch_finance_reimbursements(
    transport: BuaaTransport,
    *,
    page_size: int = 100,
) -> dict[str, Any]:
    """Fetch personal reimbursement records from chaxun.icw (`/api-zhcx/bxkxx/getBxkdsList`)."""
    userid, token = _activate_finance(transport)
    resp = transport.request(
        "POST",
        CHAXUN_REIMBURSEMENTS,
        json_body={"userId": userid, "currentPage": 1, "limit": page_size},
        headers={"Authorization": f"Bearer {token}"},
    )
    payload = resp.json()
    if not isinstance(payload, dict) or payload.get("code") not in (200, "200"):
        raise ApiError(f"个人报销查询失败：{payload}")
    data = payload.get("data") or {}
    batch = (
        data.get("bxkdsList")
        or data.get("mx")
        or data.get("data")
        or data.get("list")
        or []
    )
    items = []
    for row in batch if isinstance(batch, list) else []:
        if not isinstance(row, dict):
            continue
        items.append(
            {
                "order_no": str(row.get("pzbh") or row.get("pznm") or row.get("djh") or row.get("lsh") or ""),
                "summary": str(row.get("bz") or row.get("zy") or row.get("bxsy") or ""),
                "amount": row.get("je") if row.get("je") is not None else row.get("bxje"),
                "status": str(row.get("statustext") or row.get("zt") or row.get("status") or ""),
                "date": str(row.get("rq") or row.get("ywrq") or row.get("bxsj") or row.get("lrrq") or ""),
            }
        )
    return {
        "count": len(items),
        "items": items,
        "verification": "live-verified",
    }
