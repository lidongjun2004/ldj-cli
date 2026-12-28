"""iBUAA Portal profile and five key campus metrics (`it.buaa.edu.cn`).

Covers:
- `card.balance`: Campus card balance (Yuan)
- `net.netFee`: Campus network balance (Yuan)
- `mail.unread`: Unread BUAA email count
- `book.bookNum`: Borrowed library books count
- `wangPan.wangPan`: BHPan cloud remaining storage
"""

from __future__ import annotations

from typing import Any

from buaa_cli.errors import ApiError, AuthExpiredError
from buaa_cli.transport import BuaaTransport

PORTAL_BASE = "https://it.buaa.edu.cn"
PORTAL_CAS_SERVICE = "https://it.buaa.edu.cn/personal/frontend/data/info"
PORTAL_INFO_URL = "https://it.buaa.edu.cn/personal/frontend/data/info"

METRIC_KEYS = (
    ("card.balance", "card_balance", "校园卡余额"),
    ("net.netFee", "net_fee", "网费余额"),
    ("mail.unread", "mail_unread", "未读邮件"),
    ("book.bookNum", "book_count", "待还图书"),
    ("wangPan.wangPan", "cloud_remaining", "云盘剩余空间"),
)


def parse_portal_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Parse `it.buaa.edu.cn/personal/frontend/data/info` JSON response."""
    if not isinstance(payload, dict):
        raise ApiError("门户接口返回格式无效。")
    code = payload.get("e")
    if code == 10013:
        raise AuthExpiredError("i北航门户会话已失效（e=10013）。")
    if code not in (0, None):
        raise ApiError(f"i北航门户返回错误码 e={code}: {payload.get('m') or ''}")

    data = payload.get("d") if isinstance(payload.get("d"), dict) else payload
    info = data.get("info") if isinstance(data.get("info"), dict) else {}

    # Metrics may live in `items` list or directly in `d`
    raw_items = data.get("items") or data.get("data") or []
    by_key: dict[str, Any] = {}
    if isinstance(raw_items, list):
        for entry in raw_items:
            if isinstance(entry, dict) and entry.get("key"):
                by_key[str(entry["key"])] = entry
    elif isinstance(raw_items, dict):
        by_key.update(raw_items)

    metrics: dict[str, Any] = {}
    for upstream_key, field_name, label in METRIC_KEYS:
        entry = by_key.get(upstream_key)
        if isinstance(entry, dict):
            val = entry.get("value") if "value" in entry else entry.get("num")
            unit = entry.get("unit") or ""
            metrics[field_name] = {
                "label": label,
                "key": upstream_key,
                "value": val,
                "unit": unit,
                "raw": entry.get("text") or (f"{val}{unit}" if val is not None else None),
            }
        else:
            metrics[field_name] = {
                "label": label,
                "key": upstream_key,
                "value": entry,
                "unit": "",
                "raw": str(entry) if entry is not None else None,
            }

    profile = {
        "name": info.get("name") or info.get("xm") or "",
        "student_id": info.get("xgh") or info.get("username") or "",
        "department": info.get("depart") or info.get("xy") or "",
        "identity": info.get("identity") or "",
    }
    return {
        "profile": profile,
        "metrics": metrics,
        "verification": "protocol-aligned-pending-auth-test",
    }


def fetch_portal_metrics(transport: BuaaTransport) -> dict[str, Any]:
    """Fetch iBUAA portal profile and five campus metrics with CAS activation."""
    transport.require_auth()
    resp = transport.request("GET", PORTAL_INFO_URL)
    if transport.is_sso_login_response(resp) or resp.status != 200:
        transport.cas_activate(PORTAL_BASE)
        resp = transport.request("GET", PORTAL_INFO_URL)
    payload = resp.json()
    if isinstance(payload, dict) and payload.get("e") == 10013:
        transport.cas_activate(PORTAL_BASE)
        resp = transport.request("GET", PORTAL_INFO_URL)
        payload = resp.json()
    return parse_portal_payload(payload)
