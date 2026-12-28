"""Command-line interface for bili-cli: Bilibili reads and guarded CSRF writes."""

from __future__ import annotations

import argparse
import json
import re
import sys
import webbrowser
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bili_cli import __version__, qr_login
from bili_cli.client import (
    API_BASE,
    DEFAULT_TIMEOUT,
    PATH_ARCHIVE_LIKE,
    PATH_COIN_ADD,
    PATH_FAV_DEAL,
    PATH_RELATION_MODIFY,
    PATH_REPLY_ADD,
    PATH_TOVIEW_ADD,
    PATH_TOVIEW_DEL,
    BiliClient,
)
from bili_cli.config import ConfigStore, parse_cookie_string
from bili_cli.errors import (
    AuthRequiredError,
    BiliCLIError,
    ConfirmationRequiredError,
    CsrfRequiredError,
    InvalidArgumentError,
    RiskControlError,
)
from bili_cli.formatting import format_count, mask_secret, render_table
from bili_cli.parsers import (
    parse_favorite_folders,
    parse_favorite_resources,
    parse_feed,
    parse_nav,
    parse_popular,
    parse_replies,
    parse_search,
    parse_subtitles,
    parse_user_profile,
    parse_user_videos,
    parse_video,
    parse_watch_later,
)
from bili_cli.write_ops import (
    COMMENT_MAX_LENGTH,
    WriteThrottle,
    missing_auth_warnings,
    redact_form_params,
    resolve_video_ids,
)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_INVALID_ARGUMENT = 2
EXIT_AUTH_REQUIRED = 3
EXIT_CODES = {
    "INVALID_ARGUMENT": EXIT_INVALID_ARGUMENT,
    "CONFIRMATION_REQUIRED": EXIT_INVALID_ARGUMENT,
    "AUTH_REQUIRED": EXIT_AUTH_REQUIRED,
    "CSRF_REQUIRED": EXIT_AUTH_REQUIRED,
}

SEARCH_TYPES = {
    "video": "video",
    "user": "bili_user",
    "bili_user": "bili_user",
    "bangumi": "media_bangumi",
    "media_bangumi": "media_bangumi",
}

BVID_RE = re.compile(r"^BV[0-9A-Za-z]{10}$")

AUTH_GUIDE_STEPS = [
    "推荐：执行 `bili-cli auth login`，用 B 站 App 扫码登录，自动写入 SESSDATA 与 bili_jct。",
    "在浏览器登录 bilibili.com。",
    "打开开发者工具（F12）→ Application/应用 → Cookies → https://www.bilibili.com。",
    "复制 SESSDATA 与 bili_jct 的值（写操作需要 bili_jct；可选：DedeUserID）。",
    "执行 `bili-cli auth set --cookie-stdin`，粘贴 `SESSDATA=值; bili_jct=值` 后回车，再按 Ctrl-D 结束输入。",
    "执行 `bili-cli auth status` 确认已配置；`bili-cli doctor` 检查权限、CSRF 就绪状态与连通性。",
]
AUTH_GUIDE_NOTES = [
    "配置文件位于 ~/.config/bili-cli/config.json，目录权限 0700、文件权限 0600。",
    "也可以不落盘：设置环境变量 BILI_CLI_SESSDATA 或 BILI_CLI_COOKIE。",
    "只读命令仅发 GET 请求；写操作全部支持 --dry-run 预览，真实写入必须显式传 --yes 并附带 bili_jct。",
    "SESSDATA 与 bili_jct 等同于登录凭证，不要贴到聊天记录、issue 或提交进 Git。",
]


@dataclass
class Result:
    """One command outcome: JSON payload, human text and soft warnings."""

    data: dict[str, Any]
    text: str = ""
    warnings: list[str] = field(default_factory=list)


# ------------------------------------------------------------------ construction


def build_store() -> ConfigStore:
    """Config store honouring BILI_CLI_CONFIG_DIR."""
    return ConfigStore()


def build_client(args: argparse.Namespace) -> BiliClient:
    """Client with the stored (or environment) credentials loaded."""
    return BiliClient(build_store().load(), timeout=getattr(args, "timeout", DEFAULT_TIMEOUT))


def build_throttle() -> WriteThrottle:
    """Gentle cross-process write throttle using the active config directory."""
    return WriteThrottle(build_store().config_dir)


# ---------------------------------------------------------------------- helpers


def _limit(value: object, *, maximum: int, name: str) -> int:
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise InvalidArgumentError(f"{name} 必须是整数。") from None
    if number < 1 or number > maximum:
        raise InvalidArgumentError(f"{name} 必须在 1 到 {maximum} 之间（当前 {number}）。")
    return number


def _page(value: object) -> int:
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise InvalidArgumentError("--page 必须是整数。") from None
    if number < 1:
        raise InvalidArgumentError(f"--page 必须大于等于 1（当前 {number}）。")
    return number


def _parse_video_target(text: str) -> tuple[str | None, int | None]:
    target = (text or "").strip()
    if BVID_RE.match(target):
        return target, None
    lowered = target.lower()
    if lowered.startswith("av") and lowered[2:].isdigit():
        return None, int(lowered[2:])
    if target.isdigit():
        return None, int(target)
    raise InvalidArgumentError(f"无法识别的视频标识：{text!r}（支持 BV 号或 av 号）。")


def _positive_int(value: object, what: str) -> int:
    text = str(value).strip()
    if not text.isdigit() or int(text) <= 0:
        raise InvalidArgumentError(f"无法识别的{what}：{value!r}（应为正整数）。")
    return int(text)


def _parse_mid(value: object) -> int:
    return _positive_int(value, "用户 ID")


def _require_login(client: BiliClient, what: str) -> None:
    if not client.credentials.has_login:
        raise AuthRequiredError(
            f"{what}需要登录态：请先配置 SESSDATA（`bili-cli auth guide` 查看步骤）。"
        )


