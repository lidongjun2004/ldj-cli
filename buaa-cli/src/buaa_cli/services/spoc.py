"""SPOC (`spoc.buaa.edu.cn/spocnewht`) courses, homework, materials, download & guarded submit.

Protocol aligned with UBAA 2026-12-23 & fontlos/buaa-api:
- CAS login: `GET /spocnewht/cas` -> extracts `?token=...`, sends `Token: Inco-<token>`
- Handles SPOC expired-token HTTP 500 `{"code":0,"msg":"未知异常错误"}` by refreshing once
- Current term/week: `POST /spocnewht/inco/ht/queryOne` with AES-128-CBC encrypted `param`
- Courses: `GET /spocnewht/jxkj/queryKclb?xnxq=<term>` (includes `jw_kcdm`)
- Homework list: `GET /spocnewht/kczy/queryXsZyList?flag=1&sflx=2&sskcid=<kcid>`
- Materials: `POST /spocnewht/kcwj/queryListPageXs`
- File download: `GET /inco-filesystem/fileManagerSystem/downLoadFile?scjlid=<file_id>`
- Homework submit: `POST /spocnewht/kczy/submitKcz2` (guarded by --dry-run / --yes)
"""

from __future__ import annotations

import urllib.parse
from pathlib import Path
from typing import Any

from buaa_cli.crypto import spoc_encrypt_param
from buaa_cli.errors import ApiError, AuthExpiredError, InvalidArgumentError
from buaa_cli.guard import WritePlan, guard_write
from buaa_cli.transport import BuaaTransport

SPOC_BASE = "https://spoc.buaa.edu.cn"
SPOC_CAS_URL = f"{SPOC_BASE}/spocnewht/cas"
SPOC_QUERY_ONE_URL = f"{SPOC_BASE}/spocnewht/inco/ht/queryOne"
SPOC_COURSES_URL = f"{SPOC_BASE}/spocnewht/jxkj/queryKclb"
SPOC_HW_LIST_URL = f"{SPOC_BASE}/spocnewht/kczy/queryXsZyList"
SPOC_HW_DETAIL_URL = f"{SPOC_BASE}/spocnewht/kczy/queryKczyInfoByid"
SPOC_HW_SUBMIT_URL = f"{SPOC_BASE}/spocnewht/kczy/submitKcz2"
SPOC_MATERIALS_URL = f"{SPOC_BASE}/spocnewht/kcwj/queryListPageXs"
SPOC_FILE_DOWNLOAD_URL = f"{SPOC_BASE}/inco-filesystem/fileManagerSystem/downLoadFile"

SPOC_WEEK_SQLID = "17275975753144ed8d6fe15425677f752c936d97de1bab76"


def _extract_spoc_token(transport: BuaaTransport) -> str:
    """Activate SPOC via CAS and extract `Inco-<token>` header value."""
    transport.require_auth()
    resp = transport.request("GET", SPOC_CAS_URL, follow_redirects=True)
    if transport.is_sso_login_response(resp):
        resp = transport.cas_activate(SPOC_CAS_URL)
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(resp.logical_url).query)
    raw_token = (qs.get("token") or [""])[0]
    if not raw_token:
        # Also check fragment query e.g. #/?token=...
        frag = urllib.parse.urlsplit(resp.logical_url).fragment
        if "?" in frag:
            fqs = urllib.parse.parse_qs(frag.split("?", 1)[1])
            raw_token = (fqs.get("token") or [""])[0]
    if not raw_token:
        raise AuthExpiredError(
            "未能从 SPOC CAS 跳转地址提取 token。",
            hint="请重新运行 `buaa-cli auth login`。",
        )
    return raw_token if raw_token.startswith("Inco-") else f"Inco-{raw_token}"


