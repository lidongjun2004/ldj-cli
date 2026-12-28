"""BUAA Cloud Drive / BHPan (`bhpan.buaa.edu.cn`, AnyShare 7) read & guarded write client.

Strict routing rule: `bhpan.buaa.edu.cn` is `DIRECT_ONLY` (never via WebVPN).
Uses `truststore` TLS to handle the missing GlobalSign Root R46 intermediate chain.

Endpoints aligned with `fontlos/buaa-api/src/api/cloud` & `BUAASubnet/UBAA` 2026:
- OAuth login: `/anyshare/oauth2/login` + CAS `https://bhpan.buaa.edu.cn/oauth2/signin` -> `client.oauth2_token`
- User root dir: `GET /api/efast/v1/owned-doc-lib`
- List directory: `POST /api/efast/v1/dir/list`
- Stat size: `POST /api/efast/v1/dir/size`
- Download URL: `POST /api/efast/v1/file/osdownload`
- Mkdir: `POST /api/efast/v1/dir/create` (guarded by --dry-run / --yes)
- Upload (fast check / small upload): `POST /api/efast/v1/file/predupload`, `dupload`, `osbeginupload` + `osendupload` (guarded by --dry-run / --yes)
"""

from __future__ import annotations

import hashlib
import time
import urllib.parse
import zlib
from pathlib import Path
from typing import Any

from buaa_cli.config import CookieRecord
from buaa_cli.errors import ApiError, AuthExpiredError, InvalidArgumentError
from buaa_cli.guard import WritePlan, guard_write
from buaa_cli.transport import BuaaTransport

BHPAN_BASE = "https://bhpan.buaa.edu.cn"
BHPAN_LOGIN_URL = f"{BHPAN_BASE}/anyshare/oauth2/login?redirect=%2Fanyshare%2Fzh-cn%2Fportal"
BHPAN_SIGNIN_SERVICE = f"{BHPAN_BASE}/oauth2/signin"
EFAST = f"{BHPAN_BASE}/api/efast/v1"


def _activate_bhpan(transport: BuaaTransport) -> str:
    """Authenticate to BHPan (DIRECT_ONLY) and extract OAuth2 Bearer token."""
    transport.require_auth(route="direct")
    existing = transport.get_cookie("client.oauth2_token", route="direct", domain_contains="bhpan.buaa.edu.cn")
    if existing:
        return existing

    resp = transport.request("GET", BHPAN_LOGIN_URL, route="direct", follow_redirects=True)
    parsed = urllib.parse.urlsplit(resp.logical_url)
    if parsed.path == "/oauth2/signin":
        qs = urllib.parse.parse_qs(parsed.query)
        challenge = (qs.get("login_challenge") or [""])[0]
        if challenge:
            transport.set_cookie(
                "direct",
                CookieRecord(name="login_challenge", value=challenge, domain="bhpan.buaa.edu.cn", path="/"),
            )
        transport.cas_activate(BHPAN_SIGNIN_SERVICE, route="direct")

    token = transport.get_cookie("client.oauth2_token", route="direct", domain_contains="bhpan.buaa.edu.cn")
    if not token:
        raise AuthExpiredError(
            "未能从北航云盘获取 client.oauth2_token。",
            hint="请确认已登录北航 SSO（buaa-cli auth login）且未强制走 WebVPN（bhpan 仅支持直连）。",
        )
    return token