def _require_write_auth(client: BiliClient, what: str) -> None:
    if not client.credentials.has_login:
        raise AuthRequiredError(
            f"{what}需要登录态 SESSDATA：请先执行 `bili-cli auth login` 扫码登录。"
        )
    if not client.credentials.bili_jct:
        raise CsrfRequiredError(
            f"{what}需要 bili_jct CSRF Token，当前会话缺少 bili_jct，"
            "请执行 `bili-cli auth login` 重新扫码登录。"
        )


def _table(headers: list[str], rows: list[list[str]], max_widths: list[int] | None = None) -> str:
    return render_table(headers, rows, max_widths=max_widths)


def _video_rows(items: list[dict[str, Any]]) -> list[list[str]]:
    rows: list[list[str]] = []
    for item in items:
        owner = item.get("owner") or item.get("upper") or {}
        name = item.get("author") or owner.get("name") or ""
        plays = item.get("play")
        if plays is None:
            plays = (item.get("stat") or {}).get("view", 0)
        rows.append(
            [
                str(item.get("bvid") or f"av{item.get('aid', 0)}"),
                str(name),
                format_count(plays),
                str(item.get("duration_text") or ""),
                str(item.get("title") or ""),
            ]
        )
    return rows


def _video_table(items: list[dict[str, Any]]) -> str:
    return _table(
        ["BV", "UP", "播放", "时长", "标题"],
        _video_rows(items),
        max_widths=[14, 18, 10, 10, 48],
    )


def _video_text(video: dict[str, Any]) -> str:
    stat = video["stat"]
    owner = video["owner"]
    ident = video["bvid"] or f"av{video['aid']}"
    lines = [
        f"{ident}  {video['title']}",
        f"UP: {owner['name']} (mid {owner['mid']})  时长 {video['duration_text']}  "
        f"发布 {video['pubdate_text']}  分区 {video['tname'] or '-'}",
        f"播放 {format_count(stat['view'])}  弹幕 {format_count(stat['danmaku'])}  "
        f"点赞 {format_count(stat['like'])}  投币 {format_count(stat['coin'])}  "
        f"收藏 {format_count(stat['favorite'])}  评论 {format_count(stat['reply'])}",
        f"链接: {video['url']}",
    ]
    if video["desc"]:
        lines.append(f"简介: {video['desc']}")
    if len(video["pages"]) > 1:
        lines.append(f"分P: {len(video['pages'])} 个")
    return "\n".join(lines)


def _credentials_text(creds: Any) -> str:
    masked = creds.masked()
    lines = [f"登录态: {'已配置' if masked['configured'] else '未配置'}"]
    for name, value in masked["fields"].items():
        source = masked["sources"].get(name, "-")
        lines.append(f"  {name}: {value or '(空)'}  来源: {source}")
    return "\n".join(lines)


def _execute_write(
    args: argparse.Namespace,
    *,
    action: str,
    action_label: str,
    path: str,
    form_params: Mapping[str, Any],
    target: Mapping[str, Any],
    sender: Callable[[BiliClient], dict[str, Any]],
    summary_text: str,
) -> Result:
    """Apply dry-run / --yes / CSRF / gentle-throttle guardrails for every write action."""
    dry_run = bool(getattr(args, "dry_run", False))
    confirmed = bool(getattr(args, "yes", False))

    client = build_client(args)
    throttle = build_throttle()
    min_interval = throttle.interval_for(action)
    request_preview = {
        "method": "POST",
        "url": f"{API_BASE}{path}",
        "content_type": "application/x-www-form-urlencoded",
        "params": redact_form_params(form_params, client.credentials),
    }
    auth_state = {
        "has_sessdata": client.credentials.has_login,
        "has_bili_jct": bool(client.credentials.bili_jct),
    }

    if dry_run:
        warnings = list(client.credentials.warnings)
        if confirmed:
            warnings.append("同时指定了 --dry-run 与 --yes，已按 --dry-run 仅预览，未发出真实请求。")
        warnings.extend(missing_auth_warnings(client.credentials))
        data = {
            "action": action,
            "dry_run": True,
            "executed": False,
            "target": dict(target),
            "request": request_preview,
            "auth": auth_state,
            "throttle": {"min_interval_seconds": min_interval, "waited_seconds": 0.0},
        }
        lines = [
            f"[DRY-RUN] {summary_text}（未发出真实请求）",
            f"目标接口: POST {request_preview['url']}",
            f"请求参数: {json.dumps(request_preview['params'], ensure_ascii=False)}",
            f"节流间隔: >= {min_interval:g}s  凭证就绪: SESSDATA={'有' if auth_state['has_sessdata'] else '无'} / bili_jct={'有' if auth_state['has_bili_jct'] else '无'}",
        ]
        return Result(data=data, text="\n".join(lines), warnings=warnings)

    if not confirmed:
        raise ConfirmationRequiredError(
            f"{action_label}属于写操作，默认不直接发出请求。请先用 `--dry-run` 预览请求参数，"
            "确认无误后附加 `--yes` 执行。"
        )

    _require_write_auth(client, action_label)
    waited = throttle.wait_if_needed(action)
    try:
        raw_response = sender(client)
    finally:
        # Record timestamp once a live write attempt has been dispatched so retries stay throttled.
        throttle.record(action)

    warnings = list(client.credentials.warnings) + list(client.warnings)
    if waited > 0:
        warnings.append(f"已按温和节流策略等待 {waited:g} 秒后发出写请求。")

    api_data = raw_response.get("data")
    response_summary: dict[str, Any] = {
        "code": raw_response.get("code", 0),
        "message": raw_response.get("message") or raw_response.get("msg") or "",
    }
    if api_data is not None:
        response_summary["data"] = api_data

    data = {
        "action": action,
        "dry_run": False,
        "executed": True,
        "target": dict(target),
        "request": request_preview,
        "auth": auth_state,
        "throttle": {"min_interval_seconds": min_interval, "waited_seconds": waited},
        "response": response_summary,
    }
    lines = [f"已执行：{summary_text}"]
    if isinstance(api_data, Mapping) and api_data.get("rpid"):
        lines.append(f"评论 ID (rpid): {api_data['rpid']}")
    if isinstance(api_data, Mapping) and api_data.get("success_toast"):
        lines.append(f"接口提示: {api_data['success_toast']}")
    return Result(data=data, text="\n".join(lines), warnings=warnings)


