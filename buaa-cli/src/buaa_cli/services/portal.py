"""iBUAA Portal profile and five key campus metrics (`it.buaa.edu.cn`).

Live-verified endpoints on `it.buaa.edu.cn`:
- `GET /personal/frontend/data/info` -> user profile (`d.info`)
- `GET /personal/frontend/data/items?type=personal_data` -> encrypted metric IDs (`d.data`)
- `GET /buaa/frontend/card/balance` -> campus card balance (`d.value` / `d.unit`)
- `GET /personal/frontend/data/detail?id=<id>` -> per-metric live value (`d.data`)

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
PORTAL_ITEMS_URL = "https://it.buaa.edu.cn/personal/frontend/data/items"
PORTAL_DETAIL_URL = "https://it.buaa.edu.cn/personal/frontend/data/detail"
PORTAL_CARD_BALANCE_URL = "https://it.buaa.edu.cn/buaa/frontend/card/balance"

METRIC_KEYS = (
    ("card.balance", "card_balance", "校园卡余额"),
    ("net.netFee", "net_fee", "网费余额"),
    ("mail.unread", "mail_unread", "未读邮件"),
    ("book.bookNum", "book_count", "待还图书"),
    ("wangPan.wangPan", "cloud_remaining", "云盘剩余空间"),
)


def _extract_metric_entry(entry: Any, *, default_unit: str = "") -> tuple[Any, str, str | None]:
    if not isinstance(entry, dict):
        return entry, default_unit, str(entry) if entry is not None else None
    val = entry.get("value") if "value" in entry else entry.get("num")
    unit = str(entry.get("unit") or default_unit or "")
    raw_text = entry.get("text")
    if raw_text is None and val is not None:
        raw_text = f"{val}{unit}"
    return val, unit, str(raw_text) if raw_text is not None else None


def parse_portal_payload(
    payload: dict[str, Any],
    *,
    metric_details: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Parse `it.buaa.edu.cn` profile payload plus optional per-metric detail payloads."""
    if not isinstance(payload, dict):
        raise ApiError("门户接口返回格式无效。")
    code = payload.get("e")
    if code == 10013:
        raise AuthExpiredError("i北航门户会话已失效（e=10013）。")
    if code not in (0, None):
        raise ApiError(f"i北航门户返回错误码 e={code}: {payload.get('m') or ''}")

    data = payload.get("d") if isinstance(payload.get("d"), dict) else payload
    info = data.get("info") if isinstance(data.get("info"), dict) else {}

    # Backward-compatible: metrics may live inline in `items`/`data`, or be passed via `metric_details`
    raw_items = data.get("items") or data.get("data") or []
    by_key: dict[str, Any] = {}
    if isinstance(raw_items, list):
        for entry in raw_items:
            if isinstance(entry, dict) and entry.get("key"):
                by_key[str(entry["key"])] = entry
    elif isinstance(raw_items, dict):
        by_key.update(raw_items)

    if metric_details:
        for k, v in metric_details.items():
            by_key[k] = v

    metrics: dict[str, Any] = {}
    for upstream_key, field_name, label in METRIC_KEYS:
        entry = by_key.get(upstream_key)
        default_unit = "元" if upstream_key in ("card.balance", "net.netFee") else ""
        val, unit, raw_str = _extract_metric_entry(entry, default_unit=default_unit)
        metrics[field_name] = {
            "label": label,
            "key": upstream_key,
            "value": val,
            "unit": unit,
            "raw": raw_str,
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
        "verification": "live-verified",
    }


def _fetch_metric_details(transport: BuaaTransport) -> dict[str, dict[str, Any]]:
    """Fetch the 5 personal metrics via `/personal/frontend/data/items` + `/detail` & `/buaa/frontend/card/balance`."""
    wanted = {k for k, _, _ in METRIC_KEYS}
    details: dict[str, dict[str, Any]] = {}

    # Fetch encrypted item catalog
    try:
        items_resp = transport.request(
            "GET",
            PORTAL_ITEMS_URL,
            params={"type": "personal_data"},
        )
        items_payload = items_resp.json()
    except Exception:
        return details

    d_obj = items_payload.get("d") if isinstance(items_payload, dict) else {}
    raw_catalog = d_obj.get("data") if isinstance(d_obj, dict) else (d_obj if isinstance(d_obj, list) else [])
    if not isinstance(raw_catalog, list):
        return details

    catalog_by_key: dict[str, dict[str, Any]] = {}
    for item in raw_catalog:
        if isinstance(item, dict) and str(item.get("key") or "") in wanted:
            catalog_by_key[str(item["key"])] = item

    for key in wanted:
        meta = catalog_by_key.get(key)
        if not meta:
            continue
        meta_unit = str(meta.get("unit") or "")

        # Prefer dedicated /buaa/frontend/card/balance for card.balance (matches portal SPA)
        if key == "card.balance":
            try:
                card_resp = transport.request("GET", PORTAL_CARD_BALANCE_URL)
                card_json = card_resp.json()
                if isinstance(card_json, dict) and card_json.get("e") == 0 and isinstance(card_json.get("d"), dict):
                    cd = card_json["d"]
                    if cd.get("value") is not None:
                        details[key] = {
                            "value": cd.get("value"),
                            "unit": str(cd.get("unit") or meta_unit or "元"),
                        }
                        continue
            except Exception:
                pass

        item_id = str(meta.get("id") or "")
        if not item_id:
            continue
        try:
            det_resp = transport.request("GET", PORTAL_DETAIL_URL, params={"id": item_id})
            det_json = det_resp.json()
            if isinstance(det_json, dict) and det_json.get("e") == 0:
                det_d = det_json.get("d") or {}
                inner = det_d.get("data") if isinstance(det_d, dict) and isinstance(det_d.get("data"), dict) else det_d
                if isinstance(inner, dict):
                    details[key] = {
                        "value": inner.get("value"),
                        "unit": str(inner.get("unit") or meta_unit),
                    }
        except Exception:
            continue

    return details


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

    # Only call live detail endpoints when profile payload doesn't already carry inline items
    d_obj = payload.get("d") if isinstance(payload, dict) and isinstance(payload.get("d"), dict) else {}
    has_inline_items = bool(d_obj.get("items") or d_obj.get("data"))
    metric_details = None if has_inline_items else _fetch_metric_details(transport)
    return parse_portal_payload(payload, metric_details=metric_details)