def _efast_request(
    transport: BuaaTransport,
    method: str,
    path: str,
    *,
    token: str,
    json_body: Any = None,
) -> Any:
    url = f"{EFAST}{path}"
    resp = transport.request(
        method,
        url,
        json_body=json_body,
        route="direct",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    if resp.status == 401:
        raise AuthExpiredError("北航云盘 OAuth Token 已过期。")
    if not (200 <= resp.status < 300):
        raise ApiError(f"北航云盘 {path} 返回 HTTP {resp.status}：{resp.text[:200]}")
    return resp.json()


def get_user_root_docid(transport: BuaaTransport, *, token: str) -> dict[str, Any]:
    data = _efast_request(transport, "GET", "/owned-doc-lib", token=token)
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        raise ApiError(f"未找到用户个人文档库：{data}")
    return data[0]


def bhpan_ls(transport: BuaaTransport, *, docid: str | None = None, sort_by: str = "name") -> dict[str, Any]:
    """List files and subdirectories in a BHPan folder (defaults to user root)."""
    token = _activate_bhpan(transport)
    target_id = docid
    if not target_id:
        root = get_user_root_docid(transport, token=token)
        target_id = str(root.get("id") or root.get("docid") or "")

    data = _efast_request(
        transport,
        "POST",
        "/dir/list",
        token=token,
        json_body={"by": sort_by, "docid": target_id, "sort": "asc"},
    )
    if not isinstance(data, dict):
        raise ApiError("云盘目录列表返回格式异常。")
    dirs = [
        {"docid": d.get("docid"), "name": d.get("name"), "kind": "dir", "modified": d.get("modified")}
        for d in (data.get("dirs") or [])
        if isinstance(d, dict)
    ]
    files = [
        {
            "docid": f.get("docid"),
            "name": f.get("name"),
            "kind": "file",
            "size": f.get("size"),
            "modified": f.get("modified"),
        }
        for f in (data.get("files") or [])
        if isinstance(f, dict)
    ]
    return {
        "docid": target_id,
        "dir_count": len(dirs),
        "file_count": len(files),
        "dirs": dirs,
        "files": files,
        "verification": "protocol-aligned-pending-auth-test",
    }


def bhpan_stat(transport: BuaaTransport, *, docid: str) -> dict[str, Any]:
    """Query directory/item size and file counts in BHPan."""
    if not docid.strip():
        raise InvalidArgumentError("docid 不能为空。")
    token = _activate_bhpan(transport)
    data = _efast_request(
        transport,
        "POST",
        "/dir/size",
        token=token,
        json_body={"docid": docid.strip(), "onlyrecycle": False},
    )
    return {
        "docid": docid.strip(),
        "stat": data,
        "verification": "protocol-aligned-pending-auth-test",
    }


def bhpan_download(
    transport: BuaaTransport,
    *,
    docid: str,
    output_path: Path,
) -> dict[str, Any]:
    """Download a single file from BHPan via `/file/osdownload`."""
    if not docid.strip():
        raise InvalidArgumentError("docid 不能为空。")
    token = _activate_bhpan(transport)
    data = _efast_request(
        transport,
        "POST",
        "/file/osdownload",
        token=token,
        json_body={"docid": docid.strip(), "authtype": "QUERY_STRING"},
    )
    authrequest = data.get("authrequest") if isinstance(data, dict) else None
    if not isinstance(authrequest, list) or len(authrequest) < 2:
        raise ApiError(f"云盘未返回有效下载直链：{data}")
    download_url = str(authrequest[1])
    file_resp = transport.request("GET", download_url, route="direct")
    if file_resp.status != 200:
        raise ApiError(f"下载云盘文件失败（HTTP {file_resp.status}）。")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(file_resp.body)
    return {
        "docid": docid.strip(),
        "output_path": str(output_path),
        "bytes_written": len(file_resp.body),
    }


def bhpan_mkdir(
    transport: BuaaTransport,
    *,
    parent_docid: str,
    name: str,
    dry_run: bool = False,
    yes: bool = False,
) -> dict[str, Any]:
    """Create a folder inside BHPan (guarded by --dry-run / --yes)."""
    if not parent_docid.strip() or not name.strip():
        raise InvalidArgumentError("parent_docid 与目录名均不能为空。")
    body = {"docid": parent_docid.strip(), "name": name.strip(), "ondup": 1}
    plan = WritePlan(
        action="bhpan.mkdir",
        target=f"{parent_docid.strip()}/{name.strip()}",
        method="POST",
        url=f"{EFAST}/dir/create",
        summary=f"在北航云盘新建目录：{name.strip()}",
        payload=body,
    )
    preview = guard_write(plan, dry_run=dry_run, yes=yes)
    if preview is not None:
        return preview

    token = _activate_bhpan(transport)
    res = _efast_request(transport, "POST", "/dir/create", token=token, json_body=body)
    return {
        "dry_run": False,
        "executed": True,
        "parent_docid": parent_docid.strip(),
        "name": name.strip(),
        "docid": res.get("docid") if isinstance(res, dict) else None,
        "response": res,
    }


def bhpan_upload(
    transport: BuaaTransport,
    *,
    local_path: Path,
    parent_docid: str,
    remote_name: str | None = None,
    dry_run: bool = False,
    yes: bool = False,
) -> dict[str, Any]:
    """Upload a local file to BHPan (supports fast deduplicated upload + osbeginupload/osendupload)."""
    if not local_path.is_file():
        raise InvalidArgumentError(f"本地文件不存在：{local_path}")
    raw = local_path.read_bytes()
    name = (remote_name or local_path.name).strip()
    length = len(raw)
    slice_md5 = hashlib.md5(raw[: min(length, 204800)]).hexdigest()
    full_md5 = hashlib.md5(raw).hexdigest()
    crc32_val = f"{zlib.crc32(raw) & 0xFFFFFFFF:08x}"

    plan = WritePlan(
        action="bhpan.upload",
        target=f"{local_path.name} ({length} bytes) -> {parent_docid}/{name}",
        method="POST",
        url=f"{EFAST}/file/osbeginupload",
        summary=f"上传本地文件到北航云盘：{name}（{length} 字节）",
        payload={"docid": parent_docid, "name": name, "length": length, "md5": full_md5},
    )
    preview = guard_write(plan, dry_run=dry_run, yes=yes)
    if preview is not None:
        return preview

    token = _activate_bhpan(transport)
    # 1. Try fast upload check
    pre = _efast_request(
        transport,
        "POST",
        "/file/predupload",
        token=token,
        json_body={"slice_md5": slice_md5, "length": length},
    )
    if isinstance(pre, dict) and pre.get("match") is True:
        fast = _efast_request(
            transport,
            "POST",
            "/file/dupload",
            token=token,
            json_body={
                "client_mtime": int(time.time() * 1000),
                "crc32": crc32_val,
                "docid": parent_docid,
                "length": length,
                "md5": full_md5,
                "name": name,
                "ondup": 1,
            },
        )
        return {
            "dry_run": False,
            "executed": True,
            "fast_upload": True,
            "name": name,
            "bytes": length,
            "response": fast,
        }

    # 2. Standard single-shot object upload
    begin = _efast_request(
        transport,
        "POST",
        "/file/osbeginupload",
        token=token,
        json_body={
            "docid": parent_docid,
            "length": length,
            "name": name,
            "client_mtime": int(time.time() * 1000),
            "ondup": 1,
        },
    )
    authreq = begin.get("authrequest") if isinstance(begin, dict) else None
    if not isinstance(authreq, list) or len(authreq) < 2:
        raise ApiError(f"云盘上传初始化未返回对象存储地址：{begin}")
    upload_method = str(authreq[0]).upper()
    upload_url = str(authreq[1])
    extra_headers: dict[str, str] = {}
    for hline in authreq[2:]:
        if isinstance(hline, str) and ":" in hline:
            k, _, v = hline.partition(":")
            extra_headers[k.strip()] = v.strip()

    put_resp = transport.request(upload_method, upload_url, data=raw, headers=extra_headers, route="direct")
    if not (200 <= put_resp.status < 300):
        raise ApiError(f"上传对象存储失败（HTTP {put_resp.status}）。")

    end = _efast_request(
        transport,
        "POST",
        "/file/osendupload",
        token=token,
        json_body={
            "docid": begin.get("docid"),
            "rev": begin.get("rev"),
            "md5": full_md5,
            "crc32": crc32_val,
        },
    )
    return {
        "dry_run": False,
        "executed": True,
        "fast_upload": False,
        "name": name,
        "bytes": length,
        "docid": begin.get("docid"),
        "response": end,
    }