# ---------------------------------------------------------------- read commands


def cmd_doctor(args: argparse.Namespace) -> Result:
    store = build_store()
    permissions = store.check_permissions()
    warnings = store.permission_warnings()
    creds = store.load()
    client = build_client(args)
    network: dict[str, Any] = {"reachable": False}
    try:
        client.ensure_fingerprint()
        nav = parse_nav(client.nav())
        buvid3, buvid4 = client.fingerprint
        network = {
            "reachable": True,
            "buvid3": bool(buvid3),
            "buvid4": bool(buvid4),
            "wbi_keys": nav["wbi_keys"],
            "is_login": nav["is_login"],
            "mid": nav["mid"],
            "uname": nav["uname"],
        }
    except BiliCLIError as exc:
        network = {"reachable": False, "error": {"code": exc.code, "message": str(exc)}}
    warnings.extend(client.warnings)
    data = {
        "version": __version__,
        "read_only": False,
        "write_capable": True,
        "csrf_ready": creds.has_csrf,
        "config_dir": str(store.config_dir),
        "config_file": str(store.config_file),
        "config_exists": store.exists(),
        "permissions": permissions,
        "credentials": creds.masked(),
        "network": network,
    }
    lines = [
        f"bili-cli {__version__}（读默认 GET；写操作需 bili_jct + --yes，支持 --dry-run）",
        f"配置目录: {store.config_dir}",
        f"配置文件: {store.config_file}（{'存在' if store.exists() else '不存在'}）",
        _credentials_text(creds),
        f"写操作就绪 (SESSDATA + bili_jct): {'是' if creds.has_csrf else '否'}",
    ]
    if network["reachable"]:
        lines.append(
            f"网络: 可达  匿名指纹 buvid3={'有' if network['buvid3'] else '无'}  "
            f"WBI 密钥={'正常' if network['wbi_keys'] else '缺失'}  "
            f"登录={'是' if network['is_login'] else '否'}"
        )
    else:
        error = network.get("error", {})
        lines.append(f"网络: 不可达（{error.get('code', 'UNKNOWN')}）{error.get('message', '')}")
    return Result(data=data, text="\n".join(lines), warnings=warnings)


def cmd_auth_status(args: argparse.Namespace) -> Result:
    store = build_store()
    creds = store.load()
    data = {
        "config_dir": str(store.config_dir),
        "config_file": str(store.config_file),
        "config_exists": store.exists(),
        "credentials": creds.masked(),
        "csrf_ready": creds.has_csrf,
        "permissions": store.check_permissions(),
    }
    text = "\n".join(
        [
            f"配置目录: {store.config_dir}",
            f"配置文件: {store.config_file}（{'存在' if store.exists() else '不存在'}）",
            _credentials_text(creds),
            f"写操作就绪 (SESSDATA + bili_jct): {'是' if creds.has_csrf else '否'}",
        ]
    )
    return Result(data=data, text=text, warnings=list(creds.warnings))


def cmd_auth_set(args: argparse.Namespace) -> Result:
    store = build_store()
    values: dict[str, str] = {}
    warnings: list[str] = []
    if args.cookie_stdin:
        values.update(parse_cookie_string(sys.stdin.read()))
    if args.cookie:
        values.update(parse_cookie_string(args.cookie))
    for name in ("sessdata", "bili_jct", "dedeuserid", "buvid3", "buvid4"):
        raw = getattr(args, name, None)
        if raw:
            values[name] = str(raw).strip()
    if not values:
        raise InvalidArgumentError(
            "未提供任何 Cookie 字段：请使用 --sessdata、--bili-jct、--cookie 或 --cookie-stdin。"
        )
    path = store.save(values)
    if args.cookie or args.sessdata or getattr(args, "bili_jct", None):
        warnings.append(
            "命令行参数会留在 shell 历史里，建议改用 --cookie-stdin 或环境变量 BILI_CLI_SESSDATA。"
        )
    creds = store.load()
    data = {"saved": True, "path": str(path), "credentials": creds.masked()}
    text = f"已写入 {path}\n{_credentials_text(creds)}"
    return Result(data=data, text=text, warnings=warnings + list(creds.warnings))


def cmd_auth_clear(args: argparse.Namespace) -> Result:
    store = build_store()
    removed = store.clear()
    data = {"removed": removed, "path": str(store.config_file)}
    text = f"已删除 {store.config_file}" if removed else f"配置文件不存在：{store.config_file}"
    return Result(data=data, text=text)


def cmd_auth_guide(args: argparse.Namespace) -> Result:
    data = {
        "steps": list(AUTH_GUIDE_STEPS),
        "notes": list(AUTH_GUIDE_NOTES),
        "env": {"BILI_CLI_SESSDATA": "仅 SESSDATA", "BILI_CLI_COOKIE": "完整 Cookie 字符串"},
        "commands": {
            "login": "bili-cli auth login",
            "set": "bili-cli auth set --cookie-stdin",
            "status": "bili-cli auth status",
            "clear": "bili-cli auth clear",
        },
    }
    text = "\n".join(
        ["获取 SESSDATA / bili_jct 的步骤：", *[f"  {i}. {s}" for i, s in enumerate(AUTH_GUIDE_STEPS, 1)], "", "说明："]
        + [f"  - {note}" for note in AUTH_GUIDE_NOTES]
    )
    return Result(data=data, text=text)


