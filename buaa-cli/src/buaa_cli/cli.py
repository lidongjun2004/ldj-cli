"""Unified command-line interface for buaa-cli.

JSON output contract (works with `--json` before OR after any subcommand):
    {"ok": true,  "command": "...", "data": {...}, "warnings": [...]}
    {"ok": false, "command": "...", "error": {"code": "...", "message": "...", "hint": "..."}}

Exit codes:
    0 = success
    1 = general / network / upstream error
    2 = invalid argument or write-guard confirmation required
    3 = authentication required or session expired
    4 = campus network / WebVPN required or captcha / risk control
"""

from __future__ import annotations

import argparse
import getpass
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn

from buaa_cli import __version__
from buaa_cli.auth import browser_cdp_login, headless_sso_login, make_auto_reauth_callback
from buaa_cli.config import VALID_ROUTES, ConfigStore
from buaa_cli.errors import BuaaCLIError, InvalidArgumentError
from buaa_cli.formatting import format_bytes, json_error, json_ok, render_table
from buaa_cli.guard import WritePlan, guard_write
from buaa_cli.services import (
    academic,
    bhpan,
    boya,
    bus,
    classroom,
    digest,
    doctor,
    dorm,
    evaluation,
    finance,
    gateway,
    iclass,
    judge,
    library,
    notices,
    portal,
    spoc,
    venue,
    xk,
    ygdk,
)
from buaa_cli.transport import BuaaTransport


@dataclass(slots=True)
class CommandResult:
    command: str
    data: dict[str, Any]
    text: str
    warnings: list[str] = field(default_factory=list)
    exit_code: int = 0


class _BuaaParser(argparse.ArgumentParser):
    json_mode: bool = False

    def error(self, message: str) -> NoReturn:
        if type(self).json_mode:
            print(json_error(None, {"code": "INVALID_ARGUMENT", "message": message}))
            raise SystemExit(2)
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: {message}\n")


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="以 JSON 格式输出（放子命令前后均可）")
    parser.add_argument("--config-dir", default=argparse.SUPPRESS, help="自定义配置目录（默认 ~/.config/buaa-cli）")
    parser.add_argument("--route", choices=VALID_ROUTES, default=argparse.SUPPRESS, help="网络路线：auto/direct/webvpn")
    parser.add_argument("--timeout", type=float, default=argparse.SUPPRESS, help="单次请求超时秒数")