def _spoc_request_json(
    transport: BuaaTransport,
    method: str,
    url: str,
    *,
    token: str,
    params: dict[str, Any] | None = None,
    json_body: Any = None,
    form: dict[str, Any] | None = None,
    allow_retry: bool = True,
) -> tuple[dict[str, Any], str]:
    """Call a SPOC JSON endpoint with automatic single retry on expired-token HTTP 500/401."""
    headers = {
        "Token": token,
        "RoleCode": "2",
        "X-Requested-With": "XMLHttpRequest",
    }
    resp = transport.request(
        method,
        url,
        params=params,
        json_body=json_body,
        form=form,
        headers=headers,
        follow_redirects=False,
    )

    needs_refresh = False
    if resp.status in (401, 403, 500):
        needs_refresh = True
    elif resp.status == 200:
        try:
            parsed = resp.json()
            if isinstance(parsed, dict) and parsed.get("code") in (401, 403, 0):
                needs_refresh = True
        except ApiError:
            needs_refresh = True

    if needs_refresh and allow_retry:
        fresh_token = _extract_spoc_token(transport)
        return _spoc_request_json(
            transport,
            method,
            url,
            token=fresh_token,
            params=params,
            json_body=json_body,
            form=form,
            allow_retry=False,
        )

    if resp.status != 200:
        raise ApiError(f"SPOC 接口 {url} 返回 HTTP {resp.status}。")
    payload = resp.json()
    if not isinstance(payload, dict):
        raise ApiError(f"SPOC 接口 {url} 返回非对象 JSON。")
    if payload.get("code") not in (200, "200", None):
        raise ApiError(f"SPOC 业务报错（code={payload.get('code')}）：{payload.get('msg') or payload}")
    return payload, token


def fetch_spoc_current_term(transport: BuaaTransport, *, token: str) -> tuple[str, str]:
    """Fetch current SPOC term string (e.g. `2026-20271`) via AES-encrypted queryOne."""
    enc_body = spoc_encrypt_param({"sqlid": SPOC_WEEK_SQLID})
    payload, token = _spoc_request_json(transport, "POST", SPOC_QUERY_ONE_URL, token=token, json_body=enc_body)
    content = payload.get("content") or {}
    if isinstance(content, dict):
        term = str(content.get("mrxq") or content.get("xnxq") or "")
    else:
        term = ""
    return term, token


def fetch_spoc_courses(transport: BuaaTransport, *, term: str | None = None) -> dict[str, Any]:
    """List SPOC courses for a term (including `jw_kcdm` academic course code)."""
    token = _extract_spoc_token(transport)
    active_term = term
    if not active_term:
        active_term, token = fetch_spoc_current_term(transport, token=token)
    payload, _ = _spoc_request_json(
        transport,
        "GET",
        SPOC_COURSES_URL,
        token=token,
        params={"xnxq": active_term, "kcmc": ""},
    )
    rows = payload.get("content") or []
    if isinstance(rows, dict):
        rows = rows.get("list") or rows.get("rows") or []
    courses = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        courses.append(
            {
                "course_id": str(row.get("kcid") or row.get("id") or ""),
                "course_code": str(row.get("jw_kcdm") or "").strip() or None,
                "course_name": str(row.get("kcmc") or ""),
                "teacher": str(row.get("rkjs") or row.get("jsxm") or ""),
                "term": active_term,
            }
        )
    return {
        "term": active_term,
        "count": len(courses),
        "items": courses,
        "verification": "protocol-aligned-pending-auth-test",
    }


def fetch_spoc_homework(
    transport: BuaaTransport,
    *,
    term: str | None = None,
    course_id: str | None = None,
    pending_only: bool = False,
) -> dict[str, Any]:
    """List SPOC homework across one or all courses with optional `--pending` filter."""
    token = _extract_spoc_token(transport)
    courses: list[dict[str, Any]]
    if course_id:
        courses = [{"course_id": course_id, "course_name": ""}]
    else:
        active_term = term
        if not active_term:
            active_term, token = fetch_spoc_current_term(transport, token=token)
        c_payload, token = _spoc_request_json(
            transport, "GET", SPOC_COURSES_URL, token=token, params={"xnxq": active_term, "kcmc": ""}
        )
        c_rows = c_payload.get("content") or []
        courses = [
            {"course_id": str(r.get("kcid") or r.get("id") or ""), "course_name": str(r.get("kcmc") or "")}
            for r in (c_rows if isinstance(c_rows, list) else [])
            if isinstance(r, dict) and (r.get("kcid") or r.get("id"))
        ]

    items: list[dict[str, Any]] = []
    for c in courses:
        cid = c["course_id"]
        payload, token = _spoc_request_json(
            transport,
            "GET",
            SPOC_HW_LIST_URL,
            token=token,
            params={"flag": "1", "sflx": "2", "sskcid": cid},
        )
        content = payload.get("content")
        hw_rows = content.get("list") if isinstance(content, dict) else content
        for row in hw_rows or []:
            if not isinstance(row, dict):
                continue
            tjzt = str(row.get("tjzt") or row.get("sfytj") or "")
            submitted = tjzt in ("1", "2", "已提交", "已批改", "true", "True")
            if pending_only and submitted:
                continue
            items.append(
                {
                    "homework_id": str(row.get("id") or row.get("kczyid") or ""),
                    "course_id": cid,
                    "course_name": c["course_name"] or str(row.get("kcmc") or ""),
                    "title": str(row.get("zymc") or row.get("title") or ""),
                    "deadline": str(row.get("zyjzsj") or row.get("jzsj") or ""),
                    "submitted": submitted,
                    "status": tjzt or ("已提交" if submitted else "未提交"),
                    "score": row.get("cj") or row.get("score"),
                    "source": "spoc",
                }
            )

    items.sort(key=lambda x: x["deadline"] or "9999-99-99")
    return {
        "pending_only": pending_only,
        "count": len(items),
        "pending_count": sum(1 for x in items if not x["submitted"]),
        "items": items,
        "verification": "protocol-aligned-pending-auth-test",
    }