def cmd_auth_login(args: argparse.Namespace) -> Result:
    use_json = bool(getattr(args, "json", False))
    stream = sys.stderr if use_json else sys.stdout
    store = build_store()
    client = qr_login.QrLoginClient()
    session = client.generate()
    qr_text = qr_login.render_terminal_qr(session.url)

    print("请使用 B 站 App 扫描下方二维码登录：", file=stream)
    print(qr_text, file=stream)

    warnings: list[str] = []
    page: Path | None = None
    columns = qr_login.terminal_columns()
    if args.open or not qr_login.qr_fits(qr_text, columns):
        if not args.open:
            warnings.append(f"终端宽度不足（{columns} 列），已改为在浏览器中打开二维码页面。")
        page = qr_login.write_login_page(session.url)
        try:
            webbrowser.open(page.as_uri())
        except Exception as exc:
            warnings.append(f"无法自动打开浏览器（{exc}），请直接扫描终端二维码。")

    def announce(code: int) -> None:
        hint = qr_login.STATUS_HINTS.get(code)
        if hint:
            print(hint, file=stream)

    try:
        if args.no_poll:
            return Result(
                data={"qrcode_key": session.qrcode_key, "qr_url": session.url, "polled": False},
                text="已生成二维码（--no-poll）：未等待扫码，未写入任何配置。",
                warnings=warnings,
            )
        cookies = qr_login.wait_for_login(
            client, session, timeout=args.timeout, on_status=announce
        )
    finally:
        if page is not None:
            page.unlink(missing_ok=True)

    path = store.save(cookies)
    nav = qr_login.verify_login(cookies)
    creds = store.load()
    mid = nav["mid"]
    data = {
        "logged_in": True,
        "uname": nav["uname"],
        "mid": mid,
        "mid_masked": mask_secret(str(mid)) if mid else "",
        "level": nav["level"],
        "config_path": str(path),
        "credentials": creds.masked(),
    }
    text = "\n".join(
        [
            f"登录成功：{nav['uname']}（UID {data['mid_masked'] or '未知'}）",
            f"已写入 {path}",
        ]
    )
    return Result(data=data, text=text, warnings=warnings + list(creds.warnings))


def cmd_search(args: argparse.Namespace) -> Result:
    keyword = (args.keyword or "").strip()
    if not keyword:
        raise InvalidArgumentError("搜索关键词不能为空。")
    search_type = SEARCH_TYPES.get(args.type)
    if search_type is None:
        raise InvalidArgumentError(f"未支持的搜索类型：{args.type!r}。")
    limit = _limit(args.limit, maximum=50, name="--limit")
    page = _page(args.page)
    client = build_client(args)
    payload = client.search(
        keyword,
        search_type=search_type,
        page=page,
        page_size=limit,
        order=args.order,
    )
    parsed = parse_search(payload, search_type, limit=limit)
    data = {
        "query": {
            "keyword": keyword,
            "type": search_type,
            "page": page,
            "limit": limit,
            "order": args.order,
        },
        **parsed,
    }
    items = parsed["items"]
    if not items:
        text = "未找到结果。"
    elif search_type == "video":
        text = f"共 {parsed['total']} 条结果，第 {page} 页\n{_video_table(items)}"
    elif search_type == "bili_user":
        rows = [
            [
                str(item["mid"]),
                item["name"],
                format_count(item["fans"]),
                f"Lv{item['level']}",
                item["sign"],
            ]
            for item in items
        ]
        text = f"共 {parsed['total']} 条结果，第 {page} 页\n" + _table(
            ["MID", "用户名", "粉丝", "等级", "签名"], rows, max_widths=[12, 20, 10, 6, 40]
        )
    else:
        rows = [
            [
                str(item["season_id"]),
                item["title"],
                item["areas"],
                item["index_show"],
                item["org_title"],
            ]
            for item in items
        ]
        text = f"共 {parsed['total']} 条结果，第 {page} 页\n" + _table(
            ["季 ID", "标题", "地区", "更新", "原名"], rows, max_widths=[10, 34, 10, 12, 30]
        )
    return Result(data=data, text=text, warnings=list(client.warnings))


def cmd_video(args: argparse.Namespace) -> Result:
    bvid, aid = _parse_video_target(args.target)
    client = build_client(args)
    payload = client.view(bvid=bvid, aid=aid)
    video = parse_video(payload)
    warnings = list(client.warnings)
    data: dict[str, Any] = {"video": video}
    text_parts = [_video_text(video)]

    if args.comments:
        count = _limit(args.comments, maximum=20, name="--comments")
        oid = video["aid"] or aid or 0
        try:
            reply_payload = client.reply(oid, page=_page(args.page), page_size=count)
            comments = parse_replies(reply_payload, limit=count)
        except BiliCLIError as exc:
            warnings.append(f"评论区获取失败（{exc.code}）：{exc}")
        else:
            data["comments"] = comments
            rows = [
                [
                    item["uname"],
                    f"Lv{item['level']}",
                    format_count(item["like"]),
                    item["ctime_text"],
                    item["message"],
                ]
                for item in comments["items"]
            ]
            text_parts.append(
                f"评论（共 {comments['count']} 条，显示 {len(rows)} 条）\n"
                + _table(["用户", "等级", "点赞", "时间", "内容"], rows, max_widths=[16, 6, 10, 18, 50])
            )

    if args.subtitles:
        try:
            player_payload = client.player(bvid=video["bvid"], cid=video["cid"])
            subtitles = parse_subtitles(player_payload)
        except BiliCLIError as exc:
            warnings.append(f"字幕信息获取失败（{exc.code}）：{exc}")
        else:
            data["subtitles"] = subtitles
            if subtitles["items"]:
                rows = [[item["lan"], item["lan_doc"], item["url"]] for item in subtitles["items"]]
                text_parts.append("字幕\n" + _table(["语言", "名称", "地址"], rows, max_widths=[10, 16, 60]))
            elif subtitles["need_login"]:
                warnings.append("该视频字幕需要登录后才能获取。")
                text_parts.append("字幕: 需要登录")
            else:
                text_parts.append("字幕: 无")

    return Result(data=data, text="\n\n".join(text_parts), warnings=warnings)


