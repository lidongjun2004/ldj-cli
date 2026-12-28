"""BUAA Campus Network Gateway (`gw.buaa.edu.cn`, SRun protocol) status, login & logout.

Protocol aligned with `fontlos/buaa-api/src/api/wifi` & `zzdyyy/buaa_gateway_login` 2026:
- Only reachable on campus intranet (`gw.buaa.edu.cn` is `DIRECT_ONLY` and NXDOMAIN off-campus)
- Status: `GET https://gw.buaa.edu.cn/cgi-bin/rad_user_info?callback=...`
- Challenge: `GET https://gw.buaa.edu.cn/cgi-bin/get_challenge`
- Login/Logout: `GET https://gw.buaa.edu.cn/cgi-bin/srun_portal` (guarded by --dry-run / --yes)
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

from buaa_cli.crypto import srun_sign_login
from buaa_cli.errors import ApiError, InvalidArgumentError, NetworkError, VpnRequiredError
from buaa_cli.guard import WritePlan, guard_write
from buaa_cli.transport import BuaaTransport

GW_HTTP = "http://gw.buaa.edu.cn"
GW_HTTPS = "https://gw.buaa.edu.cn"
GW_INFO_URL = f"{GW_HTTPS}/cgi-bin/rad_user_info"
GW_CHALLENGE_URL = f"{GW_HTTPS}/cgi-bin/get_challenge"
GW_PORTAL_URL = f"{GW_HTTPS}/cgi-bin/srun_portal"

_AC_ID_RE = re.compile(r"ac_id=(\d+)")


def parse_jsonp(raw: str) -> dict[str, Any]:
    """Parse `callback({...})` JSONP payload from SRun gateway."""
    text = raw.strip()
    start = text.find("(")
    end = text.rfind(")")
    if start != -1 and end > start:
        text = text[start + 1 : end]
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ApiError(f"校园网网关返回非预期 JSONP：{raw[:160]}") from exc
    if not isinstance(parsed, dict):
        raise ApiError("校园网网关响应不是 JSON 对象。")
    return parsed


def _detect_ac_id(transport: BuaaTransport) -> str:
    try:
        resp = transport.request("GET", GW_HTTP, route="direct", follow_redirects=True, timeout=5.0)
    except NetworkError as exc:
        raise VpnRequiredError(
            "无法访问校园网网关 gw.buaa.edu.cn（仅校园网内有效）。",
            hint="请确认当前已连接 BUAA-WiFi 或校内有线网络。",
        ) from exc
    m = _AC_ID_RE.search(resp.url) or _AC_ID_RE.search(resp.text)
    return m.group(1) if m else "1"


def fetch_gateway_status(transport: BuaaTransport) -> dict[str, Any]:
    """Query current campus network SRun online status."""
    cb = f"jsonp{int(time.time() * 1000)}"
    try:
        resp = transport.request(
            "GET",
            GW_INFO_URL,
            params={"callback": cb, "_": str(int(time.time() * 1000))},
            route="direct",
            timeout=5.0,
        )
    except NetworkError as exc:
        raise VpnRequiredError(
            "无法连接校园网认证网关 gw.buaa.edu.cn（校外公网 DNS 不解析该主机）。",
            hint="校园网网关命令仅在校内网络（BUAA-WiFi / 有线网）可用。",
        ) from exc

    data = parse_jsonp(resp.text)
    online = data.get("error") == "ok" and bool(data.get("user_name"))
    return {
        "online": online,
        "username": data.get("user_name") or "",
        "ip": data.get("online_ip") or "",
        "used_bytes": data.get("sum_bytes"),
        "used_seconds": data.get("sum_seconds"),
        "balance": data.get("user_balance"),
        "raw_error": data.get("error"),
        "verification": "protocol-aligned-pending-auth-test",
    }


def gateway_login(
    transport: BuaaTransport,
    *,
    username: str,
    password: str,
    ip: str = "",
    ac_id: str | None = None,
    dry_run: bool = False,
    yes: bool = False,
) -> dict[str, Any]:
    """Authenticate to BUAA SRun campus network (guarded by --dry-run / --yes)."""
    user = username.strip()
    if not user:
        raise InvalidArgumentError("校园网登录需要提供用户名。")

    plan = WritePlan(
        action="gateway.login",
        target=f"user={user} ac_id={ac_id or 'auto'}",
        method="GET",
        url=GW_PORTAL_URL,
        summary=f"校园网 SRun 认证上线（账号 {user}）",
        payload={"action": "login", "username": user, "ip": ip or "auto", "ac_id": ac_id or "auto"},
    )
    preview = guard_write(plan, dry_run=dry_run, yes=yes)
    if preview is not None:
        return preview
    if not password:
        raise InvalidArgumentError("校园网登录需要提供用户名与密码。")

    resolved_ac_id = ac_id or _detect_ac_id(transport)
    ts = str(int(time.time() * 1000))
    ch_resp = transport.request(
        "GET",
        GW_CHALLENGE_URL,
        params={"callback": f"jsonp{ts}", "username": user, "ip": ip, "_": ts},
        route="direct",
    )
    ch_data = parse_jsonp(ch_resp.text)
    token = str(ch_data.get("challenge") or "")
    client_ip = ip or str(ch_data.get("client_ip") or "")
    if not token:
        raise ApiError(f"获取 SRun challenge 失败：{ch_data}")

    signed = srun_sign_login(
        username=user,
        password=password,
        ip=client_ip,
        ac_id=resolved_ac_id,
        token=token,
    )
    login_params = {
        "callback": f"jsonp{ts}",
        "action": "login",
        "username": user,
        "password": signed["password_md5"],
        "ac_id": resolved_ac_id,
        "ip": client_ip,
        "chksum": signed["chksum"],
        "info": signed["info"],
        "n": "200",
        "type": "1",
        "os": "macOS",
        "name": "Mac",
        "double_stack": "0",
        "_": ts,
    }
    resp = transport.request("GET", GW_PORTAL_URL, params=login_params, route="direct")
    result = parse_jsonp(resp.text)
    if result.get("error") != "ok":
        raise ApiError(f"校园网认证失败：{result.get('error_msg') or result}")
    return {
        "dry_run": False,
        "executed": True,
        "online": True,
        "ip": client_ip,
        "ac_id": resolved_ac_id,
        "message": result.get("suc_msg") or result.get("ploy_msg") or "ok",
    }


def gateway_logout(
    transport: BuaaTransport,
    *,
    username: str,
    ip: str = "",
    ac_id: str | None = None,
    dry_run: bool = False,
    yes: bool = False,
) -> dict[str, Any]:
    """Log out of BUAA SRun campus network (guarded by --dry-run / --yes)."""
    user = username.strip()
    if not user:
        raise InvalidArgumentError("校园网下线需要提供用户名（--username）。")

    plan = WritePlan(
        action="gateway.logout",
        target=f"user={user} ip={ip or 'auto'}",
        method="GET",
        url=GW_PORTAL_URL,
        summary=f"校园网 SRun 注销下线（账号 {user}）",
        payload={"action": "logout", "username": user, "ip": ip or "auto"},
    )
    preview = guard_write(plan, dry_run=dry_run, yes=yes)
    if preview is not None:
        return preview

    resolved_ac_id = ac_id or _detect_ac_id(transport)
    ts = str(int(time.time() * 1000))
    resp = transport.request(
        "GET",
        GW_PORTAL_URL,
        params={
            "callback": f"jsonp{ts}",
            "action": "logout",
            "username": user,
            "ip": ip,
            "ac_id": resolved_ac_id,
            "_": ts,
        },
        route="direct",
    )
    result = parse_jsonp(resp.text)
    if result.get("error") != "ok":
        raise ApiError(f"校园网下线失败：{result.get('error_msg') or result}")
    return {
        "dry_run": False,
        "executed": True,
        "online": False,
        "message": result.get("suc_msg") or "ok",
    }