def _add_write_guard(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--dry-run", action="store_true", help="仅预览将要执行的写请求与目标摘要，不真实写入")
    parser.add_argument("--yes", action="store_true", help="显式确认执行写操作（防止误操作）")


def _make_store(args: argparse.Namespace) -> ConfigStore:
    cdir = getattr(args, "config_dir", None)
    return ConfigStore(Path(cdir) if cdir else None)


def _make_transport(args: argparse.Namespace, store: ConfigStore) -> BuaaTransport:
    cfg = store.load_config()
    route = getattr(args, "route", None) or str(cfg.get("route") or "auto")
    timeout = getattr(args, "timeout", None) or float(cfg.get("timeout") or 20.0)
    return BuaaTransport(
        store=store,
        route=route,
        timeout=timeout,
        reauth_callback=make_auto_reauth_callback(store),
    )


def _read_secret_from_stdin(prompt_label: str) -> str:
    if not sys.stdin.isatty():
        return sys.stdin.read().rstrip("\r\n")
    return getpass.getpass(prompt_label)


def _format_write_text(data: dict[str, Any], ok_msg: str) -> str:
    if data.get("dry_run"):
        lines = [
            f"[DRY-RUN] 未执行真实写入：{data.get('summary')}",
            f"  操作: {data.get('action')}",
            f"  目标: {data.get('target')}",
            f"  请求: {data.get('method')} {data.get('url')}",
        ]
        if data.get("irreversible"):
            lines.append("  风险: 不可逆操作，确认后请加 --yes 执行。")
        return "\n".join(lines)
    return ok_msg


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------


def _cmd_doctor(args: argparse.Namespace, store: ConfigStore, _tr: BuaaTransport) -> CommandResult:
    data = doctor.run_doctor(store, offline=bool(args.offline))
    lines = [
        f"buaa-cli {data['version']} (Python {data['python']})",
        f"配置目录: {data['config_dir']} | 权限正常: {data['permissions_ok']}",
        f"TLS 校验: {data['tls']['backend']} (verify={data['tls']['verify_enabled']})",
        f"本机浏览器: {data['browser']['path'] or '未检测到'}",
        f"已登录会话: {data['session']['configured']} (模式: {data['session']['auth_mode']})",
        f"已保存自动续票凭据: {data['saved_credentials']['saved']} ({data['saved_credentials']['backend'] or '-'})",
    ]
    if not args.offline and isinstance(data.get("network"), dict):
        rows = []
        for k, v in data["network"].items():
            if isinstance(v, dict):
                rows.append([k, "OK" if v.get("reachable") else "FAIL", v.get("status", "-"), f"{v.get('latency_ms', '-')}ms"])
        if rows:
            lines.append("")
            lines.append(render_table(["探测项", "连通", "状态码", "延迟"], rows))
    return CommandResult("doctor", data, "\n".join(lines), warnings=data.get("warnings", []))


def _cmd_auth_login(args: argparse.Namespace, store: ConfigStore, _tr: BuaaTransport) -> CommandResult:
    if args.username:
        if args.password_stdin:
            pw = _read_secret_from_stdin("请输入北航 SSO 密码：")
        elif sys.stdin.isatty():
            pw = getpass.getpass("请输入北航 SSO 密码：")
        else:
            raise InvalidArgumentError(
                "非交互模式下请使用 --password-stdin 从标准输入传入密码。",
                hint="示例：printf '%s' \"$PASS\" | buaa-cli auth login --username <学号> --password-stdin",
            )
        data = headless_sso_login(
            store=store,
            username=args.username,
            password=pw,
            activate_webvpn=not bool(args.direct_only),
            save_credentials=bool(args.save_credentials),
            credential_backend=args.credential_backend,
        )
        text = (
            f"无头 SSO 登录成功（账号 {data['username_masked']}）。\n"
            f"会话文件: {data['session_file']} | WebVPN: {data['webvpn_activated']} | 凭据已存: {data['credentials_saved']}"
        )
        return CommandResult("auth login", data, text)

    def _progress(msg: str) -> None:
        if not getattr(args, "json", False):
            print(msg, file=sys.stderr)

    data = browser_cdp_login(
        store=store,
        browser=args.browser,
        profile_dir=args.profile_dir,
        direct_only=bool(args.direct_only),
        timeout=args.timeout_login,
        progress=_progress,
    )
    text = (
        f"浏览器弹窗登录成功（耗时 {data['elapsed_seconds']}s）。\n"
        f"会话文件: {data['session_file']} | CASTGC: {data['has_castgc']} | WebVPN: {data['has_webvpn_ticket']}"
    )
    return CommandResult("auth login", data, text)


def _cmd_auth_status(_args: argparse.Namespace, store: ConfigStore, _tr: BuaaTransport) -> CommandResult:
    session = store.load_session()
    data = {
        "config_dir": str(store.config_dir),
        "session_file_exists": store.session_file.exists(),
        "session": session.masked(),
        "saved_credentials": store.has_saved_credentials(),
        "permissions": store.check_permissions(),
    }
    text = (
        f"配置目录: {data['config_dir']}\n"
        f"登录态: {'已登录' if session.has_castgc() else '未登录'} (模式: {session.auth_mode})\n"
        f"Direct Cookie 数: {len(session.direct)} | WebVPN Cookie 数: {len(session.webvpn)} (WebVPN 票据: {session.has_webvpn_ticket()})\n"
        f"自动续票凭据: {data['saved_credentials']['saved']} ({data['saved_credentials']['backend'] or '-'})"
    )
    return CommandResult("auth status", data, text, warnings=list(store.warnings))


def _cmd_auth_logout(args: argparse.Namespace, store: ConfigStore, _tr: BuaaTransport) -> CommandResult:
    plan = WritePlan(
        action="auth.logout",
        target=str(store.session_file),
        method="DELETE",
        url=f"file://{store.session_file}",
        summary="清除本地保存的北航会话 Cookie（及可选自动续票凭据）",
        irreversible=True,
    )
    preview = guard_write(plan, dry_run=bool(args.dry_run), yes=bool(args.yes))
    if preview is not None:
        return CommandResult("auth logout", preview, _format_write_text(preview, ""))

    session_removed = store.clear_session()
    creds_removed = store.clear_credentials() if args.clear_credentials else False
    data = {
        "dry_run": False,
        "executed": True,
        "session_removed": session_removed,
        "credentials_removed": creds_removed,
    }
    return CommandResult("auth logout", data, f"已清理本地会话（session={session_removed}, credentials={creds_removed}）。")


def _cmd_digest(args: argparse.Namespace, store: ConfigStore, tr: BuaaTransport) -> CommandResult:
    data = digest.run_digest(tr, store, include_intranet=not bool(args.no_intranet))
    secs = data.get("sections") or {}
    lines = [f"BUAA 每日校园摘要 ({data['today']})"]
    if data["alerts"]:
        lines.append("重点提醒：")
        for a in data["alerts"]:
            lines.append(f"  - {a}")
    else:
        lines.append("重点提醒：暂无紧急待办预警。")

    summary_rows: list[list[Any]] = []
    if isinstance(secs.get("schedule_today"), dict) and secs["schedule_today"].get("available", True):
        summary_rows.append(["今日课表", f"{secs['schedule_today'].get('count', 0)} 节"])
    if isinstance(secs.get("schedule_tomorrow"), dict) and secs["schedule_tomorrow"].get("available", True):
        summary_rows.append(["明日课表", f"{secs['schedule_tomorrow'].get('count', 0)} 节"])
    if isinstance(secs.get("exams"), dict) and secs["exams"].get("available", True):
        summary_rows.append(["近期考试", f"{secs['exams'].get('count', 0)} 门"])
    if isinstance(secs.get("spoc_pending"), dict) and secs["spoc_pending"].get("available", True):
        summary_rows.append(["SPOC 待交作业", f"{secs['spoc_pending'].get('pending_count', 0)} 项"])
    if isinstance(secs.get("judge_pending"), dict) and secs["judge_pending"].get("available", True):
        summary_rows.append(["希冀作业", f"{secs['judge_pending'].get('count', 0)} 项"])
    if isinstance(secs.get("evaluation"), dict) and secs["evaluation"].get("available", True):
        ev = secs["evaluation"]
        summary_rows.append(["教学评教", f"待评 {ev.get('pending_count', 0)} / 共 {ev.get('total', 0)} 门"])
    if isinstance(secs.get("portal"), dict) and secs["portal"].get("available", True):
        ms = secs["portal"].get("metrics") or {}
        card_raw = (ms.get("card_balance") or {}).get("raw") or "-"
        net_raw = (ms.get("net_fee") or {}).get("raw") or "-"
        mail_raw = (ms.get("mail_unread") or {}).get("raw") or "-"
        summary_rows.append(["校园卡 / 网费 / 邮件", f"{card_raw} / {net_raw} / 未读 {mail_raw}"])
    if isinstance(secs.get("ygdk"), dict) and secs["ygdk"].get("available", True):
        yg_sum = secs["ygdk"].get("summary") or {}
        if "term_count" in yg_sum and "term_num" in yg_sum:
            summary_rows.append(["阳光打卡（本学期）", f"{yg_sum.get('term_count')} / {yg_sum.get('term_num')} 次"])
    if summary_rows:
        lines.append("")
        lines.append(render_table(["项目", "当前状态"], summary_rows))
    if data["warnings"]:
        lines.append(f"降级/跳过模块: {len(data['warnings'])} 项（加 --json 查看详情）")
    return CommandResult("digest", data, "\n".join(lines), warnings=data["warnings"])


def _cmd_portal_metrics(_args: argparse.Namespace, _store: ConfigStore, tr: BuaaTransport) -> CommandResult:
    data = portal.fetch_portal_metrics(tr)
    rows = [[m["label"], m["raw"] or "-"] for m in data["metrics"].values()]
    return CommandResult("portal metrics", data, render_table(["指标", "数值"], rows))


def _cmd_dorm_info(_args: argparse.Namespace, store: ConfigStore, tr: BuaaTransport) -> CommandResult:
    data = dorm.fetch_dorm_info(tr, store=store)
    text = f"本人宿舍: {data['dormitory_raw'] or '-'} (床位号: {data['bed_code'] or '-'})"
    return CommandResult("dorm info", data, text)


def _cmd_dorm_electricity(args: argparse.Namespace, store: ConfigStore, tr: BuaaTransport) -> CommandResult:
    data = dorm.query_electricity(
        tr,
        store=store,
        campus=args.campus,
        building=args.building,
        room=args.room,
        meter_id=args.meter_id,
        host=args.host,
        list_buildings=bool(args.list_buildings),
        parent_id=args.parent_id,
    )
    warnings = list(data.get("warnings") or [])
    if args.list_buildings:
        rows = [[b.get("id"), b.get("name"), b.get("host")] for b in data["buildings"][:50]]
        text = render_table(["ID", "名称/地址", "数据源"], rows)
        if data["count"] > 50:
            text += f"\n（共 {data['count']} 条，终端仅显示前 50 条，完整结果请加 --json）"
        return CommandResult("dorm electricity", data, text, warnings=warnings)
    rows = [
        [m["id"], m["address"] or "-", m["remain_kwh"], m["price_yuan_per_kwh"], m["estimated_yuan"], m["reading_time"]]
        for m in data["meters"]
    ]
    return CommandResult("dorm electricity", data, render_table(["表ID", "房间", "剩余(度)", "单价", "估算(元)", "抄表时间"], rows), warnings=warnings)


def _cmd_schedule(args: argparse.Namespace, _store: ConfigStore, tr: BuaaTransport) -> CommandResult:
    data = academic.fetch_schedule(
        tr,
        scope=args.schedule_scope,
        term_code=args.term,
        week=args.week,
        target_date=getattr(args, "date", None),
        graduate=bool(args.graduate),
    )
    if args.export_ics:
        out_path = academic.export_schedule_ics(data["items"], output_path=Path(args.export_ics))
        data["ics_exported"] = str(out_path)
    rows = [
        [c["weekday"], f"{c['start_time']}-{c['end_time']}", c["course_name"], c["location"], c["teacher"]]
        for c in data["items"]
    ]
    text = render_table(["星期", "时间", "课程", "地点", "教师"], rows) if rows else "当前范围无排课记录。"
    if data.get("ics_exported"):
        text += f"\n已导出 ICS 日历：{data['ics_exported']}"
    return CommandResult(f"schedule {args.schedule_scope}", data, text)


def _cmd_exams_list(args: argparse.Namespace, _store: ConfigStore, tr: BuaaTransport) -> CommandResult:
    data = academic.fetch_exams(tr, term_code=args.term, graduate=bool(args.graduate))
    rows = [[e["exam_date"], e["exam_time"], e["course_name"], e["location"], e["seat_no"]] for e in data["items"]]
    text = render_table(["日期", "时间", "课程", "考场", "座号"], rows) if rows else "当前学期暂无考场安排。"
    return CommandResult("exams list", data, text)


def _cmd_grades_list(args: argparse.Namespace, store: ConfigStore, tr: BuaaTransport) -> CommandResult:
    data = academic.fetch_grades(tr, term_code=args.term, store=store)
    rows = [[g["course_code"], g["course_name"], g["credit"], g["score"], g["gpa"]] for g in data["items"]]
    summary = data["summary"]
    raw_term = data["term_code"]
    term_label = "全部学期" if not raw_term or raw_term == "all" else f"学期 {raw_term}"
    text = (
        f"{term_label} | 总学分: {summary['total_credits']} | "
        f"加权均分: {summary['weighted_average']} | 加权 GPA: {summary['weighted_gpa']}\n"
        + (render_table(["课程号", "课程名", "学分", "成绩", "绩点"], rows) if rows else "暂无成绩。")
    )
    return CommandResult("grades list", data, text)


def _cmd_program_progress(_args: argparse.Namespace, _store: ConfigStore, tr: BuaaTransport) -> CommandResult:
    data = academic.fetch_program_progress(tr)
    rows = [[m["name"], m["earned_credits"], m["required_credits"], "已完成" if m["completed"] else "修读中"] for m in data["modules"]]
    text = render_table(["模块", "已修学分", "要求学分", "状态"], rows) if rows else "暂无培养方案数据。"
    return CommandResult("program progress", data, text)


def _cmd_rooms_free(args: argparse.Namespace, _store: ConfigStore, tr: BuaaTransport) -> CommandResult:
    data = academic.fetch_free_rooms(tr, campus=args.campus, target_date=args.date, floor_id=args.floor)
    rows = []
    for bname, rooms in data["buildings"].items():
        for r in rooms:
            rows.append([bname, r["name"], r["free_periods"]])
    text = render_table(["教学楼", "教室", "空闲节次"], rows[:60]) if rows else "暂无空教室信息。"
    return CommandResult("rooms free", data, text)


def _cmd_xk(args: argparse.Namespace, _store: ConfigStore, tr: BuaaTransport) -> CommandResult:
    act = args.xk_action
    if act == "list":
        data = xk.list_selected_courses(tr, pre_select=bool(args.pre_select))
        rows = [[c["clazz_id"], c["course_code"], c["course_name"], c["teacher"], c["credit"]] for c in data["items"]]
        empty_msg = str(data.get("note") or "暂无已选课程。")
        return CommandResult("xk list", data, render_table(["教学班ID", "课程号", "课程名", "教师", "学分"], rows) if rows else empty_msg)
    if act == "search":
        data = xk.search_xk_courses(
            tr,
            keyword=args.keyword,
            campus=args.campus,
            scope=args.scope,
            page=args.page,
            size=args.size,
            hide_conflict=bool(args.hide_conflict),
        )
        rows = [[c["clazz_id"], c["course_name"], c["teacher"], f"{c['selected_count']}/{c['capacity']}", c["schedule"]] for c in data["items"]]
        return CommandResult("xk search", data, render_table(["教学班ID", "课程名", "教师", "人数", "时间地点"], rows) if rows else "未搜到课程。")
    if act == "select":
        data = xk.select_xk_course(
            tr,
            clazz_id=args.clazz_id,
            secret_val=args.secret_val,
            clazz_type=args.scope,
            batch_id=args.batch_id,
            volunteer_index=args.volunteer,
            dry_run=bool(args.dry_run),
            yes=bool(args.yes),
        )
        return CommandResult("xk select", data, _format_write_text(data, f"选课成功：教学班 {args.clazz_id}"))
    data = xk.drop_xk_course(
        tr,
        clazz_id=args.clazz_id,
        secret_val=args.secret_val,
        clazz_type=args.scope,
        dry_run=bool(args.dry_run),
        yes=bool(args.yes),
    )
    return CommandResult("xk drop", data, _format_write_text(data, f"退课成功：教学班 {args.clazz_id}"))


def _cmd_eval(args: argparse.Namespace, _store: ConfigStore, tr: BuaaTransport) -> CommandResult:
    act = args.eval_action
    if act in ("status", "list"):
        data = evaluation.fetch_evaluation_tasks(tr, include_completed=(act == "list" and bool(args.all)))
        if act == "status":
            text = f"评教状态（学期 {data['term_code'] or '-'}）：待评 {data['pending_count']} 门 / 总计 {data['total']} 门"
            return CommandResult("eval status", data, text)
        rows = [[x["course_code"], x["course_name"], x["teacher_name"], "已评" if x["completed"] else "未评"] for x in data["items"]]
        return CommandResult("eval list", data, render_table(["课程号", "课程名", "教师", "状态"], rows) if rows else "当前无待评课程。")

    data = evaluation.submit_evaluation(
        tr,
        task_id=args.task_id,
        questionnaire_id=args.questionnaire_id,
        teacher_id=args.teacher_id,
        course_code=args.course_code,
        score_level=args.level,
        comment=args.comment,
        dry_run=bool(args.dry_run),
        yes=bool(args.yes),
    )
    return CommandResult("eval submit", data, _format_write_text(data, f"评教提交成功：{args.course_code} ({args.teacher_id})"))


def _cmd_spoc(args: argparse.Namespace, _store: ConfigStore, tr: BuaaTransport) -> CommandResult:
    act = args.spoc_action
    if act == "courses":
        data = spoc.fetch_spoc_courses(tr, term=args.term)
        rows = [[c["course_id"], c["course_code"] or "-", c["course_name"], c["teacher"]] for c in data["items"]]
        return CommandResult("spoc courses", data, render_table(["kcid", "课程代码", "课程名", "教师"], rows) if rows else "暂无 SPOC 课程。")
    if act == "homework":
        data = spoc.fetch_spoc_homework(tr, term=args.term, course_id=args.course_id, pending_only=bool(args.pending))
        rows = [[h["homework_id"], h["course_name"], h["title"], h["deadline"], "已交" if h["submitted"] else "未交"] for h in data["items"]]
        return CommandResult("spoc homework", data, render_table(["ID", "课程", "作业", "截止时间", "状态"], rows) if rows else "暂无作业。")
    if act == "materials":
        data = spoc.fetch_spoc_materials(tr, course_id=args.course_id)
        rows = [[m["file_id"], m["name"], format_bytes(m["size"]), m["updated_at"]] for m in data["items"]]
        return CommandResult("spoc materials", data, render_table(["文件ID", "名称", "大小", "更新时间"], rows) if rows else "暂无课件。")
    if act == "download":
        data = spoc.download_spoc_file(tr, file_id=args.file_id, output_path=Path(args.output))
        return CommandResult("spoc download", data, f"已下载 SPOC 文件至 {data['output_path']}（{format_bytes(data['bytes_written'])}）")
    data = spoc.submit_spoc_homework(
        tr,
        course_id=args.course_id,
        homework_id=args.homework_id,
        file_id=args.file_id,
        file_name=args.file_name,
        dry_run=bool(args.dry_run),
        yes=bool(args.yes),
    )
    return CommandResult("spoc submit", data, _format_write_text(data, f"SPOC 作业 {args.homework_id} 提交成功。"))


def _cmd_judge(args: argparse.Namespace, _store: ConfigStore, tr: BuaaTransport) -> CommandResult:
    if args.judge_action == "courses":
        data = judge.fetch_judge_courses(tr)
        rows = [[c["course_id"], c["course_name"]] for c in data["items"]]
        return CommandResult("judge courses", data, render_table(["课程ID", "课程名称"], rows) if rows else "暂无希冀课程。")
    data = judge.fetch_judge_homework(tr, course_id=args.course_id, pending_only=bool(args.pending))
    rows = [[h["course_name"], h["title"], h["deadline"], h["status"]] for h in data["items"]]
    return CommandResult("judge homework", data, render_table(["课程", "作业", "截止", "状态"], rows) if rows else "暂无希冀作业。")


def _cmd_classroom(args: argparse.Namespace, _store: ConfigStore, tr: BuaaTransport) -> CommandResult:
    act = args.classroom_action
    if act == "search":
        data = classroom.search_classroom(
            tr,
            title=args.title,
            teacher=args.teacher,
            course_code=args.course_code,
            date_str=args.date,
            page=args.page,
            per_page=args.per_page,
        )
        rows = [[x["course_id"], x["sub_id"], x["title"], x["teacher"], x["start_time"], x["status"]] for x in data["items"]]
        return CommandResult("classroom search", data, render_table(["course_id", "sub_id", "课程", "教师", "时间", "状态"], rows) if rows else "未检索到课次。")
    if act == "detail":
        data = classroom.fetch_classroom_detail(tr, course_id=args.course_id, sub_id=args.sub_id)
        rows = [[s["sub_id"], s["title"], s["start_time"], s["room"], s["status"]] for s in data["sessions"]]
        return CommandResult("classroom detail", data, render_table(["sub_id", "标题", "时间", "教室", "状态"], rows) if rows else "无课次详情。")
    if act == "stream":
        data = classroom.fetch_classroom_stream(tr, course_id=args.course_id, sub_id=args.sub_id)
        text = "\n".join(data["all_streams"]) if data["all_streams"] else "未解析到直播/回放流地址。"
        return CommandResult("classroom stream", data, text)
    if act == "transcript":
        out = Path(args.output) if args.output else None
        data = classroom.fetch_classroom_transcript(tr, course_id=args.course_id, sub_id=args.sub_id, output_path=out)
        if data.get("note") and not data["segment_count"]:
            text = str(data["note"])
        elif data["saved_to"]:
            text = f"已导出逐字稿至 {data['saved_to']}（{data['segment_count']} 段）"
        else:
            text = data["markdown"] or "该课次暂无逐字稿内容。"
        return CommandResult("classroom transcript", data, text)
    data = classroom.fetch_classroom_ppt(
        tr,
        course_id=args.course_id,
        sub_id=args.sub_id,
        dedup=bool(args.dedup),
        output_dir=Path(args.output_dir) if args.output_dir else None,
        export_pptx_path=Path(args.export_pptx) if args.export_pptx else None,
    )
    text = (
        f"PPT 时间轴共 {data['timeline_count']} 页 | 保留 {data['kept_count']} 页 "
        f"(去重方式: {data['dedup_mode']}，移除 {len(data['removed_indices'])} 页)"
    )
    if data["pptx_path"]:
        text += f"\n已导出 PPTX：{data['pptx_path']}"
    return CommandResult("classroom ppt", data, text, warnings=data.get("warnings", []))


def _cmd_boya(args: argparse.Namespace, _store: ConfigStore, tr: BuaaTransport) -> CommandResult:
    act = args.boya_action
    if act == "list":
        data = boya.list_boya_courses(tr, page=args.page, size=args.size, include_expired=bool(args.all))
        rows = [[c["id"], c["name"], c["start_date"], f"{c['current_count']}/{c['capacity']}", c["state"]] for c in data["items"]]
        return CommandResult("boya list", data, render_table(["ID", "名称", "开课时间", "人数", "状态"], rows) if rows else "暂无博雅课程。")
    if act == "mine":
        data = boya.list_my_boya(tr)
        rows = [[c["course_id"], c["name"], c["start_date"], c["position"], c["pass_status"]] for c in data["items"]]
        return CommandResult("boya mine", data, render_table(["ID", "名称", "时间", "地点", "考核"], rows) if rows else "本学期暂无已选博雅。")
    if act == "stats":
        data = boya.fetch_boya_stats(tr)
        stats = data.get("statistics") or {}
        sem_name = ((stats.get("semesterInfo") or {}).get("semesterName") or "").strip()
        valid_total = stats.get("validCount")
        rows: list[list[Any]] = []
        stat_tree = stats.get("statistical")
        if isinstance(stat_tree, dict):
            for group_k, group_v in stat_tree.items():
                group_label = str(group_k).split("|", 1)[-1]
                if isinstance(group_v, dict):
                    for cat_k, cat_v in group_v.items():
                        cat_label = str(cat_k).split("|", 1)[-1]
                        if isinstance(cat_v, dict):
                            rows.append(
                                [
                                    f"{group_label} / {cat_label}",
                                    cat_v.get("assessmentCount", "-"),
                                    cat_v.get("completeAssessmentCount", "-"),
                                    cat_v.get("selectAssessmentCount", "-"),
                                    cat_v.get("failAssessmentCount", "-"),
                                ]
                            )
        header = "博雅修读统计"
        if sem_name:
            header += f"（{sem_name}）"
        if valid_total is not None:
            header += f" | 累计有效次数: {valid_total}"
        body = render_table(["分类", "要求", "已完成", "已选待修", "未通过"], rows) if rows else "暂无博雅分类统计数据。"
        return CommandResult("boya stats", data, f"{header}\n{body}")
    if act == "enroll":
        data = boya.enroll_boya_course(tr, course_id=args.course_id, dry_run=bool(args.dry_run), yes=bool(args.yes))
        return CommandResult("boya enroll", data, _format_write_text(data, f"博雅课程 {args.course_id} 选课成功。"))
    data = boya.drop_boya_course(tr, course_id=args.course_id, dry_run=bool(args.dry_run), yes=bool(args.yes))
    return CommandResult("boya drop", data, _format_write_text(data, f"博雅课程 {args.course_id} 退课成功。"))


def _cmd_library(args: argparse.Namespace, _store: ConfigStore, tr: BuaaTransport) -> CommandResult:
    act = args.lib_action
    if act == "loans":
        data = library.fetch_library_loans(tr, page=args.page, page_size=args.size)
        rows = [[b["loan_id"], b["title"], b["due_date"], b["renew_times"], b["location"]] for b in data["items"]]
        return CommandResult("library loans", data, render_table(["借阅ID", "书名", "应还日期", "续借次数", "馆藏地"], rows) if rows else "当前无在借图书。")
    if act == "seats":
        data = library.fetch_library_seats(tr, area_id=args.area_id, segment=args.segment, day=args.day)
        if data["mode"] == "areas":
            areas_obj = data.get("areas")
            area_list = (
                areas_obj.get("list") or []
                if isinstance(areas_obj, dict)
                else (areas_obj if isinstance(areas_obj, list) else [])
            )
            rows: list[list[Any]] = []
            for a in area_list:
                if not isinstance(a, dict):
                    continue
                rows.append([a.get("id", ""), a.get("nameMerge") or a.get("name") or "", a.get("total_num", "-"), a.get("free_num", "-")])
                for ch in a.get("children") or []:
                    if isinstance(ch, dict):
                        rows.append([ch.get("id", ""), f"  └ {ch.get('name') or ''}", ch.get("total_num", "-"), ch.get("free_num", "-")])
            header = f"图书馆馆区余座（{data['day']}，共 {len(area_list)} 个主馆区）"
            body = render_table(["area_id", "馆区/楼层", "总座位数", "剩余座位"], rows[:50]) if rows else "暂无馆区数据。"
            return CommandResult("library seats", data, f"{header}\n{body}")
        rows = [[s["seat_id"], s["name"], "可用" if s["available"] else "占用"] for s in data["seats"][:40]]
        return CommandResult("library seats", data, render_table(["座位ID", "编号", "状态"], rows) if rows else "无座位数据。")
    if act == "reserve":
        data = library.reserve_library_seat(
            tr,
            seat_id=args.seat_id,
            segment=args.segment,
            day=args.day,
            dry_run=bool(args.dry_run),
            yes=bool(args.yes),
        )
        return CommandResult("library reserve", data, _format_write_text(data, f"图书馆座位 {args.seat_id} 预约成功。"))
    data = library.cancel_library_reservation(
        tr,
        reservation_id=args.reservation_id,
        dry_run=bool(args.dry_run),
        yes=bool(args.yes),
    )
    return CommandResult("library cancel", data, _format_write_text(data, f"已取消图书馆预约 {args.reservation_id}。"))


def _cmd_venue(args: argparse.Namespace, _store: ConfigStore, tr: BuaaTransport) -> CommandResult:
    act = args.venue_action
    if act == "list":
        data = venue.list_venues(tr)
        rows = [[v["site_id"], v["campus_name"], v["venue_name"], v["site_name"]] for v in data["items"]]
        return CommandResult("venue list", data, render_table(["站点ID", "校区", "场馆", "场地"], rows) if rows else "暂无场馆。")
    if act == "slots":
        data = venue.list_venue_slots(tr, site_id=args.site_id, date_str=args.date)
        payload = data.get("data") if isinstance(data.get("data"), dict) else {}
        times = payload.get("spaceTimeInfo") if isinstance(payload.get("spaceTimeInfo"), list) else []
        date_spaces = payload.get("reservationDateSpaceInfo") if isinstance(payload.get("reservationDateSpaceInfo"), dict) else {}
        spaces = date_spaces.get(data["date"]) if isinstance(date_spaces.get(data["date"]), list) else []
        rows: list[list[Any]] = []
        for sp in spaces[:30]:
            if not isinstance(sp, dict):
                continue
            free_cnt = sum(
                1 for k, v in sp.items()
                if isinstance(v, dict) and v.get("reservationStatus") in (1, "1")
            )
            rows.append([sp.get("id", ""), sp.get("spaceName") or sp.get("name") or "", f"{free_cnt} 个可约时段"])
        header = f"场馆站点 {data['site_id']} ({data['date']}) | 时段数: {len(times)} | 场地数: {len(spaces)}"
        body = render_table(["space_id", "场地", "状态"], rows) if rows else "可加 --json 查看原始时段明细。"
        return CommandResult("venue slots", data, f"{header}\n{body}")
    if act == "book":
        time_ids = [t.strip() for t in args.time_ids.split(",") if t.strip()]
        data = venue.book_venue(
            tr,
            site_id=args.site_id,
            space_id=args.space_id,
            time_ids=time_ids,
            date_str=args.date,
            phone=args.phone,
            theme=args.theme,
            joiner_num=args.joiners,
            dry_run=bool(args.dry_run),
            yes=bool(args.yes),
        )
        return CommandResult("venue book", data, _format_write_text(data, f"场馆预约成功（站点 {args.site_id}，房间 {args.space_id}）。"))
    data = venue.cancel_venue_order(tr, order_id=args.order_id, dry_run=bool(args.dry_run), yes=bool(args.yes))
    return CommandResult("venue cancel", data, _format_write_text(data, f"已取消场馆订单 #{args.order_id}。"))


def _cmd_finance(args: argparse.Namespace, store: ConfigStore, tr: BuaaTransport) -> CommandResult:
    if args.finance_action == "incomes":
        data = finance.fetch_finance_incomes(tr, store=store, only_new=bool(args.only_new))
        rows = [[x["date"], x["item"], x["net_amount"], x["department"], x["lsh"]] for x in data["items"][:50]]
        return CommandResult("finance incomes", data, render_table(["日期", "发放项目", "实发", "部门", "流水号"], rows) if rows else "暂无收入记录。")
    data = finance.fetch_finance_reimbursements(tr)
    rows = [[x["date"], x["order_no"], x["summary"], x["amount"], x["status"]] for x in data["items"]]
    return CommandResult("finance reimbursements", data, render_table(["日期", "单号", "摘要", "金额", "状态"], rows) if rows else "暂无报销记录。")


def _cmd_bhpan(args: argparse.Namespace, _store: ConfigStore, tr: BuaaTransport) -> CommandResult:
    act = args.bhpan_action
    if act == "ls":
        data = bhpan.bhpan_ls(tr, docid=args.docid, sort_by=args.sort)
        rows = [[d["docid"], "[DIR]", d["name"], "-"] for d in data["dirs"]] + [
            [f["docid"], "FILE", f["name"], format_bytes(f["size"])] for f in data["files"]
        ]
        return CommandResult("bhpan ls", data, render_table(["docid", "类型", "名称", "大小"], rows) if rows else "目录为空。")
    if act == "stat":
        data = bhpan.bhpan_stat(tr, docid=args.docid)
        st = data.get("stat") if isinstance(data.get("stat"), dict) else {}
        text = (
            f"docid: {data['docid']}\n"
            f"目录数: {st.get('dirnum', '-')} | 文件数: {st.get('filenum', '-')} | 总大小: {format_bytes(st.get('totalsize'))}"
        )
        return CommandResult("bhpan stat", data, text)
    if act == "download":
        data = bhpan.bhpan_download(tr, docid=args.docid, output_path=Path(args.output))
        return CommandResult("bhpan download", data, f"已下载至 {data['output_path']}（{format_bytes(data['bytes_written'])}）")
    if act == "mkdir":
        data = bhpan.bhpan_mkdir(
            tr,
            parent_docid=args.parent_docid,
            name=args.name,
            dry_run=bool(args.dry_run),
            yes=bool(args.yes),
        )
        return CommandResult("bhpan mkdir", data, _format_write_text(data, f"已创建云盘目录：{args.name}"))
    data = bhpan.bhpan_upload(
        tr,
        local_path=Path(args.local_path),
        parent_docid=args.parent_docid,
        remote_name=args.name,
        dry_run=bool(args.dry_run),
        yes=bool(args.yes),
    )
    return CommandResult("bhpan upload", data, _format_write_text(data, f"已上传文件至云盘：{data.get('name')}"))


def _cmd_gateway(args: argparse.Namespace, _store: ConfigStore, tr: BuaaTransport) -> CommandResult:
    act = args.gw_action
    if act == "status":
        data = gateway.fetch_gateway_status(tr)
        text = f"校园网状态: {'在线' if data['online'] else '离线'} | IP: {data['ip'] or '-'} | 已用: {format_bytes(data['used_bytes'])}"
        return CommandResult("gateway status", data, text)
    if act == "login":
        pw = _read_secret_from_stdin("请输入校园网密码：") if (args.yes and not args.dry_run) else ""
        data = gateway.gateway_login(
            tr,
            username=args.username,
            password=pw,
            ip=args.ip or "",
            ac_id=args.ac_id,
            dry_run=bool(args.dry_run),
            yes=bool(args.yes),
        )
        return CommandResult("gateway login", data, _format_write_text(data, f"校园网登录成功（IP: {data.get('ip')}）。"))
    data = gateway.gateway_logout(
        tr,
        username=args.username,
        ip=args.ip or "",
        ac_id=args.ac_id,
        dry_run=bool(args.dry_run),
        yes=bool(args.yes),
    )
    return CommandResult("gateway logout", data, _format_write_text(data, "校园网已下线。"))


def _cmd_notices_list(args: argparse.Namespace, _store: ConfigStore, tr: BuaaTransport) -> CommandResult:
    data = notices.fetch_notices(tr, source=args.source, limit=args.limit)
    rows = [[n["date"] or "-", n["title"], n["url"]] for n in data["items"]]
    return CommandResult("notices list", data, render_table(["日期", "标题", "链接"], rows, max_widths=[12, 48, None]) if rows else "暂无公告。")


def _cmd_iclass_today(args: argparse.Namespace, _store: ConfigStore, tr: BuaaTransport) -> CommandResult:
    data = iclass.fetch_iclass_today(tr, date_str=args.date)
    rows = [[c["begin_time"], c["end_time"], c["course_name"], c["sign_status_label"]] for c in data["items"]]
    text = (
        f"智慧教室今日课表 ({data['date']}，只读查询)：已签到 {data['signed_count']} / 共 {data['count']} 节\n"
        + (render_table(["开始", "结束", "课程", "签到状态"], rows) if rows else "今日无智慧教室课程。")
    )
    return CommandResult("iclass today", data, text)


def _cmd_ygdk(args: argparse.Namespace, _store: ConfigStore, tr: BuaaTransport) -> CommandResult:
    if args.ygdk_action == "overview":
        data = ygdk.fetch_ygdk_overview(tr)
        s = data.get("summary") if isinstance(data.get("summary"), dict) else {}
        term_str = f"（{data['term_name']}）" if data.get("term_name") else ""
        lines = [
            f"阳光打卡进度{term_str}（只读）| 分类: {data['classify_name'] or data['classify_id']} | 可选项目: {data['item_count']} 项",
        ]
        if "term_count" in s or "term_num" in s:
            lines.append(
                f"本学期有效: {s.get('term_count', '-')} / 目标 {s.get('term_num', '-')} 次"
                f" | 本周: {s.get('week_count', '-')} / {s.get('week_num', '-')} 次"
                f" | 本月: {s.get('month_count', '-')} 次"
                f" | 阳光跑(TD): {s.get('td_count', '-')} 次"
            )
        elif s:
            lines.append(f"进度汇总: {', '.join(f'{k}={v}' for k, v in s.items())}")
        return CommandResult("ygdk overview", data, "\n".join(lines))
    data = ygdk.fetch_ygdk_records(tr, classify_id=args.classify_id, page=args.page, limit=args.limit)
    rows = [[r["time"], r["item_name"], r["place"], r["status"]] for r in data["records"]]
    return CommandResult("ygdk records", data, render_table(["时间", "项目", "地点", "状态"], rows) if rows else "暂无打卡记录。")


def _cmd_bus_schedule(args: argparse.Namespace, _store: ConfigStore, _tr: BuaaTransport) -> CommandResult:
    data = bus.query_bus_schedule(route=args.direction, day_type=args.day_type, after=args.after, limit=args.limit)
    rows = [[u["time"], f"{u['wait_minutes']} 分钟后"] for u in data["upcoming"]]
    header = f"北航校车时刻（只读参考）| {data['route_label']} | {data['day_type']} | 基准时间 {data['after']}"
    body = render_table(["发车时间", "等待"], rows) if rows else "今日已无后续班次。"
    return CommandResult("bus schedule", data, f"{header}\n{body}\n注：{data['note']}")


# ---------------------------------------------------------------------------
# Argument parser construction
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = _BuaaParser(
        prog="buaa-cli",
        description="北航校园全生态个人命令行工具（双模认证、Direct/WebVPN 双路由、写操作护栏、统一 JSON 契约）。",
    )
    parser.add_argument("--json", action="store_true", default=False, help="以 JSON 格式输出")
    parser.add_argument("--config-dir", default=None, help="自定义配置目录（默认 ~/.config/buaa-cli）")
    parser.add_argument("--route", choices=VALID_ROUTES, default=None, help="网络路线：auto/direct/webvpn")
    parser.add_argument("--timeout", type=float, default=None, help="单次请求超时秒数")
    parser.add_argument("--version", action="version", version=f"buaa-cli {__version__}")

    sub = parser.add_subparsers(dest="command", metavar="<command>", required=True)

    # doctor
    p_doc = sub.add_parser("doctor", help="检查配置权限、truststore TLS、浏览器及北航接口连通性")
    p_doc.add_argument("--offline", action="store_true", help="跳过网络探测，仅执行本地自检")
    _add_common(p_doc)
    p_doc.set_defaults(handler=_cmd_doctor, label="doctor")

    # digest
    p_dig = sub.add_parser("digest", help="一键聚合早晚报所需校园快照（课表/考场/作业/评教/博雅/指标/电费/财务）")
    p_dig.add_argument("--no-intranet", action="store_true", help="跳过需校内网/WebVPN 的子模块（希冀/财务/智慧教室）")
    _add_common(p_dig)
    p_dig.set_defaults(handler=_cmd_digest, label="digest")

    # auth
    p_auth = sub.add_parser("auth", help="双模身份认证：浏览器 CDP 弹窗登录 / 无头 SSO 账密登录")
    auth_sub = p_auth.add_subparsers(dest="auth_action", metavar="<action>", required=True)

    p_al = auth_sub.add_parser("login", help="登录北航统一身份认证（默认弹窗；提供 --username 时走无头 SSO）")
    p_al.add_argument("--username", help="统一认证学号/账号（启用无头 SSO 登录）")
    p_al.add_argument("--password-stdin", action="store_true", help="从标准输入读取 SSO 密码（不留 shell 历史）")
    p_al.add_argument("--save-credentials", action="store_true", help="将凭据安全存入本机 Keychain 或 0600 加密文件用于自动续票")
    p_al.add_argument("--credential-backend", choices=("auto", "keychain", "file"), default="auto", help="凭据存储后端")
    p_al.add_argument("--direct-only", action="store_true", help="仅登录 sso.buaa.edu.cn，不激活 d.buaa.edu.cn WebVPN")
    p_al.add_argument("--browser", help="指定 Chrome/Edge 可执行文件路径")
    p_al.add_argument("--profile-dir", help="隔离浏览器 profile 目录")
    p_al.add_argument("--timeout-login", type=float, default=180.0, help="浏览器弹窗等待超时秒数（默认 180）")
    _add_common(p_al)
    p_al.set_defaults(handler=_cmd_auth_login, label="auth login")

    p_as = auth_sub.add_parser("status", help="查看脱敏会话与凭据状态（绝不输出明文 Cookie/密码）")
    _add_common(p_as)
    p_as.set_defaults(handler=_cmd_auth_status, label="auth status")

    p_ao = auth_sub.add_parser("logout", help="清理本地会话 Cookie（需 --yes 或 --dry-run）")
    p_ao.add_argument("--clear-credentials", action="store_true", help="同时清除本地保存的自动续票凭据")
    _add_write_guard(p_ao)
    _add_common(p_ao)
    p_ao.set_defaults(handler=_cmd_auth_logout, label="auth logout")

    # portal
    p_portal = sub.add_parser("portal", help="i北航融合门户（it.buaa.edu.cn）五项账户指标")
    portal_sub = p_portal.add_subparsers(dest="portal_action", metavar="<action>", required=True)
    p_pm = portal_sub.add_parser("metrics", help="查询校园卡余额、网费、未读邮件、待还图书、云盘剩余空间")
    _add_common(p_pm)
    p_pm.set_defaults(handler=_cmd_portal_metrics, label="portal metrics")

    # dorm
    p_dorm = sub.add_parser("dorm", help="宿舍位置与免登电表电量查询")
    dorm_sub = p_dorm.add_subparsers(dest="dorm_action", metavar="<action>", required=True)
    p_di = dorm_sub.add_parser("info", help="通过 gy.buaa.edu.cn 自动查询并绑定本人宿舍")
    _add_common(p_di)
    p_di.set_defaults(handler=_cmd_dorm_info, label="dorm info")

    p_de = dorm_sub.add_parser("electricity", help="查询宿舍剩余电量（免登支持按楼栋/房间/表 ID 查询）")
    p_de.add_argument("--campus", choices=("shahe", "xueyuanlu", "all"), default="shahe", help="校区（默认 shahe）")
    p_de.add_argument("--list-buildings", action="store_true", help="列出免登公开电表楼栋/目录节点")
    p_de.add_argument("--parent-id", type=int, default=0, help="目录树父节点 ID（默认 0）")
    p_de.add_argument("--building", help="楼栋关键字")
    p_de.add_argument("--room", help="房间号关键字")
    p_de.add_argument("--meter-id", help="直接指定电表 ID")
    p_de.add_argument("--host", help="指定电表主机（如 shsd.buaa.edu.cn / xylktsd.buaa.edu.cn）")
    _add_common(p_de)
    p_de.set_defaults(handler=_cmd_dorm_electricity, label="dorm electricity")

    # schedule
    p_sch = sub.add_parser("schedule", help="教务课表查询与 .ics 日历导出（byxt 本科 / --graduate 研究生）")
    sch_sub = p_sch.add_subparsers(dest="schedule_scope", metavar="<scope>", required=True)
    for sc, hlp in (("today", "今日课表"), ("week", "周课表"), ("term", "全学期课表")):
        ps = sch_sub.add_parser(sc, help=hlp)
        ps.add_argument("--term", help="学期代码，如 2026-2027-1")
        ps.add_argument("--week", type=int, help="教学周次")
        if sc == "today":
            ps.add_argument("--date", help="指定日期 YYYY-MM-DD（默认今天）")
        ps.add_argument("--export-ics", help="导出标准 RFC 5545 .ics 日历文件路径")
        ps.add_argument("--graduate", action="store_true", help="使用研究生教务 gsmis 适配器")
        _add_common(ps)
        ps.set_defaults(handler=_cmd_schedule, label=f"schedule {sc}")

    # exams
    p_ex = sub.add_parser("exams", help="教务考场安排查询")
    ex_sub = p_ex.add_subparsers(dest="exams_action", metavar="<action>", required=True)
    p_exl = ex_sub.add_parser("list", help="列出考场时间、地点与座号")
    p_exl.add_argument("--term", help="学期代码")
    p_exl.add_argument("--graduate", action="store_true", help="使用研究生教务适配器")
    _add_common(p_exl)
    p_exl.set_defaults(handler=_cmd_exams_list, label="exams list")

    # grades
    p_gr = sub.add_parser("grades", help="成绩查询、GPA 计算与新出分增量检测")
    gr_sub = p_gr.add_subparsers(dest="grades_action", metavar="<action>", required=True)
    p_grl = gr_sub.add_parser("list", help="查询成绩（省略 --term 时自动查全量历史成绩）")
    p_grl.add_argument("--term", default=None, help="可选学期代码（YYYY-YYYY-N，例如 2025-2026-2；省略查全部学期）")
    _add_common(p_grl)
    p_grl.set_defaults(handler=_cmd_grades_list, label="grades list")

    # program
    p_pr = sub.add_parser("program", help="培养方案修读进度")
    pr_sub = p_pr.add_subparsers(dest="program_action", metavar="<action>", required=True)
    p_prp = pr_sub.add_parser("progress", help="查询各课程模块学分完成度")
    _add_common(p_prp)
    p_prp.set_defaults(handler=_cmd_program_progress, label="program progress")

    # rooms
    p_rm = sub.add_parser("rooms", help="空教室查询")
    rm_sub = p_rm.add_subparsers(dest="rooms_action", metavar="<action>", required=True)
    p_rmf = rm_sub.add_parser("free", help="按校区和日期查询空闲教室")
    p_rmf.add_argument("--campus", choices=("shahe", "xueyuanlu", "hangzhou"), default="shahe")
    p_rmf.add_argument("--date", help="日期 YYYY-MM-DD（默认今天）")
    p_rmf.add_argument("--floor", default="", help="楼层过滤 ID")
    _add_common(p_rmf)
    p_rmf.set_defaults(handler=_cmd_rooms_free, label="rooms free")

    # xk
    p_xk = sub.add_parser("xk", help="本科选课系统（byxk.buaa.edu.cn）查询、选课与退课")
    xk_sub = p_xk.add_subparsers(dest="xk_action", metavar="<action>", required=True)
    p_xkl = xk_sub.add_parser("list", help="查看当前已选/预选课程")
    p_xkl.add_argument("--pre-select", action="store_true", help="查看预选志愿列表")
    _add_common(p_xkl)
    p_xkl.set_defaults(handler=_cmd_xk, label="xk list")

    p_xks = xk_sub.add_parser("search", help="检索可选课程")
    p_xks.add_argument("keyword", nargs="?", default="", help="课程名/教师关键字")
    p_xks.add_argument("--campus", choices=("shahe", "xueyuanlu"), default="shahe")
    p_xks.add_argument("--scope", choices=xk.VALID_SCOPES, default="TJKC")
    p_xks.add_argument("--page", type=int, default=1)
    p_xks.add_argument("--size", type=int, default=20)
    p_xks.add_argument("--hide-conflict", action="store_true")
    _add_common(p_xks)
    p_xks.set_defaults(handler=_cmd_xk, label="xk search")

    p_xka = xk_sub.add_parser("select", help="选课（内置 --dry-run / --yes 安全护栏）")
    p_xka.add_argument("--clazz-id", required=True, help="教学班 JXBID")
    p_xka.add_argument("--secret-val", required=True, help="选课校验 secretVal")
    p_xka.add_argument("--scope", choices=xk.VALID_SCOPES, default="TJKC")
    p_xka.add_argument("--batch-id", help="预选批次 ID（可选）")
    p_xka.add_argument("--volunteer", type=int, help="预选志愿序号")
    _add_write_guard(p_xka)
    _add_common(p_xka)
    p_xka.set_defaults(handler=_cmd_xk, label="xk select")

    p_xkd = xk_sub.add_parser("drop", help="退课（不可逆，内置 --dry-run / --yes 安全护栏）")
    p_xkd.add_argument("--clazz-id", required=True, help="教学班 JXBID")
    p_xkd.add_argument("--secret-val", required=True, help="选课校验 secretVal")
    p_xkd.add_argument("--scope", choices=xk.VALID_SCOPES, default="TJKC")
    _add_write_guard(p_xkd)
    _add_common(p_xkd)
    p_xkd.set_defaults(handler=_cmd_xk, label="xk drop")

    # eval
    p_ev = sub.add_parser("eval", help="教学评教（spoc.buaa.edu.cn/pjxt）状态查询与提交")
    ev_sub = p_ev.add_subparsers(dest="eval_action", metavar="<action>", required=True)
    p_evs = ev_sub.add_parser("status", help="查看当前未评教门数")
    _add_common(p_evs)
    p_evs.set_defaults(handler=_cmd_eval, label="eval status")

    p_evl = ev_sub.add_parser("list", help="列出待评教课程列表")
    p_evl.add_argument("--all", action="store_true", help="包含已完成评教的课程")
    _add_common(p_evl)
    p_evl.set_defaults(handler=_cmd_eval, label="eval list")

    p_evb = ev_sub.add_parser("submit", help="提交单门评教（不可逆，内置 --dry-run / --yes 安全护栏）")
    p_evb.add_argument("--task-id", required=True, help="评教任务 rwid")
    p_evb.add_argument("--questionnaire-id", required=True, help="问卷 wjid")
    p_evb.add_argument("--teacher-id", required=True, help="被评教师 bpjrid")
    p_evb.add_argument("--course-code", required=True, help="课程代码 kcdm")
    p_evb.add_argument("--level", choices=("perfect", "good", "average", "unqualified"), default="good")
    p_evb.add_argument("--comment", default="", help="文字评语（perfect/unqualified 须 10-200 字）")
    _add_write_guard(p_evb)
    _add_common(p_evb)
    p_evb.set_defaults(handler=_cmd_eval, label="eval submit")

    # spoc
    p_sp = sub.add_parser("spoc", help="智学北航 SPOC 课程、作业、课件下载与提交")
    sp_sub = p_sp.add_subparsers(dest="spoc_action", metavar="<action>", required=True)
    p_spc = sp_sub.add_parser("courses", help="列出本学期 SPOC 课程")
    p_spc.add_argument("--term", help="学期代码，如 2026-20271")
    _add_common(p_spc)
    p_spc.set_defaults(handler=_cmd_spoc, label="spoc courses")

    p_sph = sp_sub.add_parser("homework", help="列出 SPOC 作业与截止时间")
    p_sph.add_argument("--term", help="学期代码")
    p_sph.add_argument("--course-id", help="仅查指定课程 kcid")
    p_sph.add_argument("--pending", action="store_true", help="仅显示未交作业")
    _add_common(p_sph)
    p_sph.set_defaults(handler=_cmd_spoc, label="spoc homework")

    p_spm = sp_sub.add_parser("materials", help="列出指定课程课件")
    p_spm.add_argument("--course-id", required=True, help="课程 kcid")
    _add_common(p_spm)
    p_spm.set_defaults(handler=_cmd_spoc, label="spoc materials")

    p_spd = sp_sub.add_parser("download", help="下载 SPOC 课件或作业附件")
    p_spd.add_argument("--file-id", required=True, help="文件标识 scjlid/wjid")
    p_spd.add_argument("-o", "--output", required=True, help="本地保存路径")
    _add_common(p_spd)
    p_spd.set_defaults(handler=_cmd_spoc, label="spoc download")

    p_sps = sp_sub.add_parser("submit", help="提交 SPOC 文件作业（内置 --dry-run / --yes 安全护栏）")
    p_sps.add_argument("--course-id", required=True)
    p_sps.add_argument("--homework-id", required=True)
    p_sps.add_argument("--file-id", required=True)
    p_sps.add_argument("--file-name", required=True)
    _add_write_guard(p_sps)
    _add_common(p_sps)
    p_sps.set_defaults(handler=_cmd_spoc, label="spoc submit")

    # judge
    p_jg = sub.add_parser("judge", help="希冀平台（judge.buaa.edu.cn，校外自动走 WebVPN）课程与作业")
    jg_sub = p_jg.add_subparsers(dest="judge_action", metavar="<action>", required=True)
    p_jgc = jg_sub.add_parser("courses", help="列出希冀课程")
    _add_common(p_jgc)
    p_jgc.set_defaults(handler=_cmd_judge, label="judge courses")

    p_jgh = jg_sub.add_parser("homework", help="串行拉取希冀课程作业")
    p_jgh.add_argument("--course-id", help="仅查指定希冀课程 ID")
    p_jgh.add_argument("--pending", action="store_true", help="仅显示未交作业")
    _add_common(p_jgh)
    p_jgh.set_defaults(handler=_cmd_judge, label="judge homework")

    # classroom
    p_cl = sub.add_parser("classroom", help="北航课堂直播/回放检索、流地址、逐字稿与去重 PPT 导出")
    cl_sub = p_cl.add_subparsers(dest="classroom_action", metavar="<action>", required=True)
    p_cls = cl_sub.add_parser("search", help="搜索全校课堂直播与回放（已修正 sub_status 映射）")
    p_cls.add_argument("--title", default="", help="课程名称关键字")
    p_cls.add_argument("--teacher", default="", help="教师姓名")
    p_cls.add_argument("--course-code", default="", help="课程代码")
    p_cls.add_argument("--date", default="", help="上课日期 YYYY-MM-DD")
    p_cls.add_argument("--page", type=int, default=1)
    p_cls.add_argument("--per-page", type=int, default=20)
    _add_common(p_cls)
    p_cls.set_defaults(handler=_cmd_classroom, label="classroom search")

    p_cld = cl_sub.add_parser("detail", help="查看某课程下全部录播课次")
    p_cld.add_argument("--course-id", required=True)
    p_cld.add_argument("--sub-id")
    _add_common(p_cld)
    p_cld.set_defaults(handler=_cmd_classroom, label="classroom detail")

    p_clm = cl_sub.add_parser("stream", help="解析直播 m3u8 / 回放 MP4 直链")
    p_clm.add_argument("--course-id", required=True)
    p_clm.add_argument("--sub-id", required=True)
    _add_common(p_clm)
    p_clm.set_defaults(handler=_cmd_classroom, label="classroom stream")

    p_clt = cl_sub.add_parser("transcript", help="导出课堂官方转写逐字稿为 Markdown")
    p_clt.add_argument("--course-id", required=True)
    p_clt.add_argument("--sub-id", required=True)
    p_clt.add_argument("-o", "--output", help="保存为 .md 文件路径")
    _add_common(p_clt)
    p_clt.set_defaults(handler=_cmd_classroom, label="classroom transcript")

    p_clp = cl_sub.add_parser("ppt", help="拉取课堂 PPT 时间轴，支持相似页去重与 .pptx 导出")
    p_clp.add_argument("--course-id", required=True)
    p_clp.add_argument("--sub-id", required=True)
    p_clp.add_argument("--dedup", action="store_true", help="过滤相邻重复/相似 PPT 截图")
    p_clp.add_argument("--output-dir", help="下载 PPT 图片保存目录")
    p_clp.add_argument("--export-pptx", help="导出 .pptx 路径（需可选依赖 [ppt]）")
    _add_common(p_clp)
    p_clp.set_defaults(handler=_cmd_classroom, label="classroom ppt")

    # boya
    p_by = sub.add_parser("boya", help="博雅课程（bykc.buaa.edu.cn，AES+RSA 加密）查询、选课与退课")
    by_sub = p_by.add_subparsers(dest="boya_action", metavar="<action>", required=True)
    p_byl = by_sub.add_parser("list", help="列出本学期博雅课程")
    p_byl.add_argument("--page", type=int, default=1)
    p_byl.add_argument("--size", type=int, default=20)
    p_byl.add_argument("--all", action="store_true", help="包含已过期/选课结束课程")
    _add_common(p_byl)
    p_byl.set_defaults(handler=_cmd_boya, label="boya list")

    p_bym = by_sub.add_parser("mine", help="查看本学期已选博雅课程")
    _add_common(p_bym)
    p_bym.set_defaults(handler=_cmd_boya, label="boya mine")

    p_bys = by_sub.add_parser("stats", help="查看个人博雅修读统计")
    _add_common(p_bys)
    p_bys.set_defaults(handler=_cmd_boya, label="boya stats")

    p_bye = by_sub.add_parser("enroll", help="选报博雅课程（内置 --dry-run / --yes 安全护栏）")
    p_bye.add_argument("course_id", type=int, help="博雅课程 ID")
    _add_write_guard(p_bye)
    _add_common(p_bye)
    p_bye.set_defaults(handler=_cmd_boya, label="boya enroll")

    p_byd = by_sub.add_parser("drop", help="退选博雅课程（不可逆，内置 --dry-run / --yes 安全护栏）")
    p_byd.add_argument("course_id", type=int, help="博雅课程 ID")
    _add_write_guard(p_byd)
    _add_common(p_byd)
    p_byd.set_defaults(handler=_cmd_boya, label="boya drop")

    # library
    p_lib = sub.add_parser("library", help="图书馆借阅查询与座位预约/取消")
    lib_sub = p_lib.add_subparsers(dest="lib_action", metavar="<action>", required=True)
    p_libl = lib_sub.add_parser("loans", help="查看当前在借图书与应还日期（DIRECT_ONLY）")
    p_libl.add_argument("--page", type=int, default=1)
    p_libl.add_argument("--size", type=int, default=20)
    _add_common(p_libl)
    p_libl.set_defaults(handler=_cmd_library, label="library loans")

    p_libs = lib_sub.add_parser("seats", help="查看图书馆馆区或指定分区余座")
    p_libs.add_argument("--area-id", help="分区 ID（留空则返回馆区列表）")
    p_libs.add_argument("--segment", help="时段 ID")
    p_libs.add_argument("--day", help="预约日期 YYYY-MM-DD")
    _add_common(p_libs)
    p_libs.set_defaults(handler=_cmd_library, label="library seats")

    p_libr = lib_sub.add_parser("reserve", help="预约图书馆座位（内置 --dry-run / --yes 安全护栏）")
    p_libr.add_argument("--seat-id", required=True)
    p_libr.add_argument("--segment", required=True)
    p_libr.add_argument("--day", required=True, help="YYYY-MM-DD")
    _add_write_guard(p_libr)
    _add_common(p_libr)
    p_libr.set_defaults(handler=_cmd_library, label="library reserve")

    p_libc = lib_sub.add_parser("cancel", help="取消图书馆座位预约（内置 --dry-run / --yes 安全护栏）")
    p_libc.add_argument("reservation_id", help="预约记录 ID")
    _add_write_guard(p_libc)
    _add_common(p_libc)
    p_libc.set_defaults(handler=_cmd_library, label="library cancel")

    # venue
    p_vn = sub.add_parser("venue", help="体育场馆与研讨室（cgyy.buaa.edu.cn）查询、预约与取消")
    vn_sub = p_vn.add_subparsers(dest="venue_action", metavar="<action>", required=True)
    p_vnl = vn_sub.add_parser("list", help="列出所有可预约场馆/研讨室站点")
    _add_common(p_vnl)
    p_vnl.set_defaults(handler=_cmd_venue, label="venue list")

    p_vns = vn_sub.add_parser("slots", help="查询某站点指定日期的可预约时段")
    p_vns.add_argument("--site-id", required=True)
    p_vns.add_argument("--date", help="YYYY-MM-DD")
    _add_common(p_vns)
    p_vns.set_defaults(handler=_cmd_venue, label="venue slots")

    p_vnb = vn_sub.add_parser("book", help="提交场馆/研讨室预约（内置 --dry-run / --yes 安全护栏）")
    p_vnb.add_argument("--site-id", required=True)
    p_vnb.add_argument("--space-id", required=True)
    p_vnb.add_argument("--time-ids", required=True, help="逗号分隔的时段 ID，如 101,102")
    p_vnb.add_argument("--date", required=True, help="YYYY-MM-DD")
    p_vnb.add_argument("--phone", required=True, help="联系电话")
    p_vnb.add_argument("--theme", default="学习研讨")
    p_vnb.add_argument("--joiners", type=int, default=1)
    _add_write_guard(p_vnb)
    _add_common(p_vnb)
    p_vnb.set_defaults(handler=_cmd_venue, label="venue book")

    p_vnc = vn_sub.add_parser("cancel", help="取消场馆/研讨室订单（内置 --dry-run / --yes 安全护栏）")
    p_vnc.add_argument("order_id", type=int, help="订单 ID")
    _add_write_guard(p_vnc)
    _add_common(p_vnc)
    p_vnc.set_defaults(handler=_cmd_venue, label="venue cancel")

    # finance
    p_fn = sub.add_parser("finance", help="网上财务系统（chaxun.icw，校外自动走 WebVPN）收入与报销")
    fn_sub = p_fn.add_subparsers(dest="finance_action", metavar="<action>", required=True)
    p_fni = fn_sub.add_parser("incomes", help="查询学生收入流水（支持 lsh 增量去重）")
    p_fni.add_argument("--only-new", action="store_true", help="仅返回未见过的最新流水")
    _add_common(p_fni)
    p_fni.set_defaults(handler=_cmd_finance, label="finance incomes")

    p_fnr = fn_sub.add_parser("reimbursements", help="查询个人报销记录")
    _add_common(p_fnr)
    p_fnr.set_defaults(handler=_cmd_finance, label="finance reimbursements")

    # bhpan
    p_bp = sub.add_parser("bhpan", help="北航云盘（AnyShare 7，DIRECT_ONLY）列表、下载、上传与建目录")
    bp_sub = p_bp.add_subparsers(dest="bhpan_action", metavar="<action>", required=True)
    p_bpl = bp_sub.add_parser("ls", help="列出云盘目录内容（默认个人根目录）")
    p_bpl.add_argument("--docid", help="目标目录 gns:// docid")
    p_bpl.add_argument("--sort", choices=("name", "time", "size"), default="name")
    _add_common(p_bpl)
    p_bpl.set_defaults(handler=_cmd_bhpan, label="bhpan ls")

    p_bps = bp_sub.add_parser("stat", help="查询目录/文件体积统计")
    p_bps.add_argument("docid", help="目标 gns:// docid")
    _add_common(p_bps)
    p_bps.set_defaults(handler=_cmd_bhpan, label="bhpan stat")

    p_bpd = bp_sub.add_parser("download", help="下载单个云盘文件")
    p_bpd.add_argument("docid", help="文件 gns:// docid")
    p_bpd.add_argument("-o", "--output", required=True, help="本地保存路径")
    _add_common(p_bpd)
    p_bpd.set_defaults(handler=_cmd_bhpan, label="bhpan download")

    p_bpm = bp_sub.add_parser("mkdir", help="在云盘新建目录（内置 --dry-run / --yes 安全护栏）")
    p_bpm.add_argument("--parent-docid", required=True)
    p_bpm.add_argument("name", help="新目录名称")
    _add_write_guard(p_bpm)
    _add_common(p_bpm)
    p_bpm.set_defaults(handler=_cmd_bhpan, label="bhpan mkdir")

    p_bpu = bp_sub.add_parser("upload", help="上传本地文件到云盘（支持秒传，内置 --dry-run / --yes 安全护栏）")
    p_bpu.add_argument("local_path", help="本地文件路径")
    p_bpu.add_argument("--parent-docid", required=True, help="目标父目录 docid")
    p_bpu.add_argument("--name", help="远端文件名（默认与本地一致）")
    _add_write_guard(p_bpu)
    _add_common(p_bpu)
    p_bpu.set_defaults(handler=_cmd_bhpan, label="bhpan upload")

    # gateway
    p_gw = sub.add_parser("gateway", help="校园网深澜 SRun 网关（gw.buaa.edu.cn，仅校内有效）")
    gw_sub = p_gw.add_subparsers(dest="gw_action", metavar="<action>", required=True)
    p_gws = gw_sub.add_parser("status", help="查询当前校园网在线状态")
    _add_common(p_gws)
    p_gws.set_defaults(handler=_cmd_gateway, label="gateway status")

    p_gwl = gw_sub.add_parser("login", help="校园网 SRun 认证上线（内置 --dry-run / --yes 安全护栏）")
    p_gwl.add_argument("--username", required=True)
    p_gwl.add_argument("--password-stdin", action="store_true")
    p_gwl.add_argument("--ip", help="指定本机 IP（留空由网关返回）")
    p_gwl.add_argument("--ac-id", help="指定接入点 AC ID")
    _add_write_guard(p_gwl)
    _add_common(p_gwl)
    p_gwl.set_defaults(handler=_cmd_gateway, label="gateway login")

    p_gwo = gw_sub.add_parser("logout", help="校园网注销下线（内置 --dry-run / --yes 安全护栏）")
    p_gwo.add_argument("--username", required=True)
    p_gwo.add_argument("--ip")
    p_gwo.add_argument("--ac-id")
    _add_write_guard(p_gwo)
    _add_common(p_gwo)
    p_gwo.set_defaults(handler=_cmd_gateway, label="gateway logout")

    # notices
    p_nt = sub.add_parser("notices", help="教务部与校园网公开公告（免登）")
    nt_sub = p_nt.add_subparsers(dest="notices_action", metavar="<action>", required=True)
    p_ntl = nt_sub.add_parser("list", help="拉取最新公开公告")
    p_ntl.add_argument("--source", choices=("news", "jiaowu"), default="news", help="公告源：news（公网免登，默认）或 jiaowu（校内/WebVPN）")
    p_ntl.add_argument("--limit", type=int, default=20)
    _add_common(p_ntl)
    p_ntl.set_defaults(handler=_cmd_notices_list, label="notices list")

    # iclass (READ-ONLY)
    p_ic = sub.add_parser("iclass", help="智慧教室今日课表与签到状态（严格只读，不提供代签）")
    ic_sub = p_ic.add_subparsers(dest="iclass_action", metavar="<action>", required=True)
    p_ict = ic_sub.add_parser("today", help="查询今日智慧教室课表与签到状态")
    p_ict.add_argument("--date", help="日期 YYYY-MM-DD（默认今天）")
    _add_common(p_ict)
    p_ict.set_defaults(handler=_cmd_iclass_today, label="iclass today")

    # ygdk (READ-ONLY)
    p_yg = sub.add_parser("ygdk", help="阳光打卡进度与记录查询（严格只读，不提供代跑）")
    yg_sub = p_yg.add_subparsers(dest="ygdk_action", metavar="<action>", required=True)
    p_ygo = yg_sub.add_parser("overview", help="查询本学期阳光打卡达标进度概览")
    _add_common(p_ygo)
    p_ygo.set_defaults(handler=_cmd_ygdk, label="ygdk overview")

    p_ygr = yg_sub.add_parser("records", help="查询阳光打卡历史记录")
    p_ygr.add_argument("--classify-id", type=int)
    p_ygr.add_argument("--page", type=int, default=1)
    p_ygr.add_argument("--limit", type=int, default=20)
    _add_common(p_ygr)
    p_ygr.set_defaults(handler=_cmd_ygdk, label="ygdk records")

    # bus (READ-ONLY)
    p_bs = sub.add_parser("bus", help="沙河/学院路校车时刻只读查询")
    bs_sub = p_bs.add_subparsers(dest="bus_action", metavar="<action>", required=True)
    p_bss = bs_sub.add_parser("schedule", help="查询校车班次与下一班等待时间")
    p_bss.add_argument(
        "--direction",
        choices=("shahe-to-xueyuanlu", "xueyuanlu-to-shahe", "s2x", "x2s"),
        default="shahe-to-xueyuanlu",
        help="方向（默认 shahe-to-xueyuanlu）",
    )
    p_bss.add_argument("--day-type", choices=("auto", "weekday", "weekend"), default="auto")
    p_bss.add_argument("--after", help="起始时间 HH:MM（默认当前北京时间）")
    p_bss.add_argument("--limit", type=int, default=5, help="显示后续班次条数")
    _add_common(p_bss)
    p_bss.set_defaults(handler=_cmd_bus_schedule, label="bus schedule")

    return parser


def _configure_stdio_utf8() -> None:
    """Prevent UnicodeEncodeError on Windows GBK/cp936 consoles."""
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main(argv: Sequence[str] | None = None) -> int:
    _configure_stdio_utf8()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    _BuaaParser.json_mode = "--json" in raw_argv
    parser = build_parser()
    args = parser.parse_args(raw_argv)
    json_mode = bool(getattr(args, "json", False))
    label = str(getattr(args, "label", args.command or ""))

    try:
        store = _make_store(args)
        transport = _make_transport(args, store)
        result: CommandResult = args.handler(args, store, transport)
    except BuaaCLIError as exc:
        if json_mode:
            print(json_error(label, exc.to_dict()))
        else:
            print(f"错误 [{exc.code}]：{exc}", file=sys.stderr)
            if exc.hint:
                print(f"提示：{exc.hint}", file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        if json_mode:
            print(json_error(label, {"code": "INTERRUPTED", "message": "操作已取消。"}))
        else:
            print("操作已取消。", file=sys.stderr)
        return 1

    try:
        if json_mode:
            print(json_ok(result.command, result.data, warnings=result.warnings))
        else:
            print(result.text)
            for w in result.warnings:
                print(f"警告：{w}", file=sys.stderr)
    except BrokenPipeError:
        return 0
    return result.exit_code