def _fetch_profile(client: BiliClient, mid: int) -> tuple[dict[str, Any], str]:
    try:
        return client.space_acc_info_wbi(mid), "wbi"
    except RiskControlError:
        return client.space_acc_info(mid), "fallback"


def cmd_user(args: argparse.Namespace) -> Result:
    mid = _parse_mid(args.mid)
    limit = _limit(args.limit, maximum=50, name="--limit")
    page = _page(args.page)
    client = build_client(args)
    warnings = list(client.warnings)
    profile_payload, source = _fetch_profile(client, mid)
    profile = parse_user_profile(profile_payload)
    videos: list[dict[str, Any]] = []
    try:
        arc_payload = client.space_arc_search(mid, page=page, page_size=limit, order=args.order)
        videos = parse_user_videos(arc_payload, limit=limit)["items"]
    except RiskControlError as exc:
        warnings.append(
            "空间投稿列表在未登录状态下可能触发 -412 风控，配置 SESSDATA 后可稳定拉取。"
            f"（接口返回：{exc}）"
        )
    except BiliCLIError as exc:
        warnings.append(f"空间投稿列表获取失败（{exc.code}）：{exc}")
    data = {
        "user": profile,
        "profile_source": source,
        "page": page,
        "limit": limit,
        "videos": videos,
    }
    lines = [
        f"{profile['name']} (mid {profile['mid']})  Lv{profile['level']}  {profile['sex'] or '-'}",
        f"空间: {profile['url']}",
    ]
    if profile["sign"]:
        lines.append(f"签名: {profile['sign']}")
    counters = []
    if profile["fans"] is not None:
        counters.append(f"粉丝 {format_count(profile['fans'])}")
    if profile["attention"] is not None:
        counters.append(f"关注 {format_count(profile['attention'])}")
    if profile["archive_count"] is not None:
        counters.append(f"投稿 {format_count(profile['archive_count'])}")
    if counters:
        lines.append("  ".join(counters))
    lines.append(f"投稿列表（{len(videos)} 条）")
    if videos:
        lines.append(_video_table(videos))
    return Result(data=data, text="\n".join(lines), warnings=warnings)


def cmd_feed(args: argparse.Namespace) -> Result:
    limit = _limit(args.limit, maximum=50, name="--limit")
    page = _page(args.page)
    client = build_client(args)
    _require_login(client, "动态流")
    payload = client.feed(page=page)
    parsed = parse_feed(payload, limit=limit)
    data = {"page": page, "limit": limit, **parsed}
    items = parsed["items"]
    if not items:
        text = "动态流为空。"
    else:
        rows = []
        for item in items:
            archive = item.get("archive") or {}
            summary = item["text"] or archive.get("title") or ""
            rows.append(
                [
                    item["author"]["name"],
                    item["pub_time"],
                    archive.get("bvid") or item["type"],
                    summary,
                ]
            )
        text = _table(["用户", "时间", "视频/类型", "内容"], rows, max_widths=[16, 18, 16, 50])
    return Result(data=data, text=text, warnings=list(client.warnings))


def cmd_favorites(args: argparse.Namespace) -> Result:
    limit = _limit(args.limit, maximum=20, name="--limit")
    page = _page(args.page)
    client = build_client(args)
    _require_login(client, "收藏夹")
    if args.media_id:
        media_id = _positive_int(args.media_id, "收藏夹 ID")
        payload = client.fav_resources(media_id, page=page, page_size=limit)
        parsed = parse_favorite_resources(payload, limit=limit)
        data: dict[str, Any] = {"media_id": media_id, "page": page, **parsed}
        items = parsed["items"]
        text = (
            f"收藏夹 {parsed['folder']['title'] if parsed['folder'] else media_id}"
            f"（共 {parsed['total']} 条）\n" + (_video_table(items) if items else "收藏夹为空。")
        )
    else:
        nav = parse_nav(client.nav())
        mid = nav["mid"]
        if not mid:
            raise AuthRequiredError("无法从登录态获取用户 ID，请检查 SESSDATA 是否有效。")
        payload = client.fav_folders(mid)
        parsed = parse_favorite_folders(payload)
        data = {"mid": mid, **parsed}
        rows = [
            [
                str(item["id"]),
                item["title"],
                str(item["media_count"]),
                item["ctime_text"],
                item["url"],
            ]
            for item in parsed["items"]
        ]
        if rows:
            text = f"共 {parsed['count']} 个收藏夹\n" + _table(
                ["ID", "标题", "数量", "创建时间", "地址"], rows, max_widths=[12, 30, 8, 18, 50]
            )
        else:
            text = "没有收藏夹。"
    return Result(data=data, text=text, warnings=list(client.warnings))


def cmd_watch_later(args: argparse.Namespace) -> Result:
    limit = _limit(args.limit, maximum=50, name="--limit")
    client = build_client(args)
    _require_login(client, "稍后再看")
    payload = client.watch_later()
    parsed = parse_watch_later(payload, limit=limit)
    data = {"limit": limit, **parsed}
    items = parsed["items"]
    text = (
        f"稍后再看（共 {parsed['count']} 条）\n" + (_video_table(items) if items else "列表为空。")
    )
    return Result(data=data, text=text, warnings=list(client.warnings))


def cmd_popular(args: argparse.Namespace) -> Result:
    limit = _limit(args.limit, maximum=20, name="--limit")
    page = _page(args.page)
    client = build_client(args)
    payload = client.popular(page=page, page_size=limit)
    parsed = parse_popular(payload, limit=limit)
    data = {"page": page, "limit": limit, **parsed}
    items = parsed["items"]
    text = f"综合热门 第 {page} 页\n" + (_video_table(items) if items else "没有数据。")
    return Result(data=data, text=text, warnings=list(client.warnings))


# --------------------------------------------------------------- write commands


