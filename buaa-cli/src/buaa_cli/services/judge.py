"""BUAA Judge / Xiji (`judge.buaa.edu.cn`) courses and homework parser.

Live-verified 2026-12 protocol:
- Off-campus routes transparently via Wengine WebVPN (`INTRANET_WEBVPN_FALLBACK_HOSTS`)
  using direct SSO ticket exchange followed by WebVPN ticket redemption.
- Course selection is session-stateful on Judge via `GET /courselist.jsp?courseID=<id>`,
  so homework scraping executes serially per course.
- Assignment list lives in the `assignment/index.jsp` sidebar (`assignID=<id>` links),
  with table-row fallback for legacy views.
"""

from __future__ import annotations

import re
from typing import Any

from buaa_cli.errors import ApiError
from buaa_cli.formatting import strip_html
from buaa_cli.transport import BuaaTransport

JUDGE_BASE = "https://judge.buaa.edu.cn"
JUDGE_COURSELIST_URL = f"{JUDGE_BASE}/courselist.jsp"
JUDGE_SELECT_COURSE_URL = f"{JUDGE_BASE}/courselist.jsp"
JUDGE_ASSIGNMENT_URL = f"{JUDGE_BASE}/assignment/index.jsp"

_COURSE_LINK_RE = re.compile(
    r'courseID=(\d+)["\'][^>]*>(.*?)</a>',
    re.I | re.S,
)
_SIDEBAR_ASSIGN_RE = re.compile(
    r'<a\s+[^>]*href=["\'][^"\']*?assignID=(\d+)[^"\']*["\'][^>]*>(.*?)</a>',
    re.I | re.S,
)
_TR_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.I | re.S)
_TD_RE = re.compile(r"<t[dh][^>]*>(.*?)</t[dh]>", re.I | re.S)
_ASSIGN_ID_RE = re.compile(r"(?:assignmentID|assignID)=(\d+)", re.I)


def parse_judge_courses(html: str) -> list[dict[str, Any]]:
    """Extract course IDs and names from Judge `courselist.jsp` HTML."""
    courses: list[dict[str, Any]] = []
    seen: set[str] = set()
    for match in _COURSE_LINK_RE.finditer(html):
        cid = match.group(1).strip()
        if cid == "0" or cid in seen:
            continue
        name = strip_html(match.group(2))
        if not name:
            continue
        seen.add(cid)
        courses.append({"course_id": cid, "course_name": name})
    return courses


def parse_judge_assignments(html: str, *, course_id: str, course_name: str = "") -> list[dict[str, Any]]:
    """Parse assignment list from Judge `assignment/index.jsp` HTML (sidebar list or legacy table)."""
    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    # Format 1: Modern Judge sidebar `list-group` links (`index.jsp?courseID=...&assignID=...`)
    for match in _SIDEBAR_ASSIGN_RE.finditer(html):
        aid = match.group(1).strip()
        if aid in seen_ids:
            continue
        title = " ".join(strip_html(match.group(2)).split())
        if not title or title in ("详细", "练习"):
            continue
        seen_ids.add(aid)
        is_practice = "练习" in title and "不算入成绩" in title
        items.append(
            {
                "assignment_id": aid,
                "course_id": course_id,
                "course_name": course_name,
                "title": title,
                "deadline": "",
                "status": "练习" if is_practice else "已发布",
                "submitted": False,
                "source": "judge",
            }
        )

    if items:
        return items

    # Format 2: Legacy table rows (`<tr><td>...</td>...</tr>`)
    for tr_m in _TR_RE.finditer(html):
        row_html = tr_m.group(1)
        cells = [strip_html(td) for td in _TD_RE.findall(row_html)]
        if len(cells) < 3:
            continue
        if cells[0] in ("名称", "作业名称", "Title", "序号") and any("截止" in c or "状态" in c for c in cells):
            continue
        aid_m = _ASSIGN_ID_RE.search(row_html)
        aid = aid_m.group(1) if aid_m else ""
        title = cells[0] if not cells[0].isdigit() else (cells[1] if len(cells) > 1 else cells[0])
        if not title:
            continue

        deadline = ""
        status_text = ""
        for cell in cells:
            if re.search(r"20\d{2}-\d{2}-\d{2}", cell) and not deadline:
                deadline = cell
            if any(k in cell for k in ("已提交", "未提交", "已截止", "进行中", "已完成")):
                status_text = cell
        submitted = any(k in status_text for k in ("已提交", "已完成"))
        items.append(
            {
                "assignment_id": aid,
                "course_id": course_id,
                "course_name": course_name,
                "title": title,
                "deadline": deadline,
                "status": status_text or ("已提交" if submitted else "未提交"),
                "submitted": submitted,
                "source": "judge",
            }
        )
    return items


def _activate_judge(transport: BuaaTransport) -> None:
    transport.cas_activate(f"{JUDGE_BASE}/")


def fetch_judge_courses(transport: BuaaTransport) -> dict[str, Any]:
    """Fetch courses from Judge (via WebVPN automatically when off-campus)."""
    _activate_judge(transport)
    resp = transport.request("GET", JUDGE_COURSELIST_URL, params={"courseID": "0"})
    if resp.status != 200:
        raise ApiError(f"希冀课程列表请求失败（HTTP {resp.status}）。")
    courses = parse_judge_courses(resp.text)
    return {
        "count": len(courses),
        "items": courses,
        "route": resp.route,
        "verification": "live-verified",
    }


def fetch_judge_homework(
    transport: BuaaTransport,
    *,
    course_id: str | None = None,
    pending_only: bool = False,
) -> dict[str, Any]:
    """Fetch Judge homework serially (because Judge binds active course in server session)."""
    _activate_judge(transport)
    if course_id:
        targets = [{"course_id": course_id, "course_name": ""}]
    else:
        targets = fetch_judge_courses(transport)["items"]

    all_items: list[dict[str, Any]] = []
    for course in targets:
        cid = course["course_id"]
        transport.request("GET", JUDGE_SELECT_COURSE_URL, params={"courseID": cid})
        resp = transport.request("GET", JUDGE_ASSIGNMENT_URL)
        if resp.status == 200:
            rows = parse_judge_assignments(resp.text, course_id=cid, course_name=course["course_name"])
            all_items.extend(rows)

    if pending_only:
        all_items = [x for x in all_items if not x["submitted"]]

    return {
        "pending_only": pending_only,
        "count": len(all_items),
        "items": all_items,
        "verification": "live-verified",
    }