def fetch_spoc_materials(
    transport: BuaaTransport,
    *,
    course_id: str,
    page: int = 1,
    size: int = 50,
) -> dict[str, Any]:
    """List downloadable courseware materials for a SPOC course."""
    if not course_id.strip():
        raise InvalidArgumentError("course_id 不能为空。")
    token = _extract_spoc_token(transport)
    payload, _ = _spoc_request_json(
        transport,
        "POST",
        SPOC_MATERIALS_URL,
        token=token,
        json_body={"kcid": course_id.strip(), "pageNum": page, "pageSize": size},
    )
    content = payload.get("content") or {}
    rows = content.get("list") if isinstance(content, dict) else content
    items = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        items.append(
            {
                "file_id": str(row.get("wjid") or row.get("scjlid") or row.get("id") or ""),
                "name": str(row.get("wjmc") or row.get("name") or ""),
                "size": row.get("wjdx") or row.get("size"),
                "ext": str(row.get("wjhzm") or ""),
                "updated_at": str(row.get("scsj") or row.get("cjsj") or ""),
            }
        )
    return {
        "course_id": course_id.strip(),
        "count": len(items),
        "items": items,
        "verification": "protocol-aligned-pending-auth-test",
    }


def download_spoc_file(
    transport: BuaaTransport,
    *,
    file_id: str,
    output_path: Path,
) -> dict[str, Any]:
    """Download one SPOC courseware/homework attachment via inco-filesystem."""
    if not file_id.strip():
        raise InvalidArgumentError("file_id 不能为空。")
    token = _extract_spoc_token(transport)
    resp = transport.request(
        "GET",
        SPOC_FILE_DOWNLOAD_URL,
        params={"scjlid": file_id.strip()},
        headers={"Token": token},
    )
    if resp.status != 200:
        raise ApiError(f"下载 SPOC 文件失败（HTTP {resp.status}）。")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(resp.body)
    return {
        "file_id": file_id.strip(),
        "output_path": str(output_path),
        "bytes_written": len(resp.body),
    }


def submit_spoc_homework(
    transport: BuaaTransport,
    *,
    course_id: str,
    homework_id: str,
    file_id: str,
    file_name: str,
    dry_run: bool = False,
    yes: bool = False,
) -> dict[str, Any]:
    """Submit an uploaded file to a SPOC homework slot (guarded by --dry-run / --yes)."""
    params = {
        "ytjcs": "2",
        "tjfs": "5",
        "tjlx": "5",
        "sskcid": course_id,
        "kczyid": homework_id,
        "scwjid_name": file_name,
        "scwjid": file_id,
    }
    plan = WritePlan(
        action="spoc.submit",
        target=f"course={course_id} homework={homework_id} file={file_name}",
        method="POST",
        url=SPOC_HW_SUBMIT_URL,
        summary=f"提交 SPOC 作业 {homework_id}（文件 {file_name}）",
        payload=params,
        irreversible=False,
    )
    preview = guard_write(plan, dry_run=dry_run, yes=yes)
    if preview is not None:
        return preview

    token = _extract_spoc_token(transport)
    payload, _ = _spoc_request_json(
        transport,
        "POST",
        SPOC_HW_SUBMIT_URL,
        token=token,
        params=params,
        allow_retry=False,
    )
    return {
        "dry_run": False,
        "executed": True,
        "homework_id": homework_id,
        "file_id": file_id,
        "response": payload,
    }
