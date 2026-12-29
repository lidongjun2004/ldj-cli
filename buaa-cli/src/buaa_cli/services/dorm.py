"""Dormitory location (`gy.buaa.edu.cn`) and public electricity meters (`shsd`/`xylktsd`).

Protocol status:
- Public electricity meter catalog & readings (`shsd.buaa.edu.cn/PubBuaa/QueryIdData`,
  `xylktsd.buaa.edu.cn/PubBuaa/QueryIdData`, `/BuaaPay/Meter?id=<id>`): live-verified
  without authentication.
- Automatic self dormitory lookup (`gy.buaa.edu.cn` OAuth + accessKey):
  protocol-aligned with UBAA 2026-12-20 parity spec.
"""

from __future__ import annotations

import json
import re
import time
import urllib.parse
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from buaa_cli.config import ConfigStore
from buaa_cli.crypto import dorm_access_key
from buaa_cli.errors import (
    ApiError,
    AuthExpiredError,
    InvalidArgumentError,
    NotFoundError,
    VpnRequiredError,
)
from buaa_cli.transport import BuaaTransport

SHSD_BASE = "https://shsd.buaa.edu.cn"
XYLKTSD_BASE = "https://xylktsd.buaa.edu.cn"

GY_BASE = "https://gy.buaa.edu.cn"
GY_OAUTH_URL = (
    "https://app.buaa.edu.cn/uc/api/oauth/index"
    "?redirect=https%3A%2F%2Fgy.buaa.edu.cn%2Fappsys%2FbuaaCASLogin%2FoauthLogin"
    "&appid=200200324171610684&state=STATE"
)
GY_CASLOGIN_URL = f"{GY_BASE}/appsys/buaaCASLogin/caslogin"
GY_USER_INFO_URL = f"{GY_BASE}/appsys/sys/user/info"
GY_PERSON_DETAIL_URL = f"{GY_BASE}/appou/person/search/queryPersonDetailInfoByPersonsn"


_METER_SUFFIX_RE = re.compile(r"\s*[\[（(][^\]）)]*[\]）)]\s*$")


def _clean_addr(raw: Any) -> str:
    return re.sub(r"[\r\n]+", "", str(raw or "")).strip()


def _strip_meter_suffix(addr: str) -> str:
    return _METER_SUFFIX_RE.sub("", addr).strip()


def _is_campus_only_html(text: str) -> bool:
    lower = text.lower()
    return "请在校园网环境下访问" in text or ("<html" in lower and "校园网" in text)