def cmd_watchlater_add(args: argparse.Namespace) -> Result:
    bvid, aid = resolve_video_ids(args.target)
    return _execute_write(
        args,
        action="watchlater.add",
        action_label="加入稍后再看",
        path=PATH_TOVIEW_ADD,
        form_params={"bvid": bvid},
        target={"bvid": bvid, "aid": aid},
        sender=lambda client: client.watch_later_add(bvid=bvid),
        summary_text=f"加入稍后再看 {bvid} (av{aid})",
    )


def cmd_watchlater_remove(args: argparse.Namespace) -> Result:
    bvid, aid = resolve_video_ids(args.target)
    return _execute_write(
        args,
        action="watchlater.remove",
        action_label="移出稍后再看",
        path=PATH_TOVIEW_DEL,
        form_params={"aid": aid},
        target={"bvid": bvid, "aid": aid},
        sender=lambda client: client.watch_later_remove(aid),
        summary_text=f"移出稍后再看 {bvid} (av{aid})",
    )


def cmd_favorite_add(args: argparse.Namespace) -> Result:
    bvid, aid = resolve_video_ids(args.target)
    if args.folder is None or str(args.folder).strip() == "":
        raise InvalidArgumentError(
            "必须通过 --folder 指定收藏夹 ID（可先执行 `bili-cli favorite folders` 查看）。"
        )
    folder_id = _positive_int(args.folder, "收藏夹 ID")
    return _execute_write(
        args,
        action="favorite.add",
        action_label="收藏视频",
        path=PATH_FAV_DEAL,
        form_params={
            "rid": aid,
            "type": 2,
            "add_media_ids": str(folder_id),
            "del_media_ids": "",
            "platform": "web",
        },
        target={"bvid": bvid, "aid": aid, "folder_id": folder_id},
        sender=lambda client: client.fav_deal(aid, add_media_ids=[folder_id]),
        summary_text=f"收藏视频 {bvid} (av{aid}) 到收藏夹 {folder_id}",
    )


def cmd_favorite_remove(args: argparse.Namespace) -> Result:
    bvid, aid = resolve_video_ids(args.target)
    if args.folder is None or str(args.folder).strip() == "":
        raise InvalidArgumentError(
            "必须通过 --folder 指定收藏夹 ID（可先执行 `bili-cli favorite folders` 查看）。"
        )
    folder_id = _positive_int(args.folder, "收藏夹 ID")
    return _execute_write(
        args,
        action="favorite.remove",
        action_label="取消收藏视频",
        path=PATH_FAV_DEAL,
        form_params={
            "rid": aid,
            "type": 2,
            "add_media_ids": "",
            "del_media_ids": str(folder_id),
            "platform": "web",
        },
        target={"bvid": bvid, "aid": aid, "folder_id": folder_id},
        sender=lambda client: client.fav_deal(aid, del_media_ids=[folder_id]),
        summary_text=f"从收藏夹 {folder_id} 移除视频 {bvid} (av{aid})",
    )


def cmd_like(args: argparse.Namespace) -> Result:
    bvid, aid = resolve_video_ids(args.target)
    undo = bool(args.undo)
    action = "like.undo" if undo else "like"
    label = "取消点赞" if undo else "点赞视频"
    return _execute_write(
        args,
        action=action,
        action_label=label,
        path=PATH_ARCHIVE_LIKE,
        form_params={"bvid": bvid, "like": 2 if undo else 1},
        target={"bvid": bvid, "aid": aid, "undo": undo},
        sender=lambda client: client.like_video(bvid=bvid, undo=undo),
        summary_text=f"{label} {bvid} (av{aid})",
    )


def cmd_coin(args: argparse.Namespace) -> Result:
    bvid, aid = resolve_video_ids(args.target)
    num = args.num
    if num not in (1, 2):
        raise InvalidArgumentError(f"--num 仅支持 1 或 2（当前 {num}）。")
    also_like = bool(args.also_like)
    return _execute_write(
        args,
        action="coin",
        action_label="投币",
        path=PATH_COIN_ADD,
        form_params={
            "bvid": bvid,
            "multiply": num,
            "select_like": 1 if also_like else 0,
            "cross_domain": "true",
        },
        target={"bvid": bvid, "aid": aid, "num": num, "also_like": also_like},
        sender=lambda client: client.coin_video(bvid=bvid, multiply=num, select_like=also_like),
        summary_text=f"向 {bvid} (av{aid}) 投 {num} 枚硬币" + ("并同时点赞" if also_like else ""),
    )


def cmd_follow(args: argparse.Namespace) -> Result:
    mid = _parse_mid(args.mid)
    return _execute_write(
        args,
        action="follow",
        action_label="关注用户",
        path=PATH_RELATION_MODIFY,
        form_params={"fid": mid, "act": 1, "re_src": 11},
        target={"mid": mid, "act": 1},
        sender=lambda client: client.modify_relation(mid, act=1),
        summary_text=f"关注用户 mid {mid}",
    )


def cmd_unfollow(args: argparse.Namespace) -> Result:
    mid = _parse_mid(args.mid)
    return _execute_write(
        args,
        action="unfollow",
        action_label="取消关注用户",
        path=PATH_RELATION_MODIFY,
        form_params={"fid": mid, "act": 2, "re_src": 11},
        target={"mid": mid, "act": 2},
        sender=lambda client: client.modify_relation(mid, act=2),
        summary_text=f"取消关注用户 mid {mid}",
    )


def cmd_comment_post(args: argparse.Namespace) -> Result:
    bvid, aid = resolve_video_ids(args.target)
    text = (args.text or "").strip()
    if not text:
        raise InvalidArgumentError("必须通过 --text 提供非空评论内容。")
    if len(text) > COMMENT_MAX_LENGTH:
        raise InvalidArgumentError(
            f"评论内容过长（当前 {len(text)} 字，上限 {COMMENT_MAX_LENGTH} 字）。"
        )
    return _execute_write(
        args,
        action="comment.post",
        action_label="发表视频评论",
        path=PATH_REPLY_ADD,
        form_params={"oid": aid, "type": 1, "message": text, "plat": 1},
        target={"bvid": bvid, "aid": aid, "text_length": len(text)},
        sender=lambda client: client.post_comment(aid, text),
        summary_text=f"在 {bvid} (av{aid}) 发表评论（{len(text)} 字）",
    )


