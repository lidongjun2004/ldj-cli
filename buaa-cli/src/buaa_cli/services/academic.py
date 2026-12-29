"""Academic affairs services: schedule (+ .ics export), exams, grades, program progress, free rooms.

Backends (live-verified 2026-12):
- Undergraduate (`byxt.buaa.edu.cn`):
  - `currentUser.do` -> `datas.welcomeInfo.{xnxqdm, classWeek}`, `datas.userType`
  - `student/getMyScheduleDetail.do` -> `week` / `term` schedule
  - `teachingSchedule/detail.do?rq=<date>&lxdm=<userType>` -> daily events
  - `student/exams.do?termCode=<term>` -> exam arrangements
  - `student/scores.do?termCode=<term|"" >` -> term or all-history grades & GPA
  - `student/educational-program.do` + `student/academic-status.do?planId=<id>` -> program progress
- Graduate (`gsmis.buaa.edu.cn`) adapter interface reserved and wired for `--graduate`.
- Free classrooms (`app.buaa.edu.cn/buaafreeclass/wap/default/search1`).
"""

from __future__ import annotations

import hashlib
import re
import urllib.parse
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from buaa_cli.config import ConfigStore
from buaa_cli.errors import ApiError, InvalidArgumentError
from buaa_cli.formatting import CST
from buaa_cli.transport import BuaaTransport

# --- byxt (undergraduate) ---
BYXT_SERVICE = "https://byxt.buaa.edu.cn/jwapp/sys/homeapp/index.do?contextPath=/jwapp"
BYXT_REFERER = "https://byxt.buaa.edu.cn/jwapp/sys/homeapp/home/index.html"
BYXT_CURRENT_USER = "https://byxt.buaa.edu.cn/jwapp/sys/homeapp/api/home/currentUser.do"
BYXT_TERMS = "https://byxt.buaa.edu.cn/jwapp/sys/homeapp/api/home/student/schoolCalendars.do"
BYXT_WEEKS = "https://byxt.buaa.edu.cn/jwapp/sys/homeapp/api/home/getTermWeeks.do"
BYXT_SCHEDULE_DETAIL = "https://byxt.buaa.edu.cn/jwapp/sys/homeapp/api/home/student/getMyScheduleDetail.do"
BYXT_TODAY = "https://byxt.buaa.edu.cn/jwapp/sys/homeapp/api/home/teachingSchedule/detail.do"
BYXT_EXAMS = "https://byxt.buaa.edu.cn/jwapp/sys/homeapp/api/home/student/exams.do"
BYXT_SCORES = "https://byxt.buaa.edu.cn/jwapp/sys/homeapp/api/home/student/scores.do"
BYXT_PROGRAM = "https://byxt.buaa.edu.cn/jwapp/sys/homeapp/api/home/student/educational-program.do"
BYXT_ACADEMIC_STATUS = "https://byxt.buaa.edu.cn/jwapp/sys/homeapp/api/home/student/academic-status.do"

# --- gsmis (graduate adapter) ---
GSMIS_SERVICE = "https://gsmis.buaa.edu.cn/"
GSMIS_SCHEDULE_URL = "https://gsmis.buaa.edu.cn/pyxx/pygl/xskbcx/index"
GSMIS_EXAMS_URL = "https://gsmis.buaa.edu.cn/pyxx/pygl/xsksapcx/index"

# --- app.buaa (legacy grades URL retained for parser compatibility & free classrooms) ---
GRADES_URL = "https://app.buaa.edu.cn/buaascore/wap/default/index"
FREE_CLASSROOM_SYNC_URL = (
    "https://sso.buaa.edu.cn/login?noAutoRedirect=1&service="
    + urllib.parse.quote(
        "https://app.buaa.edu.cn/a_buaa/api/cas/index?redirect="
        + urllib.parse.quote("https://app.buaa.edu.cn/site/classRoomQuery/index", safe="")
        + "&from=wap&login_from=",
        safe="",
    )
)
FREE_CLASSROOM_SEARCH_URL = "https://app.buaa.edu.cn/buaafreeclass/wap/default/search1"