def _estimate_yuan(remain: float | None, price: float | None) -> float | None:
    if remain is None or price is None:
        return None
    val = (Decimal(str(remain)) * Decimal(str(price))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return float(val)


def fetch_meter_catalog(
    transport: BuaaTransport,
    *,
    campus: str = "shahe",
    parent_id: int = 0,
    source_host: str | None = None,
    warnings_out: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Fetch public meter directory entries from shsd / xylktsd (no login required).

    Supports both:
    - GET `/PubBuaa/QueryIdData` (flat full catalog array)
    - POST `/PubBuaa/QueryIdData` with `id=<parent_id>` (hierarchical tree nodes)
    """
    hosts: list[tuple[str, str]]
    if source_host:
        base = source_host if source_host.startswith("http") else f"https://{source_host}"
        hosts = [(base.rstrip("/"), campus)]
    elif campus == "xueyuanlu":
        hosts = [(SHSD_BASE, "xueyuanlu-lighting"), (XYLKTSD_BASE, "xueyuanlu-ac")]
    else:
        hosts = [(SHSD_BASE, "shahe")]

    items: list[dict[str, Any]] = []
    blocked_hosts: list[str] = []
    for base_url, tag in hosts:
        url = f"{base_url}/PubBuaa/QueryIdData"
        if parent_id != 0:
            resp = transport.request("POST", url, form={"id": str(parent_id)}, route="direct")
        else:
            # POST id=0 returns top-level buildings; GET returns flat catalog on some hosts.
            resp = transport.request("POST", url, form={"id": "0"}, route="direct")
            if resp.status != 200 or not resp.body.strip():
                resp = transport.request("GET", url, route="direct")

        if resp.status != 200:
            raise ApiError(f"电表目录接口 {url} 返回 HTTP {resp.status}")
        if _is_campus_only_html(resp.text):
            host_name = urllib.parse.urlsplit(base_url).hostname or base_url
            blocked_hosts.append(host_name)
            if warnings_out is not None:
                warnings_out.append(
                    f"{host_name}（{tag}）要求校园网环境访问，校外已跳过该数据源。"
                )
            continue
        parsed = resp.json()
        if isinstance(parsed, str):
            try:
                parsed = json.loads(parsed)
            except json.JSONDecodeError as exc:
                raise ApiError(f"电表目录响应解析失败：{exc}") from exc
        if isinstance(parsed, dict):
            parsed = parsed.get("data") or parsed.get("list") or []
        if not isinstance(parsed, list):
            raise ApiError(f"电表目录响应格式非列表：{type(parsed).__name__}")

        campus_kw = "沙河" if campus == "shahe" else ("学院路" if campus == "xueyuanlu" else "")
        for row in parsed:
            if not isinstance(row, dict):
                continue
            row_campus = _clean_addr(row.get("campus") or "")
            if campus_kw and row_campus and campus_kw not in row_campus:
                continue
            entry = {
                "id": row.get("id") or row.get("ID") or row.get("value"),
                "name": _clean_addr(row.get("name") or row.get("text") or row.get("building") or row.get("room") or row.get("address")),
                "address": _clean_addr(row.get("address") or row.get("name") or ""),
                "campus": _clean_addr(row.get("campus") or ""),
                "building": _clean_addr(row.get("building") or ""),
                "floor": _clean_addr(row.get("floor") or ""),
                "room": _clean_addr(row.get("room") or ""),
                "host": urllib.parse.urlsplit(base_url).hostname or "",
                "source_tag": tag,
            }
            items.append(entry)
    if not items and blocked_hosts:
        hosts_text = ", ".join(blocked_hosts)
        raise VpnRequiredError(
            f"电表目录主机（{hosts_text}）要求在北航校园网环境下访问。",
            hint="请连接校园网后再试，或查询公网可达的 shsd.buaa.edu.cn 电表。",
        )
    return items


def fetch_meter_reading(
    transport: BuaaTransport,
    *,
    meter_id: str | int,
    host: str = "shsd.buaa.edu.cn",
    expected_address: str | None = None,
) -> dict[str, Any]:
    """Read live electricity balance for one meter ID (no login required)."""
    base = host if host.startswith("http") else f"https://{host}"
    url = f"{base.rstrip('/')}/BuaaPay/Meter"
    resp = transport.request("GET", url, params={"id": str(meter_id)}, route="direct")
    if resp.status != 200:
        raise ApiError(f"电表读数接口 {url} 返回 HTTP {resp.status}")
    if _is_campus_only_html(resp.text):
        raise VpnRequiredError(
            f"电表读数主机（{urllib.parse.urlsplit(base).hostname or host}）要求在北航校园网环境下访问。",
            hint="请连接校园网后再查询该电表，或改查 shsd.buaa.edu.cn 上的公网可达电表。",
        )
    payload = resp.json()
    if isinstance(payload, str):
        payload = json.loads(payload)
    if not isinstance(payload, dict):
        raise ApiError("电表读数返回格式不是 JSON 对象。")

    address = _clean_addr(payload.get("address") or payload.get("Address"))
    if expected_address and address and expected_address not in address:
        raise ApiError(
            f"电表地址核验不匹配：期望包含 {expected_address}，实际为 {address}。",
            hint="请重新查询电表目录获取最新 meter_id。",
        )

    def _to_float(val: Any) -> float | None:
        if val is None or val == "":
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    remain = _to_float(payload.get("remain") if "remain" in payload else payload.get("Remain"))
    price = _to_float(payload.get("price") if "price" in payload else payload.get("Price"))
    return {
        "id": str(payload.get("id") or meter_id),
        "host": urllib.parse.urlsplit(base).hostname or host,
        "meter_no": str(payload.get("meterNo") or payload.get("meter_no") or ""),
        "address": address,
        "remain_kwh": remain,
        "price_yuan_per_kwh": price,
        "estimated_yuan": _estimate_yuan(remain, price),
        "reading_time": str(payload.get("readingTime") or payload.get("reading_time") or ""),
        "low_power_warning": remain is not None and remain < 20.0,
    }


def match_meters(
    catalog: list[dict[str, Any]],
    *,
    building: str | None = None,
    room: str | None = None,
) -> list[dict[str, Any]]:
    """Filter meter entries by building and room keywords with address tail validation."""
    b_kw = (building or "").strip().lower()
    r_kw = (room or "").strip().lower()
    matched: list[dict[str, Any]] = []
    for item in catalog:
        haystack = " ".join(
            [item.get("name", ""), item.get("address", ""), item.get("building", ""), item.get("room", "")]
        ).lower()
        if b_kw and b_kw not in haystack:
            continue
        if r_kw and r_kw not in haystack:
            continue
        # Validate address tail consistency when both room and address exist
        # Strip trailing meter type suffixes such as "[照明]" / "[空调]" before suffix check.
        addr = item.get("address", "")
        rm = item.get("room", "")
        if rm and addr and not _strip_meter_suffix(addr).endswith(rm):
            continue
        matched.append(item)
    return matched


def fetch_dorm_info(transport: BuaaTransport, *, store: ConfigStore | None = None) -> dict[str, Any]:
    """Authenticate to gy.buaa.edu.cn via app OAuth and fetch personal dormitory info."""
    transport.require_auth()
    oauth_resp = transport.request("GET", GY_OAUTH_URL, follow_redirects=True)
    if transport.is_sso_login_response(oauth_resp):
        raise AuthExpiredError("公寓 OAuth 认证失败，SSO 会话已过期。", hint="请执行 buaa-cli auth login。")

    ts_ms = int(time.time() * 1000)
    login_resp = transport.request(
        "POST",
        GY_CASLOGIN_URL,
        json_body={"t": ts_ms},
        headers={"Origin": GY_BASE, "Referer": f"{GY_BASE}/wxweb/"},
    )
    login_json = login_resp.json()
    if not isinstance(login_json, dict) or login_json.get("code") != 0 or not login_json.get("token"):
        raise ApiError(f"公寓系统换取 token 失败：{login_json}")
    token = str(login_json["token"])

    user_resp = transport.request(
        "GET",
        GY_USER_INFO_URL,
        headers={"token": token, "Accept": "application/json"},
    )
    user_json = user_resp.json()
    user_obj = user_json.get("user") if isinstance(user_json, dict) else None
    personsn = str((user_obj or {}).get("username") or "").strip()
    if not personsn:
        raise ApiError("公寓系统未返回用户学号（user.username）。")

    access_key = dorm_access_key(personsn)
    req_ts_ms = int(time.time() * 1000)
    detail_resp = transport.request(
        "POST",
        GY_PERSON_DETAIL_URL,
        params={
            "t": str(req_ts_ms),
            "timestamp": str(req_ts_ms),
            "personsn": personsn,
            "accessKey": access_key,
        },
        data=b"",
        headers={"token": token, "Accept": "application/json"},
    )
    detail_json = detail_resp.json()
    if not isinstance(detail_json, dict) or detail_json.get("code") != 0:
        raise ApiError(f"查询本人宿舍详情失败：{detail_json}")

    personvo = detail_json.get("personvo") or {}
    dorm_raw = str(personvo.get("dormitoryinfo") or detail_json.get("dormitoryinfo") or "")
    parts = [p.strip() for p in dorm_raw.split("-") if p.strip()]
    info = {
        "dormitory_raw": dorm_raw,
        "bed_code": str(personvo.get("bedCode") or ""),
        "campus": parts[0] if len(parts) > 0 else "",
        "area": parts[1] if len(parts) > 1 else "",
        "building": parts[2] if len(parts) > 2 else "",
        "floor": parts[3] if len(parts) > 3 else "",
        "room": parts[4] if len(parts) > 4 else "",
        "bed": parts[5] if len(parts) > 5 else "",
        "verification": "live-verified",
    }
    if store is not None:
        cfg = store.load_config()
        cfg["dorm"] = {**cfg.get("dorm", {}), **info}
        store.save_config(cfg)
    return info


def query_electricity(
    transport: BuaaTransport,
    *,
    store: ConfigStore | None = None,
    campus: str = "shahe",
    building: str | None = None,
    room: str | None = None,
    meter_id: str | None = None,
    host: str | None = None,
    list_buildings: bool = False,
    parent_id: int = 0,
) -> dict[str, Any]:
    """High-level electricity query: list buildings, query specific meter ID, or match room."""
    if campus not in ("shahe", "xueyuanlu", "all"):
        raise InvalidArgumentError(f"无效校区：{campus}（可选 shahe / xueyuanlu / all）")

    if list_buildings:
        cat_warnings: list[str] = []
        entries = fetch_meter_catalog(
            transport,
            campus=campus,
            parent_id=parent_id,
            source_host=host,
            warnings_out=cat_warnings,
        )
        return {
            "campus": campus,
            "parent_id": parent_id,
            "count": len(entries),
            "buildings": entries,
            "warnings": cat_warnings,
            "verification": "live-verified",
        }

    if meter_id:
        target_host = host or ("xylktsd.buaa.edu.cn" if campus == "xueyuanlu" else "shsd.buaa.edu.cn")
        reading = fetch_meter_reading(transport, meter_id=meter_id, host=target_host)
        return {
            "campus": campus,
            "meters": [reading],
            "verification": "live-verified",
        }

    # Check saved config dorm meter binding if no explicit building/room
    if not building and not room and store is not None:
        saved = store.load_config().get("dorm", {})
        saved_meters = saved.get("meters")
        if isinstance(saved_meters, list) and saved_meters:
            readings = [
                fetch_meter_reading(transport, meter_id=m["id"], host=m.get("host", "shsd.buaa.edu.cn"))
                for m in saved_meters
                if isinstance(m, dict) and m.get("id")
            ]
            return {"campus": campus, "meters": readings, "source": "saved_binding"}
        building = saved.get("building") or building
        room = saved.get("room") or room

    if not building and not room:
        raise InvalidArgumentError(
            "请指定 --list-buildings、--meter-id、或 --building / --room，或先运行 `buaa-cli dorm info` 绑定本人宿舍。"
        )

    cat_warnings: list[str] = []
    catalog = fetch_meter_catalog(
        transport,
        campus=campus,
        parent_id=parent_id,
        source_host=host,
        warnings_out=cat_warnings,
    )
    matched = match_meters(catalog, building=building, room=room)
    if not matched:
        raise NotFoundError(
            f"未找到匹配的电表（campus={campus}, building={building}, room={room}）。",
            hint="可先执行 `buaa-cli dorm electricity --list-buildings` 查看楼栋与下级 ID。",
        )

    readings: list[dict[str, Any]] = []
    errors: list[str] = []
    for item in matched[:4]:
        mid = item.get("id")
        if not mid:
            continue
        try:
            readings.append(
                fetch_meter_reading(
                    transport,
                    meter_id=mid,
                    host=item.get("host") or "shsd.buaa.edu.cn",
                )
            )
        except Exception as exc:
            errors.append(f"{item.get('name') or mid}: {exc}")

    return {
        "campus": campus,
        "matched_count": len(matched),
        "meters": readings,
        "partial_errors": errors,
        "warnings": cat_warnings,
    }