# ----------------------------------------------------------------------- parser


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser; `--json` works before and after the subcommand."""
    json_parent = argparse.ArgumentParser(add_help=False)
    json_parent.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="输出 JSON（可放在子命令前后）",
    )

    write_parent = argparse.ArgumentParser(add_help=False)
    write_parent.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="仅预览请求目标与参数，不发出真实写请求",
    )
    write_parent.add_argument(
        "--yes",
        "-y",
        action="store_true",
        default=False,
        help="显式确认执行真实写入",
    )

    parser = argparse.ArgumentParser(
        prog="bili-cli",
        description="B 站命令行工具：支持只读查询、扫码登录与带护栏的 CSRF 写操作。",
    )
    parser.add_argument("--json", action="store_true", default=False, help="输出 JSON")
    parser.add_argument(
        "--timeout", type=float, default=DEFAULT_TIMEOUT, help=f"单次请求超时秒数（默认 {DEFAULT_TIMEOUT}）"
    )
    parser.add_argument("--version", action="version", version=f"bili-cli {__version__}")
    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND")

    doctor = subparsers.add_parser("doctor", parents=[json_parent], help="环境、权限与连通性自检")
    doctor.set_defaults(handler=cmd_doctor)

    auth = subparsers.add_parser("auth", parents=[json_parent], help="登录 Cookie 管理")
    auth_sub = auth.add_subparsers(dest="subcommand", metavar="ACTION")
    auth_login = auth_sub.add_parser("login", parents=[json_parent], help="扫码登录（推荐）")
    auth_login.add_argument("--open", action="store_true", help="在浏览器中打开二维码页面")
    auth_login.add_argument(
        "--timeout",
        type=float,
        default=qr_login.DEFAULT_LOGIN_TIMEOUT,
        help=f"等待扫码的总超时秒数（默认 {qr_login.DEFAULT_LOGIN_TIMEOUT:g}）",
    )
    auth_login.add_argument("--no-poll", action="store_true", help="只生成二维码，不等待扫码")
    auth_login.set_defaults(handler=cmd_auth_login)
    auth_status = auth_sub.add_parser("status", parents=[json_parent], help="查看当前配置（脱敏）")
    auth_status.set_defaults(handler=cmd_auth_status)
    auth_set = auth_sub.add_parser("set", parents=[json_parent], help="写入 Cookie")
    auth_set.add_argument("--sessdata", help="SESSDATA 的值")
    auth_set.add_argument("--bili-jct", help="bili_jct 的值")
    auth_set.add_argument("--dedeuserid", help="DedeUserID 的值")
    auth_set.add_argument("--buvid3", help="buvid3 的值")
    auth_set.add_argument("--buvid4", help="buvid4 的值")
    auth_set.add_argument("--cookie", help="完整 Cookie 字符串")
    auth_set.add_argument("--cookie-stdin", action="store_true", help="从标准输入读取 Cookie 字符串")
    auth_set.set_defaults(handler=cmd_auth_set)
    auth_clear = auth_sub.add_parser("clear", parents=[json_parent], help="删除本地配置")
    auth_clear.set_defaults(handler=cmd_auth_clear)
    auth_guide = auth_sub.add_parser("guide", parents=[json_parent], help="如何获取 SESSDATA / bili_jct")
    auth_guide.set_defaults(handler=cmd_auth_guide)

    search = subparsers.add_parser("search", parents=[json_parent], help="搜索视频 / 用户 / 番剧")
    search.add_argument("keyword", help="搜索关键词")
    search.add_argument(
        "--type",
        default="video",
        choices=sorted(SEARCH_TYPES),
        help="搜索类型（默认 video）",
    )
    search.add_argument("--limit", type=int, default=10, help="每页条数，1-50（默认 10）")
    search.add_argument("--page", type=int, default=1, help="页码（默认 1）")
    search.add_argument("--order", help="排序，如 click / pubdate / totalrank")
    search.set_defaults(handler=cmd_search)

    video = subparsers.add_parser("video", parents=[json_parent], help="视频详情、评论与字幕")
    video.add_argument("target", help="BV 号或 av 号")
    video.add_argument("--comments", type=int, default=0, help="拉取评论条数，1-20（默认 0 不拉取）")
    video.add_argument("--subtitles", action="store_true", help="附带字幕信息")
    video.add_argument("--page", type=int, default=1, help="评论页码（默认 1）")
    video.set_defaults(handler=cmd_video)

    user = subparsers.add_parser("user", parents=[json_parent], help="UP 主档案与投稿")
    user.add_argument("mid", help="用户 mid")
    user.add_argument("--limit", type=int, default=10, help="投稿条数，1-50（默认 10）")
    user.add_argument("--page", type=int, default=1, help="投稿页码（默认 1）")
    user.add_argument("--order", default="pubdate", help="投稿排序（默认 pubdate）")
    user.set_defaults(handler=cmd_user)

    feed = subparsers.add_parser("feed", parents=[json_parent], help="关注动态流（需登录）")
    feed.add_argument("--limit", type=int, default=20, help="显示条数，1-50（默认 20）")
    feed.add_argument("--page", type=int, default=1, help="页码（默认 1）")
    feed.set_defaults(handler=cmd_feed)

    favorites = subparsers.add_parser("favorites", parents=[json_parent], help="收藏夹只读查看（需登录）")
    favorites.add_argument("--media-id", help="收藏夹 ID；省略则列出自己的收藏夹")
    favorites.add_argument("--limit", type=int, default=20, help="每页条数，1-20（默认 20）")
    favorites.add_argument("--page", type=int, default=1, help="页码（默认 1）")
    favorites.set_defaults(handler=cmd_favorites)

    watch_later = subparsers.add_parser("watch-later", parents=[json_parent], help="稍后再看列表（需登录）")
    watch_later.add_argument("--limit", type=int, default=20, help="显示条数，1-50（默认 20）")
    watch_later.set_defaults(handler=cmd_watch_later)

    popular = subparsers.add_parser("popular", parents=[json_parent], help="综合热门")
    popular.add_argument("--limit", type=int, default=20, help="每页条数，1-20（默认 20）")
    popular.add_argument("--page", type=int, default=1, help="页码（默认 1）")
    popular.set_defaults(handler=cmd_popular)

    # ---- Guarded write commands (v0.3.0) ----

    watchlater = subparsers.add_parser("watchlater", parents=[json_parent], help="稍后再看增删与列表（写操作需 --yes）")
    wl_sub = watchlater.add_subparsers(dest="subcommand", metavar="ACTION")
    wl_list = wl_sub.add_parser("list", parents=[json_parent], help="查看稍后再看列表（需登录）")
    wl_list.add_argument("--limit", type=int, default=20, help="显示条数，1-50（默认 20）")
    wl_list.set_defaults(handler=cmd_watch_later)
    wl_add = wl_sub.add_parser("add", parents=[json_parent, write_parent], help="添加视频到稍后再看")
    wl_add.add_argument("target", help="BV 号或 av 号")
    wl_add.set_defaults(handler=cmd_watchlater_add)
    wl_remove = wl_sub.add_parser("remove", parents=[json_parent, write_parent], help="从稍后再看移除视频")
    wl_remove.add_argument("target", help="BV 号或 av 号")
    wl_remove.set_defaults(handler=cmd_watchlater_remove)

    favorite = subparsers.add_parser("favorite", parents=[json_parent], help="收藏夹列表与增删收藏（写操作需 --yes）")
    fav_sub = favorite.add_subparsers(dest="subcommand", metavar="ACTION")
    fav_folders = fav_sub.add_parser(
        "folders",
        aliases=["list"],
        parents=[json_parent],
        help="列出收藏夹（传 --media-id 可查看夹内视频）",
    )
    fav_folders.add_argument("--media-id", help="收藏夹 ID；省略则列出自己的收藏夹")
    fav_folders.add_argument("--limit", type=int, default=20, help="每页条数，1-20（默认 20）")
    fav_folders.add_argument("--page", type=int, default=1, help="页码（默认 1）")
    fav_folders.set_defaults(handler=cmd_favorites)
    fav_add = fav_sub.add_parser("add", parents=[json_parent, write_parent], help="收藏视频到指定收藏夹")
    fav_add.add_argument("target", help="BV 号或 av 号")
    fav_add.add_argument("--folder", help="目标收藏夹 ID")
    fav_add.set_defaults(handler=cmd_favorite_add)
    fav_remove = fav_sub.add_parser("remove", parents=[json_parent, write_parent], help="从指定收藏夹取消收藏")
    fav_remove.add_argument("target", help="BV 号或 av 号")
    fav_remove.add_argument("--folder", help="目标收藏夹 ID")
    fav_remove.set_defaults(handler=cmd_favorite_remove)

    like = subparsers.add_parser("like", parents=[json_parent, write_parent], help="点赞或取消点赞视频")
    like.add_argument("target", help="BV 号或 av 号")
    like.add_argument("--undo", action="store_true", help="取消点赞")
    like.set_defaults(handler=cmd_like)

    coin = subparsers.add_parser("coin", parents=[json_parent, write_parent], help="给视频投币（1 或 2 枚）")
    coin.add_argument("target", help="BV 号或 av 号")
    coin.add_argument("--num", type=int, default=1, help="投币数量：1 或 2（默认 1）")
    coin.add_argument("--also-like", action="store_true", help="投币同时点赞")
    coin.set_defaults(handler=cmd_coin)

    follow = subparsers.add_parser("follow", parents=[json_parent, write_parent], help="关注 UP 主")
    follow.add_argument("mid", help="目标用户 mid")
    follow.set_defaults(handler=cmd_follow)

    unfollow = subparsers.add_parser("unfollow", parents=[json_parent, write_parent], help="取消关注 UP 主")
    unfollow.add_argument("mid", help="目标用户 mid")
    unfollow.set_defaults(handler=cmd_unfollow)

    comment = subparsers.add_parser("comment", parents=[json_parent], help="视频评论（温和节流，写操作需 --yes）")
    comment_sub = comment.add_subparsers(dest="subcommand", metavar="ACTION")
    comment_post = comment_sub.add_parser("post", parents=[json_parent, write_parent], help="在视频下发表评论")
    comment_post.add_argument("target", help="BV 号或 av 号")
    comment_post.add_argument("--text", help="评论正文内容")
    comment_post.set_defaults(handler=cmd_comment_post)

    return parser


# ------------------------------------------------------------------------- main


def _emit_error(code: str, message: str, use_json: bool) -> int:
    if use_json:
        print(
            json.dumps(
                {"ok": False, "error": {"code": code, "message": message}},
                ensure_ascii=False,
                indent=2,
            )
        )
    print(f"错误[{code}]: {message}", file=sys.stderr)
    return EXIT_CODES.get(code, EXIT_ERROR)


def main(argv: list[str] | None = None) -> int:
    """Entry point; returns the process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    use_json = bool(getattr(args, "json", False))
    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help(sys.stderr)
        return EXIT_INVALID_ARGUMENT

    command = getattr(args, "command", "") or ""
    action = getattr(args, "subcommand", None)
    label = f"{command} {action}" if action else command

    try:
        result = handler(args)
    except BiliCLIError as exc:
        return _emit_error(exc.code, str(exc), use_json)
    except KeyboardInterrupt:
        print("已中断。", file=sys.stderr)
        return 130

    for warning in result.warnings:
        print(f"警告: {warning}", file=sys.stderr)
    if use_json:
        payload = {
            "ok": True,
            "command": label,
            "data": result.data,
            "warnings": list(result.warnings),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif result.text:
        print(result.text)
    return EXIT_OK