# Standard BUAA class period times (14 periods) for ICS export
PERIOD_TIMES: dict[int, tuple[str, str]] = {
    1: ("08:00", "08:45"),
    2: ("08:50", "09:35"),
    3: ("09:50", "10:35"),
    4: ("10:40", "11:25"),
    5: ("11:30", "12:15"),
    6: ("14:00", "14:45"),
    7: ("14:50", "15:35"),
    8: ("15:50", "16:35"),
    9: ("16:40", "17:25"),
    10: ("17:30", "18:15"),
    11: ("19:00", "19:45"),
    12: ("19:50", "20:35"),
    13: ("20:40", "21:25"),
    14: ("21:30", "22:15"),
}

_TERM_CODE_RE = re.compile(r"^(\d{4})-(\d{4})-(\d+)$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

CAMPUS_ID_MAP = {
    "xueyuanlu": 1,
    "shahe": 2,
    "hangzhou": 3,
}


def parse_term_code(term_code: str) -> tuple[str, int]:
    """Validate and split `YYYY-YYYY-N` term code into `(year, semester)`."""
    m = _TERM_CODE_RE.match(term_code.strip())
    if not m:
        raise InvalidArgumentError(
            f"学期代码格式无效：{term_code}",
            hint="请使用 YYYY-YYYY-N 格式，例如 2026-2027-1。",
        )
    return f"{m.group(1)}-{m.group(2)}", int(m.group(3))


def _ensure_byxt_session(transport: BuaaTransport) -> dict[str, Any]:
    transport.require_auth()
    resp = transport.request("GET", BYXT_CURRENT_USER)
    if transport.is_sso_login_response(resp) or resp.status != 200 or not resp.text.lstrip().startswith("{"):
        transport.cas_activate(BYXT_SERVICE)
        resp = transport.request("GET", BYXT_CURRENT_USER)
    data = resp.json()
    if not isinstance(data, dict):
        raise ApiError("教务系统 currentUser.do 返回格式异常。")
    return data.get("datas") if isinstance(data.get("datas"), dict) else data


def _extract_byxt_term_and_week(user_info: dict[str, Any]) -> tuple[str, int]:
    """Extract current termCode and week from `currentUser.do` (including `welcomeInfo`)."""
    welcome = user_info.get("welcomeInfo") if isinstance(user_info.get("welcomeInfo"), dict) else {}
    term = str(
        welcome.get("xnxqdm")
        or user_info.get("termCode")
        or user_info.get("dqxnxq")
        or ""
    ).strip()
    raw_week = welcome.get("classWeek") or user_info.get("week") or user_info.get("dqzc") or 1
    try:
        week = int(raw_week)
    except (TypeError, ValueError):
        week = 1
    return term, week


def _resolve_active_term(transport: BuaaTransport, user_info: dict[str, Any], term_code: str | None) -> str:
    if term_code:
        return term_code.strip()
    term, _ = _extract_byxt_term_and_week(user_info)
    if term:
        return term
    # Fallback to schoolCalendars.do selected term
    try:
        cal_resp = transport.request("GET", BYXT_TERMS, headers={"Referer": BYXT_REFERER})
        cal_json = cal_resp.json()
        rows = cal_json.get("datas") if isinstance(cal_json, dict) else []
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and row.get("selected") and row.get("itemCode"):
                    return str(row["itemCode"]).strip()
            if rows and isinstance(rows[-1], dict) and rows[-1].get("itemCode"):
                return str(rows[-1]["itemCode"]).strip()
    except Exception:
        pass
    return ""


def _normalize_course_item(raw: dict[str, Any]) -> dict[str, Any]:
    start_sec = int(raw.get("beginSection") or raw.get("KSJC") or raw.get("start_section") or 1)
    end_sec = int(raw.get("endSection") or raw.get("JSJC") or raw.get("end_section") or start_sec)
    t_start = PERIOD_TIMES.get(start_sec, ("08:00", "08:45"))[0]
    t_end = PERIOD_TIMES.get(end_sec, ("08:00", "08:45"))[1]

    # `teachingSchedule/detail.do` daily events use `bizName`/`place`/`time`
    raw_time = str(raw.get("time") or "").strip()
    start_time = str(raw.get("startTime") or raw.get("beginTime") or "")
    end_time = str(raw.get("endTime") or "")
    if not start_time and "-" in raw_time:
        parts = [p.strip() for p in raw_time.split("-", 1)]
        start_time = parts[0]
        if not end_time and len(parts) > 1:
            end_time = parts[1]

    weeks_teachers = str(raw.get("weeksAndTeachers") or raw.get("ZCMC") or raw.get("weeks") or "")
    teacher = str(raw.get("teacherName") or raw.get("SKJS") or "")
    if not teacher and weeks_teachers and " " in weeks_teachers:
        # e.g. "1-16周 张三" -> last token after week span
        parts = weeks_teachers.strip().split()
        if len(parts) >= 2 and ("周" in parts[0] or any(ch.isdigit() for ch in parts[0])):
            teacher = " ".join(parts[1:])

    return {
        "course_code": str(raw.get("courseCode") or raw.get("KCH") or raw.get("bizKey") or ""),
        "course_name": str(
            raw.get("courseName")
            or raw.get("KCM")
            or raw.get("bizName")
            or raw.get("shortName")
            or raw.get("title")
            or ""
        ),
        "teacher": teacher,
        "location": str(raw.get("placeName") or raw.get("JASMC") or raw.get("place") or raw.get("location") or ""),
        "weekday": int(raw.get("dayOfWeek") or raw.get("SKXQ") or raw.get("weekday") or 0),
        "start_section": start_sec,
        "end_section": end_sec,
        "start_time": start_time or t_start,
        "end_time": end_time or t_end,
        "date": str(raw.get("date") or raw.get("SKSJ") or ""),
        "weeks": weeks_teachers,
    }


def fetch_schedule(
    transport: BuaaTransport,
    *,
    scope: str = "week",
    term_code: str | None = None,
    week: int | None = None,
    target_date: str | None = None,
    graduate: bool = False,
) -> dict[str, Any]:
    """Fetch schedule for `today`, `week`, or `term`."""
    if scope not in ("today", "week", "term"):
        raise InvalidArgumentError(f"不支持的课表范围：{scope}（可选 today/week/term）")

    if graduate:
        transport.cas_activate(GSMIS_SERVICE)
        resp = transport.request("GET", GSMIS_SCHEDULE_URL)
        return {
            "backend": "gsmis",
            "scope": scope,
            "term_code": term_code or "",
            "week": week,
            "items": [],
            "raw_html_length": len(resp.body),
            "note": "研究生教务 gsmis 适配器已预留并完成 CAS 会话入口激活；具体字段解析待研究生账号登录后核对。",
            "verification": "protocol-aligned-pending-auth-test",
        }

    user_info = _ensure_byxt_session(transport)
    active_term = _resolve_active_term(transport, user_info, term_code)
    _, default_week = _extract_byxt_term_and_week(user_info)
    active_week = week if week is not None else default_week

    if scope == "today":
        day_str = target_date or datetime.now(CST).strftime("%Y-%m-%d")
        if not _DATE_RE.match(day_str):
            raise InvalidArgumentError(f"日期格式无效（应为 YYYY-MM-DD）：{day_str}")
        user_type = str(user_info.get("userType") or "student")
        resp = transport.request(
            "GET",
            BYXT_TODAY,
            params={"rq": day_str, "lxdm": user_type},
            headers={"Referer": BYXT_REFERER},
        )
        payload = resp.json()
        rows = payload.get("datas") if isinstance(payload, dict) else []
        items = [_normalize_course_item(r) for r in (rows or []) if isinstance(r, dict)]
        for it in items:
            if not it["date"]:
                it["date"] = day_str
        return {
            "backend": "byxt",
            "scope": "today",
            "date": day_str,
            "term_code": active_term,
            "count": len(items),
            "items": items,
            "verification": "live-verified",
        }

    form_data: dict[str, str] = {"termCode": active_term, "type": scope}
    if scope == "week":
        form_data["week"] = str(active_week)

    resp = transport.request(
        "POST",
        BYXT_SCHEDULE_DETAIL,
        form=form_data,
        headers={"Referer": BYXT_REFERER},
    )
    payload = resp.json()
    datas = payload.get("datas") if isinstance(payload, dict) else {}
    if isinstance(datas, dict):
        raw_list = datas.get("arrangedList") or datas.get("list") or []
    elif isinstance(datas, list):
        raw_list = datas
    else:
        raw_list = []

    items = [_normalize_course_item(r) for r in raw_list if isinstance(r, dict)]
    return {
        "backend": "byxt",
        "scope": scope,
        "term_code": active_term,
        "week": active_week if scope == "week" else None,
        "count": len(items),
        "items": items,
        "verification": "live-verified",
    }


def _ics_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def export_schedule_ics(
    items: list[dict[str, Any]],
    *,
    output_path: Path,
    base_monday: date | None = None,
    calendar_name: str = "BUAA 课表",
) -> Path:
    """Serialize normalized schedule entries into an RFC 5545 `.ics` file (BUAAIcsGen compatible)."""
    monday = base_monday
    if monday is None:
        today = datetime.now(CST).date()
        monday = today - timedelta(days=today.weekday())

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//buaa-cli//BUAA Schedule Export//ZH",
        "CALSCALE:GREGORIAN",
        f"X-WR-CALNAME:{_ics_escape(calendar_name)}",
        "X-WR-TIMEZONE:Asia/Shanghai",
    ]

    for idx, item in enumerate(items):
        day_str = str(item.get("date") or "").strip()
        if _DATE_RE.match(day_str):
            ev_date = date.fromisoformat(day_str)
        else:
            wd = int(item.get("weekday") or 1)
            ev_date = monday + timedelta(days=max(0, min(6, wd - 1)))

        st = str(item.get("start_time") or "08:00").replace(":", "") + "00"
        et = str(item.get("end_time") or "09:35").replace(":", "") + "00"
        d_compact = ev_date.strftime("%Y%m%d")

        title = str(item.get("course_name") or "未命名课程")
        loc = str(item.get("location") or "")
        teacher = str(item.get("teacher") or "")
        code = str(item.get("course_code") or "")
        desc_parts = [p for p in (f"教师: {teacher}" if teacher else "", f"课程号: {code}" if code else "") if p]

        uid_seed = f"{d_compact}-{st}-{et}-{code}-{title}-{idx}"
        uid = hashlib.sha1(uid_seed.encode("utf-8")).hexdigest()[:16] + "@buaa-cli"

        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:{uid}",
                f"DTSTART;TZID=Asia/Shanghai:{d_compact}T{st}",
                f"DTEND;TZID=Asia/Shanghai:{d_compact}T{et}",
                f"SUMMARY:{_ics_escape(title)}",
            ]
        )
        if loc:
            lines.append(f"LOCATION:{_ics_escape(loc)}")
        if desc_parts:
            lines.append(f"DESCRIPTION:{_ics_escape(' | '.join(desc_parts))}")
        lines.append("END:VEVENT")

    lines.append("END:VCALENDAR")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
    return output_path


