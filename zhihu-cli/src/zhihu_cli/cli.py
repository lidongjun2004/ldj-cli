"""Command-line interface: read and guarded write Zhihu access for humans and agents.

Human output is plain text tables; `--json` prints one JSON object:

    {"ok": true,  "command": "hot", "data": {...}}
    {"ok": false, "command": "feed", "error": {"code": "AUTH_REQUIRED", ...}}

Every write command requires `--dry-run` (preview without side effects) or
explicit `--yes` (real execution subject to local rate limiting).

Failures always exit non-zero (`3` auth, `4` risk control / rate limit, `2` usage, `1` other).
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from dataclasses import dataclass
from typing import Any, NoReturn

from zhihu_cli import __version__, browser_login, browser_write
from zhihu_cli.client import (
    ALLOWED_METHODS,
    ZhihuClient,
    build_collect_add_request,
    build_collect_remove_request,
    build_follow_request,
    build_thank_request,
    build_vote_request,
)
from zhihu_cli.config import KNOWN_COOKIE_KEYS, ConfigStore, parse_cookie_string
from zhihu_cli.errors import (
    AuthRequiredError,
    ConfigError,
    ConfirmationRequiredError,
    InvalidArgumentError,
    ZhihuCLIError,
)
from zhihu_cli.formatting import render_table
from zhihu_cli.parsers import (
    COLLECT_CONTENT_TYPES,
    COMMENT_TARGET_TYPES,
    extract_collect_target,
    extract_comment_target,
    extract_id,
    extract_url_token,
    parse_answer,
    parse_answers,
    parse_article,
    parse_collection,
    parse_collection_items,
    parse_collections,
    parse_feed,
    parse_hot,
    parse_question,
    parse_search,
)
from zhihu_cli.ratelimit import WriteRateLimiter

SEARCH_TYPES = ("general", "answer", "article", "question")
SORT_CHOICES = ("default", "updated")
MAX_LIMIT = 100
ENV_DEBUG = "ZHIHU_CLI_DEBUG"

AUTH_GUIDE_STEPS = [
    "0. 最简单：执行 zhihu-cli auth login，浏览器弹出后扫码或一键登录，Cookie（含 _xsrf）自动写入。",
    "1. 在浏览器登录 https://www.zhihu.com 。",
    "2. 打开开发者工具的 Network 面板，刷新页面，点开任意一个返回 JSON 的 api 请求。",
    "3. 在 Request Headers 里复制整段 Cookie（至少含 z_c0，写操作还需 _xsrf，建议同时含 d_c0）。",
    "4. 写入：printf '%s' '<粘贴的 Cookie>' | zhihu-cli auth set",
    "   或只写关键值：zhihu-cli auth set --z-c0 <z_c0 值> --d-c0 <d_c0 值> --cookie-extra '_xsrf=<值>'",
    "5. 用 zhihu-cli auth status 确认；凭证保存在配置目录的 config.json（文件 0600、目录 0700）。",
]
AUTH_GUIDE_ENV = {
    "ZHIHU_CLI_Z_C0": "z_c0 的值",
    "ZHIHU_CLI_D_C0": "d_c0 的值",
    "ZHIHU_CLI_XSRF": "_xsrf / x-xsrftoken 的值（轻量写操作需要）",
    "ZHIHU_CLI_COOKIE": "整段 Cookie 字符串",
    "ZHIHU_CLI_CONFIG_DIR": "自定义配置目录",
    "ZHIHU_CLI_BROWSER": "auth login / CDP 写操作使用的浏览器可执行文件",
    "ZHIHU_CLI_TIMEOUT": "单次请求超时秒数（默认 15）",
    "ZHIHU_CLI_MIN_WRITE_INTERVAL": "覆盖本地写操作最小间隔秒数（默认轻量 3s / 内容 30s）",
    "ZHIHU_CLI_USER_AGENT": "自定义 User-Agent",
}


@dataclass(slots=True)
class CommandResult:
    """One command outcome: JSON payload plus its human rendering."""

    command: str
    data: dict[str, Any]
    text: str
    exit_code: int = 0


class _Parser(argparse.ArgumentParser):
    """Argument parser that reports usage errors as JSON in `--json` mode."""

    json_mode = False

    def error(self, message: str) -> NoReturn:
        if type(self).json_mode:
            payload = {
                "ok": False,
                "command": None,
                "error": {"code": "INVALID_ARGUMENT", "message": message},
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            raise SystemExit(2)
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: {message}\n")


def _add_json(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="输出 JSON（放在子命令前后均可）",
    )


def _add_paging(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--limit", type=int, default=20, help=f"返回条数，1-{MAX_LIMIT}（默认 20）")
    parser.add_argument("--offset", type=int, default=0, help="分页偏移（默认 0）")


def _add_write_guard(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅预览将要执行的写操作，不发任何请求且不启动浏览器",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="显式确认执行真实写操作（默认拒绝直接写入）",
    )


def _add_cdp_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--cdp-url",
        help="连接已运行的本机调试端口（仅限 ws://127.0.0.1:<port>/... 或 http://127.0.0.1:<port>）",
    )
    parser.add_argument(
        "--browser",
        help="浏览器可执行文件路径（默认自动检测 Chrome/Edge/Brave/Chromium）",
    )
    parser.add_argument(
        "--profile-dir",
        help="独立浏览器用户目录（默认复用配置目录下的 browser-profile）",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=browser_write.DEFAULT_WRITE_TIMEOUT,
        help=f"CDP 写操作超时秒数（默认 {browser_write.DEFAULT_WRITE_TIMEOUT:g}）",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="无头模式启动受控浏览器（默认可见窗口，风控更低）",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="zhihu-cli",
        description="知乎命令行工具：只读检索 + 分级控频写操作（Cookie/XSRF 轻量写 + 本机 CDP 内容写）。",
    )
    parser.add_argument("--json", action="store_true", default=False, help="输出 JSON")
    parser.add_argument("--version", action="version", version=f"zhihu-cli {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="<command>", required=True)

    # --- diagnostics & auth ------------------------------------------------

    doctor = sub.add_parser("doctor", help="检查配置、权限、写护栏与网络连通性")
    doctor.add_argument("--offline", action="store_true", help="跳过网络探测")
    _add_json(doctor)
    doctor.set_defaults(handler=_cmd_doctor, label="doctor")

    auth = sub.add_parser("auth", help="管理本地登录 Cookie")
    auth_sub = auth.add_subparsers(dest="auth_command", metavar="<action>", required=True)

    auth_login = auth_sub.add_parser("login", help="弹出浏览器窗口扫码登录，自动写入 Cookie")
    auth_login.add_argument("--browser", help="浏览器可执行文件路径（默认自动检测 Chrome/Edge/Brave/Chromium）")
    auth_login.add_argument(
        "--timeout",
        type=float,
        default=browser_login.DEFAULT_TIMEOUT,
        help=f"等待登录的秒数（默认 {browser_login.DEFAULT_TIMEOUT:g}）",
    )
    auth_login.add_argument("--profile-dir", help="独立浏览器用户目录（默认配置目录下的 browser-profile）")
    auth_login.add_argument("--no-verify", action="store_true", help="写入后不校验登录态")
    _add_json(auth_login)
    auth_login.set_defaults(handler=_cmd_auth_login, label="auth login")

    auth_status = auth_sub.add_parser("status", help="查看凭证状态（只显示长度，不显示明文）")
    _add_json(auth_status)
    auth_status.set_defaults(handler=_cmd_auth_status, label="auth status")

    auth_set = auth_sub.add_parser("set", help="写入登录 Cookie")
    auth_set.add_argument("--z-c0", help="z_c0 的值")
    auth_set.add_argument("--d-c0", help="d_c0 的值")
    auth_set.add_argument("--cookie-extra", help="其余 Cookie，例如 _xsrf=...")
    auth_set.add_argument("--cookie-string", help="整段 Cookie 字符串")
    _add_json(auth_set)
    auth_set.set_defaults(handler=_cmd_auth_set, label="auth set")

    auth_clear = auth_sub.add_parser("clear", help="删除本地凭证文件")
    _add_json(auth_clear)
    auth_clear.set_defaults(handler=_cmd_auth_clear, label="auth clear")

    auth_guide = auth_sub.add_parser("guide", help="查看获取 Cookie 的步骤")
    _add_json(auth_guide)
    auth_guide.set_defaults(handler=_cmd_auth_guide, label="auth guide")

    # --- read commands -----------------------------------------------------

    hot = sub.add_parser("hot", help="知乎热榜（免登录）")
    hot.add_argument("--limit", type=int, default=20, help=f"返回条数，1-{MAX_LIMIT}（默认 20）")
    _add_json(hot)
    hot.set_defaults(handler=_cmd_hot, label="hot")

    feed = sub.add_parser("feed", help="关注动态（需要登录）")
    _add_paging(feed)
    _add_json(feed)
    feed.set_defaults(handler=_cmd_feed, label="feed")

    search = sub.add_parser("search", help="搜索（需要登录）")
    search.add_argument("query", help="搜索关键词")
    search.add_argument("--type", choices=SEARCH_TYPES, default="general", help="搜索类型")
    _add_paging(search)
    _add_json(search)
    search.set_defaults(handler=_cmd_search, label="search")

    question = sub.add_parser("question", help="问题详情与回答列表")
    question.add_argument("target", help="问题 ID 或链接")
    question.add_argument("--answers", type=int, default=5, help="附带回答条数，0 表示不取（默认 5）")
    question.add_argument("--sort", choices=SORT_CHOICES, default="default", help="回答排序")
    _add_json(question)
    question.set_defaults(handler=_cmd_question, label="question")

    answer = sub.add_parser("answer", help="单个回答全文")
    answer.add_argument("target", help="回答 ID 或链接")
    _add_json(answer)
    answer.set_defaults(handler=_cmd_answer, label="answer")

    article = sub.add_parser("article", help="单篇文章全文")
    article.add_argument("target", help="文章 ID 或链接")
    _add_json(article)
    article.set_defaults(handler=_cmd_article, label="article")

    collections = sub.add_parser("collections", help="收藏夹列表或收藏夹内容（只读兼容入口）")
    collections.add_argument("--id", dest="collection_id", help="收藏夹 ID 或链接")
    _add_paging(collections)
    _add_json(collections)
    collections.set_defaults(handler=_cmd_collections, label="collections")

    # --- lightweight write commands (Cookie + x-xsrftoken) -----------------

    vote = sub.add_parser("vote", help="给回答赞同/反对/取消投票（轻量写，需 --dry-run 或 --yes）")
    vote.add_argument("target", help="回答 ID 或链接")
    vote_group = vote.add_mutually_exclusive_group(required=True)
    vote_group.add_argument("--up", dest="vote_type", action="store_const", const="up", help="赞同")
    vote_group.add_argument("--down", dest="vote_type", action="store_const", const="down", help="反对")
    vote_group.add_argument(
        "--neutral",
        "--cancel",
        dest="vote_type",
        action="store_const",
        const="neutral",
        help="取消赞同/反对（--cancel 为别名）",
    )
    _add_write_guard(vote)
    _add_json(vote)
    vote.set_defaults(handler=_cmd_vote, label="vote")

    thank = sub.add_parser("thank", help="喜欢/感谢回答或取消（轻量写，需 --dry-run 或 --yes）")
    thank.add_argument("target", help="回答 ID 或链接")
    thank.add_argument("--undo", action="store_true", help="取消喜欢/感谢")
    _add_write_guard(thank)
    _add_json(thank)
    thank.set_defaults(handler=_cmd_thank, label="thank")

    collect = sub.add_parser("collect", help="收藏夹管理：list / add / remove")
    collect_sub = collect.add_subparsers(dest="collect_command", metavar="<action>", required=True)

    collect_list = collect_sub.add_parser("list", help="列出我的收藏夹或查看指定收藏夹内容（只读）")
    collect_list.add_argument("--id", dest="collection_id", help="收藏夹 ID 或链接")
    _add_paging(collect_list)
    _add_json(collect_list)
    collect_list.set_defaults(handler=_cmd_collect_list, label="collect list")

    collect_add = collect_sub.add_parser("add", help="将回答/文章加入收藏夹（轻量写，需 --dry-run 或 --yes）")
    collect_add.add_argument("collection_id", help="收藏夹 ID 或链接")
    collect_add.add_argument("target", help="回答/文章 ID 或链接")
    collect_add.add_argument(
        "--type",
        dest="content_type",
        choices=COLLECT_CONTENT_TYPES,
        default=None,
        help="内容类型（answer|article；传入链接时可自动识别，纯数字默认 answer）",
    )
    _add_write_guard(collect_add)
    _add_json(collect_add)
    collect_add.set_defaults(handler=_cmd_collect_add, label="collect add")

    collect_remove = collect_sub.add_parser(
        "remove", help="从收藏夹移除回答/文章（轻量写，需 --dry-run 或 --yes）"
    )
    collect_remove.add_argument("collection_id", help="收藏夹 ID 或链接")
    collect_remove.add_argument("target", help="回答/文章 ID 或链接")
    collect_remove.add_argument(
        "--type",
        dest="content_type",
        choices=COLLECT_CONTENT_TYPES,
        default=None,
        help="内容类型（answer|article；传入链接时可自动识别，纯数字默认 answer）",
    )
    _add_write_guard(collect_remove)
    _add_json(collect_remove)
    collect_remove.set_defaults(handler=_cmd_collect_remove, label="collect remove")

    follow = sub.add_parser("follow", help="关注用户（轻量写，需 --dry-run 或 --yes）")
    follow.add_argument("target", help="用户 url_token 或主页链接")
    _add_write_guard(follow)
    _add_json(follow)
    follow.set_defaults(handler=_cmd_follow, label="follow")

    unfollow = sub.add_parser("unfollow", help="取消关注用户（轻量写，需 --dry-run 或 --yes）")
    unfollow.add_argument("target", help="用户 url_token 或主页链接")
    _add_write_guard(unfollow)
    _add_json(unfollow)
    unfollow.set_defaults(handler=_cmd_unfollow, label="unfollow")

    # --- content write commands (controlled browser CDP) -------------------

    comment = sub.add_parser(
        "comment", help="给回答或文章发评论（走本机受控浏览器 CDP，需 --dry-run 或 --yes）"
    )
    comment.add_argument("target_type", choices=COMMENT_TARGET_TYPES, help="目标类型：answer 或 article")
    comment.add_argument("target", help="回答/文章 ID 或链接")
    comment.add_argument("--text", required=True, help="评论正文")
    _add_cdp_options(comment)
    _add_write_guard(comment)
    _add_json(comment)
    comment.set_defaults(handler=_cmd_comment, label="comment")

    pin = sub.add_parser("pin", help="知乎想法操作（走本机受控浏览器 CDP）")
    pin_sub = pin.add_subparsers(dest="pin_command", metavar="<action>", required=True)

    pin_post = pin_sub.add_parser("post", help="发布知乎想法（走本机受控浏览器 CDP，需 --dry-run 或 --yes）")
    pin_post.add_argument("--text", required=True, help="想法正文")
    _add_cdp_options(pin_post)
    _add_write_guard(pin_post)
    _add_json(pin_post)
    pin_post.set_defaults(handler=_cmd_pin_post, label="pin post")

    return parser


# --- helpers ---------------------------------------------------------------


def _limit(value: int) -> int:
    if value < 1 or value > MAX_LIMIT:
        raise InvalidArgumentError(f"--limit 必须在 1 到 {MAX_LIMIT} 之间，收到 {value}。")
    return value


def _offset(value: int) -> int:
    if value < 0:
        raise InvalidArgumentError(f"--offset 不能为负，收到 {value}。")
    return value


def _author_name(item: dict[str, Any]) -> str:
    author = item.get("author")
    if isinstance(author, dict):
        return str(author.get("name") or "")
    return ""


def _render_content(data: dict[str, Any], label: str) -> str:
    lines = [
        f"{label}：{data.get('title') or ''}",
        f"作者：{_author_name(data) or '匿名'}  赞同：{data.get('voteup_count')}  "
        f"评论：{data.get('comment_count')}",
        f"发布：{data.get('created_time')}  更新：{data.get('updated_time')}",
        f"链接：{data.get('url') or ''}",
    ]
    if data.get("content_text"):
        lines.extend(["", str(data["content_text"])])
    return "\n".join(lines)


def _read_secret_from_stdin() -> str:
    if sys.stdin.isatty():
        try:
            return getpass.getpass("粘贴 Cookie 字符串（不回显）：")
        except (EOFError, KeyboardInterrupt) as exc:
            raise ConfigError("未读取到 Cookie 输入。") from exc
    data = sys.stdin.read()
    if not data.strip():
        raise ConfigError(
            "标准输入为空：请用管道传入 Cookie 字符串，或使用 --cookie-string / --z-c0。"
        )
    return data


def _emit_error(exc: ZhihuCLIError, *, command: str | None, json_mode: bool) -> None:
    if json_mode:
        payload = {"ok": False, "command": command, "error": exc.to_dict()}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    print(f"错误[{exc.code}]：{exc}", file=sys.stderr)
    if exc.hint:
        print(f"提示：{exc.hint}", file=sys.stderr)


def _dry_run_result(
    *,
    command: str,
    preview: dict[str, Any],
    limiter: WriteRateLimiter,
    tier: str,
    summary_lines: list[str],
) -> CommandResult:
    rate_limit = limiter.inspect(tier)
    data = {
        "dry_run": True,
        "executed": False,
        "preview": preview,
        "rate_limit": rate_limit,
    }
    lines = [
        f"[DRY-RUN] {command}（未发送任何请求，未执行真实写入）",
        *summary_lines,
        f"节流档位：{rate_limit['tier']}（近 1 小时 {rate_limit['used_last_hour']}/{rate_limit['max_per_hour']}，"
        f"最小间隔 {rate_limit['min_interval_seconds']:g}s）",
        "确认无误后请去掉 --dry-run 并显式传入 --yes 执行真实写入。",
    ]
    return CommandResult(command, data, "\n".join(lines))


def _ensure_confirmed(args: argparse.Namespace, *, command: str) -> None:
    if not getattr(args, "yes", False):
        raise ConfirmationRequiredError(
            f"写操作 `{command}` 默认拒绝直接执行，需要显式确认。",
            hint="请先使用 --dry-run 预览，确认无误后再传入 --yes 执行真实写入。",
        )


def _ensure_light_write_auth(client: ZhihuClient) -> None:
    if not client.authenticated:
        raise AuthRequiredError(
            "轻量写操作需要已登录的知乎 Cookie（z_c0）。",
            hint="请先执行 zhihu-cli auth login 或 zhihu-cli auth set。",
        )
    if not client.credentials.xsrf_token:
        raise AuthRequiredError(
            "缺少 _xsrf / x-xsrftoken，无法发送轻量写请求。",
            hint="请重新执行 zhihu-cli auth login，或通过 zhihu-cli auth set 导入包含 _xsrf 的完整 Cookie。",
        )


# --- commands: diagnostics & auth ------------------------------------------


def _cmd_doctor(args: argparse.Namespace, store: ConfigStore, client: ZhihuClient) -> CommandResult:
    status = store.status()
    permissions_ok = all(bool(item["ok"]) for item in status["permissions"])
    limiter = WriteRateLimiter(store.config_dir)
    checks: list[dict[str, Any]] = [
        {"name": "config_permissions", "ok": permissions_ok, "detail": status["permissions"]},
        {"name": "credentials", "ok": True, "detail": status["credentials"]},
        {
            "name": "write_safety",
            "ok": True,
            "detail": {
                "allowed_methods": sorted(ALLOWED_METHODS),
                "dry_run_supported": True,
                "yes_required": True,
                "rate_limit": {
                    "light": limiter.inspect("light"),
                    "content": limiter.inspect("content"),
                },
            },
        },
    ]

    if args.offline:
        checks.append({"name": "network", "ok": True, "skipped": True, "detail": "已跳过（--offline）"})
    else:
        try:
            parsed = parse_hot(client.fetch_hot(limit=1))
            checks.append(
                {
                    "name": "network",
                    "ok": True,
                    "detail": {"endpoint": "hot", "items": parsed["count"]},
                }
            )
        except ZhihuCLIError as exc:
            checks.append({"name": "network", "ok": False, "detail": exc.to_dict()})

    ok = all(bool(item["ok"]) for item in checks)
    data = {"ok": ok, "version": __version__, "checks": checks, "config": status}

    credentials = status["credentials"]
    lines = [
        f"zhihu-cli {__version__}",
        f"配置目录：{status['config_dir']}",
        f"登录状态：{'已配置' if credentials['configured'] else '未配置'}（来源 {credentials['source']}）",
    ]
    for check in checks:
        mark = "OK" if check["ok"] else "FAIL"
        suffix = "（已跳过）" if check.get("skipped") else ""
        lines.append(f"[{mark}] {check['name']}{suffix}")
    for warning in status["warnings"]:
        lines.append(f"告警：{warning}")
    return CommandResult("doctor", data, "\n".join(lines), exit_code=0 if ok else 1)


def _cmd_auth_login(
    args: argparse.Namespace, store: ConfigStore, client: ZhihuClient
) -> CommandResult:
    if args.timeout <= 0:
        raise InvalidArgumentError(f"--timeout 必须大于 0，收到 {args.timeout}。")

    json_mode = bool(getattr(args, "json", False))

    def progress(message: str) -> None:
        if not json_mode:
            print(message, file=sys.stderr)

    result = browser_login.run_login(
        store=store,
        browser=args.browser,
        profile_dir=args.profile_dir,
        timeout=args.timeout,
        do_verify=not args.no_verify,
        progress=progress,
    )
    data = result.to_dict()

    lines = [
        f"已在浏览器完成登录，凭证写入 {result.config_file}（文件权限 0600，目录权限 0700）。",
        f"z_c0 长度 {result.credentials['z_c0']['length']}，明文不会出现在输出中。",
    ]
    if result.verified:
        account = result.account or {}
        lines.append(
            f"已登录账号：{account.get('name') or '（无昵称）'}"
            f"（url_token：{account.get('url_token') or '未知'}）"
        )
    elif result.verify_error:
        lines.append(
            "配置已保存，但登录态校验未通过"
            f"（{result.verify_error.get('code')}）：{result.verify_error.get('message')}"
        )
        lines.append("可稍后执行 zhihu-cli doctor 复核。")
    else:
        lines.append("已跳过登录态校验（--no-verify）。")
    return CommandResult("auth login", data, "\n".join(lines))


def _cmd_auth_status(
    args: argparse.Namespace, store: ConfigStore, client: ZhihuClient
) -> CommandResult:
    status = store.status()
    credentials = status["credentials"]

    def describe(name: str) -> str:
        item = credentials[name]
        return f"{name}：{'已设置' if item['present'] else '未设置'}（长度 {item['length']}）"

    lines = [
        f"配置目录：{status['config_dir']}",
        f"凭证文件：{status['config_file']}（{'存在' if status['config_file_exists'] else '不存在'}）",
        f"登录状态：{'已配置' if credentials['configured'] else '未配置'}（来源 {credentials['source']}）",
        describe("z_c0"),
        describe("d_c0"),
        describe("cookie_extra"),
        describe("xsrf_token"),
    ]
    for item in status["permissions"]:
        if not item["ok"]:
            lines.append(f"告警：{item['path']} 权限为 {item['actual']}，应为 {item['expected']}。")
    lines.extend(f"告警：{warning}" for warning in status["warnings"])
    return CommandResult("auth status", status, "\n".join(lines))


def _cmd_auth_set(args: argparse.Namespace, store: ConfigStore, client: ZhihuClient) -> CommandResult:
    raw = args.cookie_string
    if raw is None and not (args.z_c0 or args.d_c0 or args.cookie_extra):
        raw = _read_secret_from_stdin()

    pairs = parse_cookie_string(raw) if raw else {}
    z_c0 = args.z_c0 or pairs.get("z_c0")
    d_c0 = args.d_c0 or pairs.get("d_c0")
    extra = args.cookie_extra
    if extra is None:
        extra = "; ".join(f"{k}={v}" for k, v in pairs.items() if k not in KNOWN_COOKIE_KEYS) or None

    if not z_c0:
        raise ConfigError(
            "未提供 z_c0：请传入 --z-c0，或提供包含 z_c0 的 Cookie 字符串。",
            hint="执行 zhihu-cli auth guide 查看获取方式。",
        )

    path = store.save(z_c0=z_c0, d_c0=d_c0, cookie_extra=extra)
    credentials = store.load().masked()
    data = {"saved": True, "config_file": str(path), "credentials": credentials}
    text = (
        f"已写入 {path}（文件权限 0600，目录权限 0700）。\n"
        f"z_c0 长度 {credentials['z_c0']['length']}，明文不会出现在输出中。"
    )
    return CommandResult("auth set", data, text)


def _cmd_auth_clear(
    args: argparse.Namespace, store: ConfigStore, client: ZhihuClient
) -> CommandResult:
    removed = store.clear()
    data = {"removed": removed, "config_file": str(store.config_file)}
    text = "已删除本地凭证文件。" if removed else "没有找到本地凭证文件，无需清理。"
    return CommandResult("auth clear", data, text)


def _cmd_auth_guide(
    args: argparse.Namespace, store: ConfigStore, client: ZhihuClient
) -> CommandResult:
    data = {"steps": AUTH_GUIDE_STEPS, "env": AUTH_GUIDE_ENV}
    lines = [*AUTH_GUIDE_STEPS, "", "可选环境变量："]
    lines.extend(f"  {name}：{desc}" for name, desc in AUTH_GUIDE_ENV.items())
    return CommandResult("auth guide", data, "\n".join(lines))


# --- commands: read --------------------------------------------------------


def _cmd_hot(args: argparse.Namespace, store: ConfigStore, client: ZhihuClient) -> CommandResult:
    limit = _limit(args.limit)
    parsed = parse_hot(client.fetch_hot(limit=limit))
    items = parsed["items"][:limit]
    data = {"items": items, "count": len(items), "fresh_text": parsed["fresh_text"]}

    rows = [
        [
            str(item["rank"]),
            item["title"] or "",
            item["hot"] or "",
            str(item["answer_count"] if item["answer_count"] is not None else ""),
        ]
        for item in items
    ]
    text = render_table(["#", "标题", "热度", "回答数"], rows, max_widths=[4, 60, 12, 8])
    if parsed["fresh_text"]:
        text = f"{parsed['fresh_text']}\n\n{text}"
    return CommandResult("hot", data, text)


def _cmd_feed(args: argparse.Namespace, store: ConfigStore, client: ZhihuClient) -> CommandResult:
    limit = _limit(args.limit)
    offset = _offset(args.offset)
    parsed = parse_feed(client.fetch_feed(limit=limit, offset=offset))
    items = parsed["items"][:limit]
    data = {"items": items, "count": len(items), "offset": offset, "paging": parsed["paging"]}

    rows = []
    for item in items:
        target = item["target"] or {}
        rows.append(
            [
                item["action_text"] or item["verb"] or "",
                _author_name(item["actor"] or {}),
                str(target.get("title") or ""),
                str(target.get("url") or ""),
            ]
        )
    text = render_table(["动作", "用户", "标题", "链接"], rows, max_widths=[14, 14, 50, None])
    return CommandResult("feed", data, text)


def _cmd_search(args: argparse.Namespace, store: ConfigStore, client: ZhihuClient) -> CommandResult:
    query = (args.query or "").strip()
    if not query:
        raise InvalidArgumentError("搜索关键词不能为空。")
    limit = _limit(args.limit)
    offset = _offset(args.offset)
    parsed = parse_search(
        client.fetch_search(query, search_type=args.type, limit=limit, offset=offset)
    )
    items = parsed["items"][:limit]
    data = {
        "query": query,
        "type": args.type,
        "items": items,
        "count": len(items),
        "offset": offset,
        "paging": parsed["paging"],
    }

    rows = [
        [
            str(item.get("type") or ""),
            str(item.get("title") or item.get("name") or ""),
            _author_name(item),
            str(item.get("url") or ""),
        ]
        for item in items
    ]
    text = render_table(["类型", "标题", "作者", "链接"], rows, max_widths=[10, 50, 14, None])
    return CommandResult("search", data, text)


def _cmd_question(
    args: argparse.Namespace, store: ConfigStore, client: ZhihuClient
) -> CommandResult:
    if args.answers < 0 or args.answers > MAX_LIMIT:
        raise InvalidArgumentError(f"--answers 必须在 0 到 {MAX_LIMIT} 之间，收到 {args.answers}。")

    question_id = extract_id(args.target, "question")
    question = parse_question(client.fetch_question(question_id))

    answers: list[dict[str, Any]] = []
    if args.answers:
        parsed = parse_answers(
            client.fetch_question_answers(question_id, limit=args.answers, sort_by=args.sort)
        )
        answers = parsed["items"][: args.answers]

    data = {
        "question": question,
        "answers": answers,
        "answers_count": len(answers),
        "sort": args.sort,
    }
    lines = [
        f"问题：{question.get('title') or ''}",
        f"回答：{question.get('answer_count')}  关注：{question.get('follower_count')}  "
        f"浏览：{question.get('visit_count')}",
        f"链接：{question.get('url') or ''}",
    ]
    if question.get("topics"):
        lines.append(f"话题：{', '.join(question['topics'])}")
    if question.get("detail_text"):
        lines.extend(["", str(question["detail_text"])])
    if answers:
        rows = [
            [
                str(item.get("id") or ""),
                _author_name(item),
                str(item.get("voteup_count") if item.get("voteup_count") is not None else ""),
                str(item.get("excerpt") or ""),
            ]
            for item in answers
        ]
        lines.extend(
            [
                "",
                render_table(["回答ID", "作者", "赞同", "摘要"], rows, max_widths=[14, 14, 8, 60]),
            ]
        )
    return CommandResult("question", data, "\n".join(lines))


def _cmd_answer(args: argparse.Namespace, store: ConfigStore, client: ZhihuClient) -> CommandResult:
    answer_id = extract_id(args.target, "answer")
    data = parse_answer(client.fetch_answer(answer_id))
    return CommandResult("answer", data, _render_content(data, "回答"))


def _cmd_article(args: argparse.Namespace, store: ConfigStore, client: ZhihuClient) -> CommandResult:
    article_id = extract_id(args.target, "article")
    data = parse_article(client.fetch_article(article_id))
    return CommandResult("article", data, _render_content(data, "文章"))


def _collections_result(
    args: argparse.Namespace, client: ZhihuClient, *, command_label: str
) -> CommandResult:
    limit = _limit(args.limit)
    offset = _offset(args.offset)

    if not args.collection_id:
        parsed = parse_collections(client.fetch_my_collections(limit=limit, offset=offset))
        items = parsed["items"][:limit]
        data = {"collections": items, "count": len(items), "offset": offset, "paging": parsed["paging"]}
        rows = [
            [
                str(item.get("id") or ""),
                str(item.get("title") or ""),
                str(item.get("answer_count") if item.get("answer_count") is not None else ""),
                str(item.get("follower_count") if item.get("follower_count") is not None else ""),
                str(item.get("url") or ""),
            ]
            for item in items
        ]
        text = render_table(
            ["ID", "标题", "内容数", "关注", "链接"], rows, max_widths=[12, 40, 8, 8, None]
        )
        return CommandResult(command_label, data, text)

    collection_id = extract_id(args.collection_id, "collection")
    parsed = parse_collection_items(
        client.fetch_collection_items(collection_id, limit=limit, offset=offset)
    )
    items = parsed["items"][:limit]

    meta: dict[str, Any] | None = None
    meta_error: dict[str, Any] | None = None
    try:
        meta = parse_collection(client.fetch_collection(collection_id))
    except ZhihuCLIError as exc:
        meta_error = exc.to_dict()

    data = {
        "collection_id": collection_id,
        "collection": meta,
        "collection_error": meta_error,
        "items": items,
        "count": len(items),
        "offset": offset,
        "paging": parsed["paging"],
    }
    rows = [
        [
            str(item.get("type") or ""),
            str(item.get("title") or ""),
            _author_name(item),
            str(item.get("url") or ""),
        ]
        for item in items
    ]
    header = f"收藏夹 {collection_id}"
    if meta and meta.get("title"):
        header += f"：{meta['title']}"
    text = header + "\n\n" + render_table(
        ["类型", "标题", "作者", "链接"], rows, max_widths=[10, 50, 14, None]
    )
    return CommandResult(command_label, data, text)


def _cmd_collections(
    args: argparse.Namespace, store: ConfigStore, client: ZhihuClient
) -> CommandResult:
    return _collections_result(args, client, command_label="collections")


def _cmd_collect_list(
    args: argparse.Namespace, store: ConfigStore, client: ZhihuClient
) -> CommandResult:
    return _collections_result(args, client, command_label="collect list")


# --- commands: lightweight write (Cookie + x-xsrftoken) --------------------


def _cmd_vote(args: argparse.Namespace, store: ConfigStore, client: ZhihuClient) -> CommandResult:
    answer_id = extract_id(args.target, "answer")
    vote_type = str(args.vote_type)
    spec = build_vote_request(answer_id, vote_type)
    limiter = WriteRateLimiter(store.config_dir)

    if args.dry_run:
        return _dry_run_result(
            command="vote",
            preview={**spec.to_preview(), "answer_id": answer_id, "vote_type": vote_type},
            limiter=limiter,
            tier="light",
            summary_lines=[
                f"动作：对回答 {answer_id} 执行投票（{vote_type}）",
                f"请求：{spec.method} {spec.full_url}",
                f"载荷：{json.dumps(spec.json_body, ensure_ascii=False)}",
            ],
        )

    _ensure_confirmed(args, command="vote")
    _ensure_light_write_auth(client)
    rate_limit = limiter.check_and_record("light", action=spec.action)
    response = client.vote_answer(answer_id, vote_type)
    data = {
        "dry_run": False,
        "executed": True,
        "protocol": "http_xsrf",
        "action": spec.action,
        "answer_id": answer_id,
        "vote_type": vote_type,
        "response": response,
        "rate_limit": rate_limit,
    }
    labels = {"up": "赞同", "down": "反对", "neutral": "取消投票"}
    text = f"已对回答 {answer_id} 执行：{labels.get(vote_type, vote_type)}。"
    return CommandResult("vote", data, text)


def _cmd_thank(args: argparse.Namespace, store: ConfigStore, client: ZhihuClient) -> CommandResult:
    answer_id = extract_id(args.target, "answer")
    undo = bool(args.undo)
    spec = build_thank_request(answer_id, undo=undo)
    limiter = WriteRateLimiter(store.config_dir)

    if args.dry_run:
        action_text = "取消喜欢/感谢" if undo else "喜欢/感谢"
        return _dry_run_result(
            command="thank",
            preview={**spec.to_preview(), "answer_id": answer_id, "undo": undo},
            limiter=limiter,
            tier="light",
            summary_lines=[
                f"动作：对回答 {answer_id} 执行{action_text}",
                f"请求：{spec.method} {spec.full_url}",
            ],
        )

    _ensure_confirmed(args, command="thank")
    _ensure_light_write_auth(client)
    rate_limit = limiter.check_and_record("light", action=spec.action)
    response = client.thank_answer(answer_id, undo=undo)
    data = {
        "dry_run": False,
        "executed": True,
        "protocol": "http_xsrf",
        "action": spec.action,
        "answer_id": answer_id,
        "undo": undo,
        "response": response,
        "rate_limit": rate_limit,
    }
    text = f"已对回答 {answer_id} 执行：{'取消喜欢/感谢' if undo else '喜欢/感谢'}。"
    return CommandResult("thank", data, text)


def _cmd_collect_add(
    args: argparse.Namespace, store: ConfigStore, client: ZhihuClient
) -> CommandResult:
    collection_id = extract_id(args.collection_id, "collection")
    content_type, content_id = extract_collect_target(args.target, args.content_type)
    spec = build_collect_add_request(collection_id, content_id, content_type=content_type)
    limiter = WriteRateLimiter(store.config_dir)

    if args.dry_run:
        return _dry_run_result(
            command="collect add",
            preview={
                **spec.to_preview(),
                "collection_id": collection_id,
                "content_type": content_type,
                "content_id": content_id,
            },
            limiter=limiter,
            tier="light",
            summary_lines=[
                f"动作：将 {content_type} {content_id} 加入收藏夹 {collection_id}",
                f"请求：{spec.method} {spec.full_url}",
                f"载荷：{json.dumps(spec.json_body, ensure_ascii=False)}",
            ],
        )

    _ensure_confirmed(args, command="collect add")
    _ensure_light_write_auth(client)
    rate_limit = limiter.check_and_record("light", action=spec.action)
    response = client.add_to_collection(collection_id, content_id, content_type=content_type)
    data = {
        "dry_run": False,
        "executed": True,
        "protocol": "http_xsrf",
        "action": spec.action,
        "collection_id": collection_id,
        "content_type": content_type,
        "content_id": content_id,
        "response": response,
        "rate_limit": rate_limit,
    }
    text = f"已将 {content_type} {content_id} 加入收藏夹 {collection_id}。"
    return CommandResult("collect add", data, text)


def _cmd_collect_remove(
    args: argparse.Namespace, store: ConfigStore, client: ZhihuClient
) -> CommandResult:
    collection_id = extract_id(args.collection_id, "collection")
    content_type, content_id = extract_collect_target(args.target, args.content_type)
    spec = build_collect_remove_request(collection_id, content_id, content_type=content_type)
    limiter = WriteRateLimiter(store.config_dir)

    if args.dry_run:
        return _dry_run_result(
            command="collect remove",
            preview={
                **spec.to_preview(),
                "collection_id": collection_id,
                "content_type": content_type,
                "content_id": content_id,
            },
            limiter=limiter,
            tier="light",
            summary_lines=[
                f"动作：从收藏夹 {collection_id} 移除 {content_type} {content_id}",
                f"请求：{spec.method} {spec.full_url}",
            ],
        )

    _ensure_confirmed(args, command="collect remove")
    _ensure_light_write_auth(client)
    rate_limit = limiter.check_and_record("light", action=spec.action)
    response = client.remove_from_collection(collection_id, content_id, content_type=content_type)
    data = {
        "dry_run": False,
        "executed": True,
        "protocol": "http_xsrf",
        "action": spec.action,
        "collection_id": collection_id,
        "content_type": content_type,
        "content_id": content_id,
        "response": response,
        "rate_limit": rate_limit,
    }
    text = f"已从收藏夹 {collection_id} 移除 {content_type} {content_id}。"
    return CommandResult("collect remove", data, text)


def _follow_impl(
    args: argparse.Namespace,
    store: ConfigStore,
    client: ZhihuClient,
    *,
    follow: bool,
) -> CommandResult:
    command = "follow" if follow else "unfollow"
    url_token = extract_url_token(args.target)
    spec = build_follow_request(url_token, follow=follow)
    limiter = WriteRateLimiter(store.config_dir)

    if args.dry_run:
        action_text = "关注" if follow else "取消关注"
        return _dry_run_result(
            command=command,
            preview={**spec.to_preview(), "url_token": url_token},
            limiter=limiter,
            tier="light",
            summary_lines=[
                f"动作：{action_text}用户 {url_token}",
                f"请求：{spec.method} {spec.full_url}",
            ],
        )

    _ensure_confirmed(args, command=command)
    _ensure_light_write_auth(client)
    rate_limit = limiter.check_and_record("light", action=spec.action)
    response = client.follow_member(url_token) if follow else client.unfollow_member(url_token)
    data = {
        "dry_run": False,
        "executed": True,
        "protocol": "http_xsrf",
        "action": spec.action,
        "url_token": url_token,
        "response": response,
        "rate_limit": rate_limit,
    }
    text = f"已{'关注' if follow else '取消关注'}用户 {url_token}。"
    return CommandResult(command, data, text)


def _cmd_follow(args: argparse.Namespace, store: ConfigStore, client: ZhihuClient) -> CommandResult:
    return _follow_impl(args, store, client, follow=True)


def _cmd_unfollow(
    args: argparse.Namespace, store: ConfigStore, client: ZhihuClient
) -> CommandResult:
    return _follow_impl(args, store, client, follow=False)


# --- commands: content write (controlled browser CDP) ----------------------


def _cmd_comment(args: argparse.Namespace, store: ConfigStore, client: ZhihuClient) -> CommandResult:
    if args.timeout <= 0:
        raise InvalidArgumentError(f"--timeout 必须大于 0，收到 {args.timeout}。")

    target_type, target_id = extract_comment_target(args.target_type, args.target)
    preview = browser_write.preview_comment(
        target_type=target_type,
        target_id=target_id,
        text=args.text,
        cdp_url=args.cdp_url,
        browser=args.browser,
        profile_dir=args.profile_dir,
        headless=bool(args.headless),
    )
    limiter = WriteRateLimiter(store.config_dir)

    if args.dry_run:
        return _dry_run_result(
            command="comment",
            preview=preview,
            limiter=limiter,
            tier="content",
            summary_lines=[
                f"动作：通过本机受控浏览器 CDP 给 {target_type} {target_id} 发评论",
                f"页面：{preview['target_url']}",
                f"正文（{preview['text_length']} 字）：{preview['text_preview']}",
            ],
        )

    _ensure_confirmed(args, command="comment")
    rate_limit = limiter.check_and_record("content", action="comment")

    json_mode = bool(getattr(args, "json", False))

    def progress(message: str) -> None:
        if not json_mode:
            print(message, file=sys.stderr)

    result = browser_write.post_comment(
        target_type=target_type,
        target_id=target_id,
        text=args.text,
        credentials=client.credentials,
        cdp_url=args.cdp_url,
        browser=args.browser,
        profile_dir=args.profile_dir,
        timeout=args.timeout,
        headless=bool(args.headless),
        progress=progress,
    )
    data = {
        "dry_run": False,
        "executed": True,
        "target_type": target_type,
        "target_id": target_id,
        "result": result.to_dict(),
        "rate_limit": rate_limit,
    }
    text = (
        f"已通过本机受控浏览器 CDP 向 {target_type} {target_id} 发布评论"
        f"（{result.text_length} 字，页面：{result.final_url}）。"
    )
    return CommandResult("comment", data, text)


def _cmd_pin_post(
    args: argparse.Namespace, store: ConfigStore, client: ZhihuClient
) -> CommandResult:
    if args.timeout <= 0:
        raise InvalidArgumentError(f"--timeout 必须大于 0，收到 {args.timeout}。")

    preview = browser_write.preview_pin(
        text=args.text,
        cdp_url=args.cdp_url,
        browser=args.browser,
        profile_dir=args.profile_dir,
        headless=bool(args.headless),
    )
    limiter = WriteRateLimiter(store.config_dir)

    if args.dry_run:
        return _dry_run_result(
            command="pin post",
            preview=preview,
            limiter=limiter,
            tier="content",
            summary_lines=[
                "动作：通过本机受控浏览器 CDP 发布知乎想法",
                f"页面：{preview['target_url']}",
                f"正文（{preview['text_length']} 字）：{preview['text_preview']}",
            ],
        )

    _ensure_confirmed(args, command="pin post")
    rate_limit = limiter.check_and_record("content", action="pin_post")

    json_mode = bool(getattr(args, "json", False))

    def progress(message: str) -> None:
        if not json_mode:
            print(message, file=sys.stderr)

    result = browser_write.post_pin(
        text=args.text,
        credentials=client.credentials,
        cdp_url=args.cdp_url,
        browser=args.browser,
        profile_dir=args.profile_dir,
        timeout=args.timeout,
        headless=bool(args.headless),
        progress=progress,
    )
    data = {
        "dry_run": False,
        "executed": True,
        "result": result.to_dict(),
        "rate_limit": rate_limit,
    }
    text = (
        f"已通过本机受控浏览器 CDP 发布知乎想法"
        f"（{result.text_length} 字，页面：{result.final_url}）。"
    )
    return CommandResult("pin post", data, text)


# --- entry point -----------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    _Parser.json_mode = "--json" in args_list
    parser = build_parser()
    try:
        namespace = parser.parse_args(args_list)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        return code if isinstance(code, int) else 1

    json_mode = bool(getattr(namespace, "json", False))
    label = str(getattr(namespace, "label", namespace.command))
    store = ConfigStore()

    try:
        client = ZhihuClient(store.load())
        result = namespace.handler(namespace, store, client)
    except ZhihuCLIError as exc:
        _emit_error(exc, command=label, json_mode=json_mode)
        return exc.exit_code
    except KeyboardInterrupt:
        print("已中断。", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001 - keep the JSON contract total
        if os.environ.get(ENV_DEBUG):
            raise
        _emit_error(
            ZhihuCLIError(f"内部错误：{type(exc).__name__}: {exc}", code="INTERNAL_ERROR"),
            command=label,
            json_mode=json_mode,
        )
        return 1

    if json_mode:
        payload = {"ok": True, "command": result.command, "data": result.data}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(result.text)
    return result.exit_code