def fetch_exams(
    transport: BuaaTransport,
    *,
    term_code: str | None = None,
    graduate: bool = False,
) -> dict[str, Any]:
    """Fetch upcoming exam arrangements."""
    if graduate:
        transport.cas_activate(GSMIS_SERVICE)
        resp = transport.request("GET", GSMIS_EXAMS_URL)
        return {
            "backend": "gsmis",
            "count": 0,
            "items": [],
            "raw_html_length": len(resp.body),
            "verification": "protocol-aligned-pending-auth-test",
        }

    user_info = _ensure_byxt_session(transport)
    active_term = _resolve_active_term(transport, user_info, term_code)
    params = {"termCode": active_term} if active_term else None
    resp = transport.request(
        "GET",
        BYXT_EXAMS,
        params=params,
        headers={"Referer": BYXT_REFERER},
    )
    payload = resp.json()
    rows = payload.get("datas") if isinstance(payload, dict) else []
    items = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        raw_date = str(r.get("examDate") or r.get("date") or "").strip()
        if len(raw_date) >= 10 and " " in raw_date:
            raw_date = raw_date.split(" ", 1)[0]
        start_t = str(r.get("startTime") or "").strip()
        end_t = str(r.get("endTime") or "").strip()
        exam_time = str(r.get("examTime") or r.get("time") or "").strip()
        if not exam_time and start_t and end_t:
            exam_time = f"{start_t}-{end_t}"
        elif not exam_time:
            exam_time = str(r.get("examTimeDescription") or "").strip()

        items.append(
            {
                "course_code": str(r.get("courseNo") or r.get("courseCode") or ""),
                "course_name": str(r.get("courseName") or ""),
                "exam_date": raw_date,
                "exam_time": exam_time,
                "time_description": str(r.get("examTimeDescription") or ""),
                "location": str(r.get("examPlace") or r.get("placeName") or ""),
                "seat_no": str(r.get("examSeatNo") or r.get("seatNo") or r.get("zwh") or ""),
                "exam_type": str(r.get("examType") or ""),
                "week": r.get("week"),
            }
        )
    return {
        "backend": "byxt",
        "term_code": active_term,
        "count": len(items),
        "items": items,
        "verification": "live-verified",
    }


def _score_to_gpa(score_str: str) -> float | None:
    """Compute BUAA 4.0 GPA for numeric scores (4 - 3*(100-x)^2/1600 when x>=60)."""
    text = score_str.strip()
    level_map = {"优秀": 4.0, "良好": 3.5, "中等": 2.8, "及格": 1.7, "通过": None, "不及格": 0.0}
    if text in level_map:
        return level_map[text]
    try:
        val = float(text)
    except ValueError:
        return None
    if val < 60.0:
        return 0.0
    if val >= 100.0:
        return 4.0
    return round(4.0 - 3.0 * ((100.0 - val) ** 2) / 1600.0, 4)


def _summarize_grades(term_code: str, items: list[dict[str, Any]], *, verification: str = "live-verified") -> dict[str, Any]:
    total_credits = 0.0
    gpa_credits = 0.0
    gpa_weighted = 0.0
    score_credits = 0.0
    score_weighted = 0.0

    for item in items:
        credit = item.get("credit")
        gpa = item.get("gpa")
        score_text = str(item.get("score") or "").strip()
        if credit is not None and credit > 0:
            total_credits += credit
            if gpa is not None:
                gpa_credits += credit
                gpa_weighted += gpa * credit
            try:
                num_score = float(score_text)
                score_credits += credit
                score_weighted += num_score * credit
            except ValueError:
                pass

    return {
        "term_code": term_code,
        "count": len(items),
        "summary": {
            "total_credits": round(total_credits, 2),
            "weighted_gpa": round(gpa_weighted / gpa_credits, 4) if gpa_credits > 0 else None,
            "weighted_average": round(score_weighted / score_credits, 2) if score_credits > 0 else None,
        },
        "items": items,
        "verification": verification,
    }


def parse_grades_response(term_code: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Parse grades JSON from either `byxt` (`code`/`datas` list) or legacy `buaascore` (`e`/`m`/`d` dict)."""
    if not isinstance(payload, dict):
        raise ApiError("成绩响应格式无效。")

    # Format 1: live byxt `student/scores.do` -> {"code": "0", "datas": [...]}
    if "datas" in payload:
        code_val = str(payload.get("code") or "")
        if code_val not in ("0", "200", ""):
            raise ApiError(f"教务成绩接口返回错误 code={code_val}: {payload.get('msg') or ''}")
        rows = payload.get("datas") or []
        if not isinstance(rows, list):
            raise ApiError("教务成绩响应 datas 字段不是列表。")

        items: list[dict[str, Any]] = []
        for course in rows:
            if not isinstance(course, dict):
                continue
            credit = None
            raw_credit = course.get("credit")
            if raw_credit not in (None, ""):
                try:
                    credit = float(raw_credit)
                except (TypeError, ValueError):
                    credit = None
            score_display = str(course.get("scoreDisplay") or "").strip()
            raw_score = course.get("score")
            obversion = str(course.get("obversionScore") or "").strip()
            score_text = score_display or (str(raw_score) if raw_score not in (None, "") else obversion)
            gpa = _score_to_gpa(score_text) if score_text else None
            if gpa is None and raw_score not in (None, ""):
                gpa = _score_to_gpa(str(raw_score))
            items.append(
                {
                    "course_code": str(course.get("courseNo") or ""),
                    "course_name": str(course.get("courseName") or ""),
                    "credit": credit,
                    "score": score_text,
                    "gpa": gpa,
                    "course_type": str(course.get("courseType") or ""),
                    "course_nature": str(course.get("courseNature") or ""),
                    "score_type": str(course.get("scoreType") or ""),
                    "pass_status": course.get("passStatus"),
                    "term_code": term_code or "all",
                }
            )
        return _summarize_grades(term_code or "all", items, verification="live-verified")

    # Format 2: legacy `app.buaa.edu.cn/buaascore` -> {"e": 0, "d": {...}}
    if payload.get("e") != 0:
        raise ApiError(f"成绩接口返回非零状态码 e={payload.get('e')}: {payload.get('m') or ''}")
    data = payload.get("d")
    if not isinstance(data, dict):
        raise ApiError("成绩响应缺少 d 对象。")

    items = []
    for course in data.values():
        if not isinstance(course, dict):
            continue
        credit = None
        if course.get("xf") not in (None, ""):
            try:
                credit = float(course["xf"])
            except (TypeError, ValueError):
                credit = None
        score_text = str(course.get("kccj") if course.get("kccj") is not None else "").strip()
        gpa = _score_to_gpa(score_text) if score_text else None
        items.append(
            {
                "course_code": str(course.get("kch") or ""),
                "course_name": str(course.get("kcmc") or ""),
                "credit": credit,
                "score": score_text,
                "gpa": gpa,
                "course_type": str(course.get("kclx") or ""),
                "score_type": str(course.get("fslx") or ""),
                "term_code": term_code,
            }
        )
    return _summarize_grades(term_code, items, verification="live-verified")


def fetch_grades(
    transport: BuaaTransport,
    *,
    term_code: str | None = None,
    store: ConfigStore | None = None,
) -> dict[str, Any]:
    """Query grades from `byxt` (`student/scores.do`); omit `term_code` to fetch all history."""
    clean_term = (term_code or "").strip()
    if clean_term:
        parse_term_code(clean_term)

    _ensure_byxt_session(transport)
    resp = transport.request(
        "GET",
        BYXT_SCORES,
        params={"termCode": clean_term},
        headers={"Referer": BYXT_REFERER},
    )
    result = parse_grades_response(clean_term or "all", resp.json())

    if store is not None:
        cfg = store.load_config()
        seen = set(cfg.get("seen_grade_codes") or [])
        scope_tag = clean_term or "all"
        current_keys = [f"{scope_tag}:{it['course_code']}:{it['score']}" for it in result["items"] if it["course_code"]]
        new_items = [it for it in result["items"] if f"{scope_tag}:{it['course_code']}:{it['score']}" not in seen]
        result["new_count"] = len(new_items)
        result["new_items"] = new_items
        if current_keys:
            cfg["seen_grade_codes"] = sorted(seen | set(current_keys))
            store.save_config(cfg)
    return result


def fetch_program_progress(transport: BuaaTransport) -> dict[str, Any]:
    """Query degree / curriculum progress from byxt (`educational-program.do` + `academic-status.do`)."""
    _ensure_byxt_session(transport)
    resp = transport.request(
        "GET",
        BYXT_PROGRAM,
        headers={"Referer": BYXT_REFERER},
    )
    payload = resp.json()
    datas = payload.get("datas") if isinstance(payload, dict) else payload
    if isinstance(datas, dict):
        raw_mods = datas.get("modules") or datas.get("list") or datas.get("rows") or []
    elif isinstance(datas, list):
        raw_mods = datas
    else:
        raw_mods = []

    modules = []
    primary_plan_id = ""
    for mod in raw_mods:
        if not isinstance(mod, dict):
            continue
        plan_id = str(mod.get("planId") or "")
        if plan_id and (mod.get("major") or not primary_plan_id):
            primary_plan_id = plan_id
        required = mod.get("totalCredit") if "totalCredit" in mod else (mod.get("requiredCredits") or mod.get("yqxf"))
        earned = mod.get("alreadyGainCredit") if "alreadyGainCredit" in mod else (mod.get("earnedCredits") or mod.get("yhxf"))
        completed = bool(mod.get("completed", False))
        if not completed and required is not None and earned is not None:
            try:
                completed = float(earned) >= float(required) > 0
            except (TypeError, ValueError):
                pass
        modules.append(
            {
                "plan_id": plan_id,
                "name": str(mod.get("planName") or mod.get("name") or mod.get("kclb") or mod.get("moduleName") or ""),
                "required_credits": required,
                "earned_credits": earned,
                "major": mod.get("major"),
                "completed": completed,
            }
        )

    academic_status: dict[str, Any] = {}
    if primary_plan_id:
        try:
            st_resp = transport.request(
                "GET",
                BYXT_ACADEMIC_STATUS,
                params={"planId": primary_plan_id},
                headers={"Referer": BYXT_REFERER},
            )
            st_json = st_resp.json()
            st_data = st_json.get("datas") if isinstance(st_json, dict) else None
            if isinstance(st_data, dict):
                academic_status = {
                    "plan_id": primary_plan_id,
                    "academic_rate": st_data.get("academicRate"),
                    "academic_unusual": st_data.get("academicUnusual"),
                    "graduate": st_data.get("graduate"),
                    "failed_count": len(st_data.get("flunkList") or []),
                    "completed_course_count": len(st_data.get("nutrients") or []),
                }
        except Exception:
            academic_status = {}

    return {
        "count": len(modules),
        "modules": modules,
        "academic_status": academic_status,
        "verification": "live-verified",
    }


def fetch_free_rooms(
    transport: BuaaTransport,
    *,
    campus: str = "shahe",
    target_date: str | None = None,
    floor_id: str = "",
) -> dict[str, Any]:
    """Query free classrooms via `app.buaa.edu.cn/buaafreeclass/wap/default/search1`."""
    c_key = campus.strip().lower()
    if c_key not in CAMPUS_ID_MAP:
        raise InvalidArgumentError(f"无效校区：{campus}（可选 xueyuanlu/shahe/hangzhou）")
    day_str = target_date or datetime.now(CST).strftime("%Y-%m-%d")
    if not _DATE_RE.match(day_str):
        raise InvalidArgumentError(f"日期格式无效（应为 YYYY-MM-DD）：{day_str}")

    transport.require_auth()
    # Best-effort session sync for free classroom app
    try:
        transport.request("GET", FREE_CLASSROOM_SYNC_URL, follow_redirects=True)
    except Exception:
        pass

    resp = transport.request(
        "GET",
        FREE_CLASSROOM_SEARCH_URL,
        params={"xqid": str(CAMPUS_ID_MAP[c_key]), "floorid": floor_id, "date": day_str},
        headers={
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Referer": "https://app.buaa.edu.cn/site/classRoomQuery/index",
            "X-Requested-With": "XMLHttpRequest",
        },
        follow_redirects=False,
    )
    if transport.is_sso_login_response(resp):
        transport.cas_activate("https://app.buaa.edu.cn/site/classRoomQuery/index")
        resp = transport.request(
            "GET",
            FREE_CLASSROOM_SEARCH_URL,
            params={"xqid": str(CAMPUS_ID_MAP[c_key]), "floorid": floor_id, "date": day_str},
            headers={
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "Referer": "https://app.buaa.edu.cn/site/classRoomQuery/index",
                "X-Requested-With": "XMLHttpRequest",
            },
            follow_redirects=False,
        )

    payload = resp.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("d"), dict) or not isinstance(payload["d"].get("list"), dict):
        raise ApiError("空教室接口返回结构异常（缺少 d.list）。")

    buildings: dict[str, list[dict[str, Any]]] = {}
    total_rooms = 0
    for bname, rooms in payload["d"]["list"].items():
        if not isinstance(rooms, list):
            continue
        parsed_rooms = []
        for rm in rooms:
            if not isinstance(rm, dict):
                continue
            parsed_rooms.append(
                {
                    "id": str(rm.get("id") or ""),
                    "floor_id": str(rm.get("floorid") or ""),
                    "name": str(rm.get("name") or ""),
                    "free_periods": str(rm.get("kxsds") or ""),
                }
            )
        buildings[str(bname)] = parsed_rooms
        total_rooms += len(parsed_rooms)

    return {
        "campus": c_key,
        "date": day_str,
        "code": payload.get("e"),
        "building_count": len(buildings),
        "room_count": total_rooms,
        "buildings": buildings,
        "verification": "live-verified",
    }
