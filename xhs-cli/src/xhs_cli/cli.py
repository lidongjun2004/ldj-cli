"""Command-line interface for xhs-cli: strictly read-only Xiaohongshu queries."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from xhs_cli import __version__
from xhs_cli.cdp import BASE_URL, CDP_HINT, CDPClient, detect_browser, launch_browser, stop_browser
from xhs_cli.config import (
    ENV_CDP_URL,
    ConfigStore,
    atomic_write_text,
    cdp_port,
    find_blogger,
    new_blogger_record,
    normalize_cdp_url,
    remove_blogger,
    require_delay,
    upsert_blogger,
)
from xhs_cli.errors import (
    EXIT_INVALID_ARGUMENT,
    EXIT_OK,
    AuthRequiredError,
    ConfigError,
    InvalidArgumentError,
    NotFoundError,
    XhsCliError,
)
from xhs_cli.formatting import format_count, now_iso, parse_count_text, render_table
from xhs_cli.markdown import (
    existing_note_files,
    note_filename,
    render_note_markdown,
    safe_filename,
    write_note,
)
from xhs_cli.scraper import (
    EXPLORE_URL,
    JS_LOGIN_STATE,
    LOGIN_HINT,
    Throttle,
    XhsScraper,
    normalize_note_target,
    normalize_user_target,
)
from xhs_cli.transcribe import (
    TranscribeEnvironment,
    detect_transcribe_env,
    is_video_note,
    transcribe_note,
)
from xhs_cli.writer import (
    CREATOR_PUBLISH_URL,
    DEFAULT_WRITE_MAX_DELAY,
    DEFAULT_WRITE_MIN_DELAY,
    WRITE_MIN_DELAY_FLOOR,
    WriteRateLimiter,
    WriteThrottle,
    XhsWriter,
    require_write_confirmation,
    validate_comment_text,
    validate_draft_inputs,
)

READ_ONLY_STATEMENT = (
    "xhs-cli 默认只读取页面 DOM 并做温和滚动；显式写操作（like/collect/follow/comment/draft create）"
    "强制要求 --yes（均支持 --dry-run 预览）且受更保守的延迟与滑动窗口限流保护，草稿绝不自动公开发布。"
)
LOGIN_POLL_INTERVAL = 2.0
DEFAULT_SYNC_COMMENTS = 5


@dataclass
class Result:
    """One command outcome: JSON payload, human text and soft warnings."""

    data: dict[str, Any]
    text: str = ""
    warnings: list[str] = field(default_factory=list)


# ------------------------------------------------------------------ construction


def build_store(args: argparse.Namespace) -> ConfigStore:
    """Config store honouring --config-dir / XHS_CLI_CONFIG_DIR."""
    return ConfigStore(getattr(args, "config_dir", None))


def resolve_cdp_url(args: argparse.Namespace, cfg: Any) -> str:
    """--cdp-url, then XHS_CLI_CDP_URL, then config.json (loopback only)."""
    raw = getattr(args, "cdp_url", None) or os.environ.get(ENV_CDP_URL, "") or cfg.cdp_url
    return normalize_cdp_url(str(raw))


def build_throttle(args: argparse.Namespace, cfg: Any) -> Throttle:
    """Low-frequency throttle; --delay pins both bounds to one value."""
    delay = getattr(args, "delay", None)
    if delay is not None:
        value = require_delay(delay, "--delay")
        return Throttle(value, value)
    return Throttle(cfg.min_delay, cfg.max_delay)


def build_client(args: argparse.Namespace) -> CDPClient:
    """CDP client for the resolved endpoint."""
    cfg = build_store(args).load_config()
    return CDPClient(resolve_cdp_url(args, cfg), timeout=getattr(args, "cdp_timeout", 30.0))


def build_scraper(args: argparse.Namespace) -> XhsScraper:
    """Read-only scraper on top of the local CDP bridge."""
    cfg = build_store(args).load_config()
    client = CDPClient(resolve_cdp_url(args, cfg), timeout=getattr(args, "cdp_timeout", 30.0))
    return XhsScraper(client, build_throttle(args, cfg))


def build_write_throttle(args: argparse.Namespace, cfg: Any) -> WriteThrottle:
    """Conservative throttle for cautious write actions (floor >= 1.5s)."""
    delay = getattr(args, "delay", None)
    if delay is not None:
        return WriteThrottle(delay, delay)
    low = max(DEFAULT_WRITE_MIN_DELAY, float(cfg.min_delay))
    high = max(DEFAULT_WRITE_MAX_DELAY, float(cfg.max_delay), low)
    return WriteThrottle(low, high)


def build_write_limiter(args: argparse.Namespace) -> WriteRateLimiter:
    """Sliding-window local anti-spam limiter persisted in write-log.json."""
    return WriteRateLimiter(build_store(args))


def build_writer(args: argparse.Namespace) -> XhsWriter:
    """Cautious CDP writer enforcing conservative throttle and sliding-window limits."""
    store = build_store(args)
    cfg = store.load_config()
    client = CDPClient(resolve_cdp_url(args, cfg), timeout=getattr(args, "cdp_timeout", 30.0))
    return XhsWriter(
        client,
        throttle=build_write_throttle(args, cfg),
        limiter=WriteRateLimiter(store),
    )


# ---------------------------------------------------------------------- helpers


def _limit(value: object, *, maximum: int, name: str = "--limit") -> int:
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise InvalidArgumentError(f"{name} 必须是整数。") from None
    if number < 1 or number > maximum:
        raise InvalidArgumentError(f"{name} 必须在 1 到 {maximum} 之间（当前 {number}）。")
    return number


def _comments(value: object) -> int:
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise InvalidArgumentError("--comments 必须是整数。") from None
    if number < 0 or number > 50:
        raise InvalidArgumentError(f"--comments 必须在 0 到 50 之间（当前 {number}）。")
    return number


def _likes_text(value: object) -> str:
    number = parse_count_text(value)
    return format_count(number) if number is not None else str(value or "")


def _table(
    headers: list[str], rows: list[list[str]], max_widths: list[int] | None = None
) -> str:
    return render_table(headers, rows, max_widths=max_widths)


def _note_table(items: list[dict[str, Any]]) -> str:
    rows = [
        [
            str(item.get("note_id") or "-"),
            str(item.get("author") or "-"),
            _likes_text(item.get("likes")),
            str(item.get("title") or ""),
        ]
        for item in items
    ]
    return _table(["笔记 ID", "作者", "点赞", "标题"], rows, max_widths=[26, 16, 10, 46])


def _resolve_transcribe_enabled(args: argparse.Namespace, cfg: Any) -> bool:
    flag = getattr(args, "transcribe", None)
    if flag is not None:
        return bool(flag)
    return bool(getattr(cfg, "transcribe", False))


def _build_transcribe_env(args: argparse.Namespace, cfg: Any) -> TranscribeEnvironment:
    return detect_transcribe_env(
        configured_ffmpeg=getattr(cfg, "ffmpeg_bin", "") or "",
        configured_whisper=getattr(cfg, "whisper_bin", "") or "",
        configured_model=getattr(cfg, "whisper_model", "") or "",
        language=getattr(args, "whisper_lang", None),
        configured_lang=getattr(cfg, "whisper_lang", "") or "",
    )


def _maybe_transcribe_notes(
    notes: list[dict[str, Any]],
    enabled: bool,
    env: TranscribeEnvironment,
) -> tuple[list[dict[str, Any]], list[str], int]:
    """Run offline transcription on video notes; degrade cleanly if deps are missing."""
    if not enabled or not notes:
        return notes, [], 0
    if not any(is_video_note(item) for item in notes):
        return notes, [], 0
    if not env.ready:
        return (
            notes,
            [f"离线转写环境未就绪，已跳过视频口播转写：{env.install_hint()}"],
            0,
        )
    updated: list[dict[str, Any]] = []
    warnings: list[str] = []
    transcribed = 0
    for note in notes:
        new_note, warning = transcribe_note(note, env)
        updated.append(new_note)
        if warning:
            warnings.append(warning)
        elif str(new_note.get("transcript") or "").strip():
            transcribed += 1
    return updated, warnings, transcribed


def _note_text(note: dict[str, Any]) -> str:
    lines = [
        str(note.get("title") or "(无标题)"),
        f"作者: {note.get('author') or '-'}  点赞: {_likes_text(note.get('likes'))}  "
        f"收藏: {note.get('collects') or '-'}  评论: {note.get('comments_count') or '-'}",
        f"发布: {note.get('date') or '-'}  链接: {note.get('url') or '-'}",
    ]
    if note.get("note_type") == "video":
        lines.append("类型: 视频笔记")
    if note.get("desc"):
        lines.append(f"正文: {note['desc']}")
    if note.get("transcript"):
        lines.append("视频口播逐字稿:")
        lines.append(f"  {note['transcript']}")
    tags = [str(tag) for tag in (note.get("tags") or [])]
    if tags:
        lines.append("标签: " + " ".join(f"#{tag.lstrip('#')}" for tag in tags))
    images = note.get("images") or []
    if images:
        lines.append(f"图片: {len(images)} 张")
    comments = note.get("comments") or []
    if comments:
        lines.append("精选热评:")
        for index, comment in enumerate(comments, 1):
            author = comment.get("author") or "匿名"
            likes = comment.get("likes") or "0"
            lines.append(f"  {index}. {author}（赞 {likes}）：{comment.get('content') or ''}")
    return "\n".join(lines)


def _following_markdown(items: list[dict[str, Any]]) -> str:
    lines = ["# 关注列表", ""]
    for item in items:
        star = "（星标）" if item.get("starred") else ""
        url = item.get("url") or ""
        lines.append(f"- {item.get('name') or '(无昵称)'}{star}  {url}".rstrip())
        if item.get("desc"):
            lines.append(f"  - {item['desc']}")
    return "\n".join(lines) + "\n"


def _write_listing(out_path: str, data: dict[str, Any], markdown: str) -> Path:
    path = Path(out_path).expanduser()
    if path.suffix.lower() == ".json":
        atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    else:
        atomic_write_text(path, markdown)
    return path


def _state_from_target(client: CDPClient, target: Any) -> dict[str, Any]:
    session = client.connect(target)
    try:
        state = session.evaluate_json(JS_LOGIN_STATE)
    finally:
        session.close()
    return state if isinstance(state, dict) else {}


def _login_state(client: CDPClient) -> dict[str, Any]:
    """Read the login state from an existing Xiaohongshu tab, or a temporary one."""
    targets = [item for item in client.list_targets() if item.url.startswith(BASE_URL)]
    if targets:
        return _state_from_target(client, targets[0])
    with client.open_page(EXPLORE_URL) as session:
        state = session.evaluate_json(JS_LOGIN_STATE)
    return state if isinstance(state, dict) else {}


def _detected_browser() -> str:
    try:
        return str(detect_browser())
    except XhsCliError:
        return ""


# --------------------------------------------------------------------- commands


def cmd_doctor(args: argparse.Namespace) -> Result:
    store = build_store(args)
    cfg = store.load_config()
    warnings = store.permission_warnings() + list(cfg.warnings)
    cdp_url = resolve_cdp_url(args, cfg)
    cdp_info: dict[str, Any] = {"url": cdp_url, "connected": False}

    if args.offline:
        cdp_info["skipped"] = True
        cdp_info["hint"] = "已使用 --offline，未连接 CDP。"
    else:
        client = CDPClient(cdp_url, timeout=args.cdp_timeout)
        try:
            version = client.version()
            targets = client.list_targets()
            pages = [item for item in targets if item.type == "page"]
            xhs_tabs = [item for item in pages if item.url.startswith(BASE_URL)]
            logged_in: bool | None = None
            if xhs_tabs:
                try:
                    logged_in = bool(_state_from_target(client, xhs_tabs[0]).get("logged_in"))
                except XhsCliError:
                    logged_in = None
            cdp_info.update(
                {
                    "connected": True,
                    "browser": str(version.get("Browser") or ""),
                    "protocol_version": str(version.get("Protocol-Version") or ""),
                    "web_socket_debugger_url": str(version.get("webSocketDebuggerUrl") or ""),
                    "tabs": len(pages),
                    "targets": len(targets),
                    "xhs_tabs": [item.url for item in xhs_tabs],
                    "has_xhs_tab": bool(xhs_tabs),
                    "xhs_tab_logged_in": logged_in,
                }
            )
        except XhsCliError as exc:
            cdp_info.update({"connected": False, "error": exc.to_dict(), "hint": exc.hint or CDP_HINT})
            warnings.append(f"CDP 不可达：{exc}")

    profile = store.profile_path(cfg)
    bloggers = store.load_bloggers()
    transcribe_env = _build_transcribe_env(args, cfg)
    transcribe_info = transcribe_env.to_dict()
    write_guard_info = _write_guard_preview(args, cfg)
    data = {
        "version": __version__,
        "read_only": True,
        "read_only_statement": READ_ONLY_STATEMENT,
        "write_guard": write_guard_info,
        "config_dir": str(store.config_dir),
        "config_file": str(store.config_file),
        "config_exists": store.exists(),
        "bloggers_file": str(store.bloggers_file),
        "bloggers_exists": store.bloggers_exists(),
        "bloggers_count": len(bloggers),
        "profile_dir": str(profile),
        "profile_exists": profile.exists(),
        "config": cfg.to_dict(),
        "permissions": store.check_permissions(),
        "cdp": cdp_info,
        "transcribe_ready": transcribe_env.ready,
        "transcribe": transcribe_info,
    }
    rl = write_guard_info["rate_limit"]
    lines = [
        f"xhs-cli {__version__}（默认只读 / 低频审慎写）",
        f"配置目录: {store.config_dir}",
        f"配置文件: {store.config_file}（{'存在' if store.exists() else '不存在'}）",
        f"追踪博主: {len(bloggers)} 位（bloggers.json {'存在' if store.bloggers_exists() else '不存在'}）",
        f"浏览器 profile: {profile}（{'存在' if profile.exists() else '不存在'}）",
        f"写操作护栏: 步间延迟 {write_guard_info['delay_range_sec'][0]}-{write_guard_info['delay_range_sec'][1]}s  "
        f"冷却 {int(rl['cooldown_sec'])}s  近1h {rl['used_last_hour']}/{rl['max_per_hour']}  "
        f"近24h {rl['used_last_day']}/{rl['max_per_day']}（均需 --yes，支持 --dry-run）",
    ]
    if transcribe_env.ready:
        lines.append(
            f"视频转写: 就绪  ffmpeg={transcribe_info['ffmpeg']}  "
            f"whisper={transcribe_info['whisper']}  模型={transcribe_info['model']}"
        )
    else:
        missing = "、".join(transcribe_info["missing"])
        lines.append(f"视频转写: 未就绪（缺少 {missing}）")
        if transcribe_info["hint"]:
            lines.append(f"转写提示: {transcribe_info['hint']}")
    if cdp_info.get("connected"):
        lines.append(
            f"CDP: 可达  浏览器 {cdp_info.get('browser') or '-'}  "
            f"标签页 {cdp_info.get('tabs')}  小红书标签页 {len(cdp_info.get('xhs_tabs') or [])}  "
            f"登录态 {cdp_info.get('xhs_tab_logged_in')}"
        )
    elif cdp_info.get("skipped"):
        lines.append("CDP: 已跳过（--offline）")
    else:
        lines.append(f"CDP: 不可达（{cdp_url}）")
        hint = str(cdp_info.get("hint") or "")
        if hint:
            lines.append("下一步: " + hint.splitlines()[0])
        lines.append("       执行 'xhs-cli auth login' 可一键拉起浏览器并等待扫码登录。")
    lines.append(READ_ONLY_STATEMENT)
    return Result(data=data, text="\n".join(lines), warnings=warnings)


def cmd_config_show(args: argparse.Namespace) -> Result:
    store = build_store(args)
    cfg = store.load_config()
    warnings = store.permission_warnings() + list(cfg.warnings)
    data = {
        "config_dir": str(store.config_dir),
        "config_file": str(store.config_file),
        "config_exists": store.exists(),
        "config": cfg.to_dict(),
        "stores_secrets": False,
        "permissions": store.check_permissions(),
    }
    text = "\n".join(
        [
            f"配置目录: {store.config_dir}",
            f"配置文件: {store.config_file}（{'存在' if store.exists() else '不存在'}）",
            f"cdp_url: {cfg.cdp_url}",
            f"min_delay / max_delay: {cfg.min_delay} / {cfg.max_delay} 秒",
            f"default_out_dir: {cfg.default_out_dir or '(未设置)'}",
            f"profile_dir: {cfg.profile_dir or '(默认 ~/.config/xhs-cli/chrome-profile)'}",
            f"transcribe: {'开启' if cfg.transcribe else '关闭'}",
            f"ffmpeg_bin: {cfg.ffmpeg_bin or '(自动探测)'}",
            f"whisper_bin: {cfg.whisper_bin or '(自动探测)'}",
            f"whisper_model: {cfg.whisper_model or '(自动探测)'}",
            f"whisper_lang: {cfg.whisper_lang}",
            "本文件不保存任何 Cookie / Token / 账号信息。",
        ]
    )
    return Result(data=data, text=text, warnings=warnings)


def cmd_config_set(args: argparse.Namespace) -> Result:
    updates: dict[str, Any] = {}
    if args.cdp_url:
        updates["cdp_url"] = args.cdp_url
    if args.min_delay is not None:
        updates["min_delay"] = args.min_delay
    if args.max_delay is not None:
        updates["max_delay"] = args.max_delay
    if args.out_dir is not None:
        updates["default_out_dir"] = args.out_dir
    if args.profile_dir is not None:
        updates["profile_dir"] = args.profile_dir
    if args.transcribe is not None:
        updates["transcribe"] = bool(args.transcribe)
    if args.ffmpeg_bin is not None:
        updates["ffmpeg_bin"] = args.ffmpeg_bin
    if args.whisper_bin is not None:
        updates["whisper_bin"] = args.whisper_bin
    if args.whisper_model is not None:
        updates["whisper_model"] = args.whisper_model
    if args.whisper_lang is not None:
        updates["whisper_lang"] = args.whisper_lang
    if not updates:
        raise InvalidArgumentError(
            "未提供任何配置项：请使用 --cdp-url / --min-delay / --max-delay / --out-dir / "
            "--profile-dir / --transcribe / --ffmpeg-bin / --whisper-bin / --whisper-model / --whisper-lang。"
        )
    store = build_store(args)
    cfg = store.save_config(updates)
    warnings = store.permission_warnings() + list(cfg.warnings)
    data = {
        "updated": sorted(updates),
        "config_file": str(store.config_file),
        "config": cfg.to_dict(),
        "stores_secrets": False,
    }
    text = "\n".join(
        [f"已写入 {store.config_file}"]
        + [f"{key}: {cfg.to_dict()[key]}" for key in sorted(updates)]
    )
    return Result(data=data, text=text, warnings=warnings)


def cmd_auth_login(args: argparse.Namespace) -> Result:
    store = build_store(args)
    cfg = store.load_config()
    warnings = store.permission_warnings() + list(cfg.warnings)
    port = int(args.port) if args.port else cdp_port(cfg.cdp_url)
    if not 1 <= port <= 65535:
        raise InvalidArgumentError(f"调试端口无效：{port}")
    cdp_url = normalize_cdp_url(f"http://127.0.0.1:{port}")
    profile_dir = store.ensure_profile_dir(cfg)
    browser = detect_browser(args.browser)
    client = CDPClient(cdp_url, timeout=args.cdp_timeout)

    process = None
    reused = False
    try:
        client.version()
        reused = True
        warnings.append(f"{cdp_url} 已有 CDP 实例在运行，直接复用，未新建浏览器窗口。")
    except XhsCliError:
        process = launch_browser(browser, port=port, profile_dir=profile_dir, url=EXPLORE_URL)

    print(
        f"等待小红书登录（最长 {args.timeout} 秒）：请在浏览器窗口扫码或点击登录。",
        file=sys.stderr,
    )
    deadline = time.monotonic() + float(args.timeout)
    state: dict[str, Any] = {}
    logged_in = False
    while True:
        try:
            state = _login_state(client)
            if state.get("logged_in"):
                logged_in = True
                break
        except XhsCliError:
            pass
        if time.monotonic() >= deadline:
            break
        time.sleep(LOGIN_POLL_INTERVAL)

    if not logged_in:
        if process is not None and not args.keep_open:
            stop_browser(process)
        raise AuthRequiredError(f"{args.timeout} 秒内未检测到登录成功。", hint=LOGIN_HINT)

    store.save_config({"cdp_url": cdp_url})
    kept_open = bool(args.keep_open)
    closed = False
    if process is not None and not kept_open:
        closed = stop_browser(process)

    data = {
        "logged_in": True,
        "reused_existing_cdp": reused,
        "browser": str(browser),
        "port": port,
        "cdp_url": cdp_url,
        "profile_dir": str(profile_dir),
        "user_id": str(state.get("sidebar_user_id") or state.get("user_id") or ""),
        "kept_open": kept_open,
        "browser_closed": closed,
        "config_file": str(store.config_file),
        "permissions": store.check_permissions(),
    }
    window = (
        "保持打开（可立即只读抓取）"
        if kept_open or reused
        else "已安全关闭（登录态保留在 profile 中）"
    )
    text = "\n".join(
        [
            "已检测到小红书登录态。",
            f"浏览器: {browser}",
            f"CDP: {cdp_url}",
            f"profile: {profile_dir}（0700，登录态持久化）",
            f"当前账号 ID: {data['user_id'] or '-'}",
            f"浏览器窗口: {window}",
            "下一步: xhs-cli doctor --json",
        ]
    )
    return Result(data=data, text=text, warnings=warnings)


def cmd_auth_status(args: argparse.Namespace) -> Result:
    store = build_store(args)
    cfg = store.load_config()
    warnings = store.permission_warnings() + list(cfg.warnings)
    profile = store.profile_path(cfg)
    cdp_url = resolve_cdp_url(args, cfg)
    cdp_info: dict[str, Any] = {"url": cdp_url, "connected": False}
    logged_in: bool | None = None

    client = CDPClient(cdp_url, timeout=args.cdp_timeout)
    try:
        version = client.version()
        cdp_info.update(
            {
                "connected": True,
                "browser": str(version.get("Browser") or ""),
                "protocol_version": str(version.get("Protocol-Version") or ""),
            }
        )
        try:
            logged_in = bool(_login_state(client).get("logged_in"))
        except XhsCliError:
            logged_in = None
    except XhsCliError as exc:
        cdp_info.update({"connected": False, "error": exc.to_dict(), "hint": exc.hint or CDP_HINT})

    data = {
        "profile_dir": str(profile),
        "profile_exists": profile.exists(),
        "cdp_url": cdp_url,
        "cdp": cdp_info,
        "logged_in": logged_in,
        "browser_detected": _detected_browser(),
        "permissions": store.check_permissions(),
        "read_only": True,
    }
    lines = [
        f"浏览器 profile: {profile}（{'存在' if profile.exists() else '不存在'}）",
        f"CDP: {cdp_url}（{'可达' if cdp_info.get('connected') else '不可达'}）",
        f"登录态: {'已登录' if logged_in else ('未知' if logged_in is None else '未登录')}",
        f"检测到的浏览器: {data['browser_detected'] or '(未找到)'}",
    ]
    if not cdp_info.get("connected"):
        lines.append("下一步: xhs-cli auth login")
    return Result(data=data, text="\n".join(lines), warnings=warnings)


def cmd_auth_logout(args: argparse.Namespace) -> Result:
    if not args.yes:
        raise InvalidArgumentError(
            "清理本地浏览器 profile 不可逆：请加 --yes 确认。",
            hint="xhs-cli auth logout --yes",
        )
    store = build_store(args)
    cfg = store.load_config()
    profile = store.profile_path(cfg)
    if not profile.exists():
        return Result(
            data={"removed": False, "path": str(profile)},
            text=f"profile 不存在：{profile}",
        )

    resolved = profile.resolve()
    config_root = store.config_dir.resolve()
    if resolved == config_root or config_root not in resolved.parents:
        raise ConfigError(
            f"拒绝删除配置目录之外的路径：{resolved}",
            hint="profile_dir 指向了配置目录之外，请手动清理。",
        )

    warnings = store.permission_warnings()
    try:
        client = CDPClient(resolve_cdp_url(args, cfg), timeout=args.cdp_timeout)
        client.version()
    except XhsCliError:
        pass
    else:
        warnings.append("检测到 CDP 仍在运行：建议先关闭使用该 profile 的浏览器再清理。")

    shutil.rmtree(resolved)
    data = {"removed": True, "path": str(resolved)}
    return Result(data=data, text=f"已删除 {resolved}", warnings=warnings)


def cmd_following(args: argparse.Namespace) -> Result:
    limit = _limit(args.limit, maximum=500)
    scraper = build_scraper(args)
    payload = scraper.fetch_following(limit=limit)
    items = payload.get("items") or []
    data: dict[str, Any] = {
        "user_id": str(payload.get("user_id") or ""),
        "count": len(items),
        "items": items,
    }
    if args.out:
        data["out"] = str(_write_listing(args.out, data, _following_markdown(items)))
    rows = [
        [
            str(item.get("name") or "-"),
            "是" if item.get("starred") else "否",
            str(item.get("user_id") or "-"),
            str(item.get("desc") or ""),
        ]
        for item in items
    ]
    text = (
        f"关注列表（{len(items)} 位）\n"
        + _table(["昵称", "星标", "用户 ID", "简介"], rows, max_widths=[20, 6, 26, 40])
        if items
        else "关注列表为空。"
    )
    return Result(data=data, text=text)


def cmd_blogger(args: argparse.Namespace) -> Result:
    user_id, _ = normalize_user_target(args.target)
    limit = _limit(args.limit, maximum=200)
    comments = _comments(args.comments)
    cfg = build_store(args).load_config()
    transcribe_enabled = _resolve_transcribe_enabled(args, cfg)
    scraper = build_scraper(args)
    payload = scraper.fetch_blogger(
        user_id, limit=limit, details=not args.no_details, comments=comments
    )
    warnings = list(payload.get("warnings") or [])
    notes = payload.get("notes") or []
    transcribed = 0
    if transcribe_enabled:
        if args.no_details:
            warnings.append("--no-details 模式下无法提取视频直链，已跳过离线转写。")
        else:
            env = _build_transcribe_env(args, cfg)
            notes, t_warnings, transcribed = _maybe_transcribe_notes(notes, True, env)
            warnings.extend(t_warnings)
    written: list[str] = []
    skipped = 0
    out_dir = Path(args.out_dir).expanduser() if args.out_dir else None
    if out_dir is not None:
        for note in notes:
            result = write_note(out_dir, note)
            if result.skipped:
                skipped += 1
            else:
                written.append(str(result.path))
    profile = payload.get("profile") or {}
    data: dict[str, Any] = {
        "user": profile,
        "count": len(notes),
        "notes": notes,
        "written": written,
        "written_count": len(written),
        "skipped": skipped,
        "transcribed": transcribed,
    }
    if out_dir is not None:
        data["out_dir"] = str(out_dir)
    stats = "  ".join(str(item) for item in (profile.get("stats") or []))
    lines = [
        f"{profile.get('name') or '(无昵称)'}  小红书号 {profile.get('red_id') or '-'}  "
        f"{profile.get('ip_location') or ''}".rstrip(),
        f"主页: {profile.get('url') or ''}",
    ]
    if profile.get("desc"):
        lines.append(f"简介: {profile['desc']}")
    if stats:
        lines.append(f"统计: {stats}")
    lines.append(f"笔记（{len(notes)} 篇）")
    if notes:
        lines.append(_note_table(notes))
    if transcribed:
        lines.append(f"已离线转写 {transcribed} 篇视频口播笔记")
    if out_dir is not None:
        lines.append(f"已写入 {len(written)} 个文件，跳过 {skipped} 个已存在笔记，目录 {out_dir}")
    return Result(data=data, text="\n".join(lines), warnings=warnings)


def cmd_note(args: argparse.Namespace) -> Result:
    note_id, navigate_url = normalize_note_target(args.target)
    comments = _comments(args.comments)
    cfg = build_store(args).load_config()
    transcribe_enabled = _resolve_transcribe_enabled(args, cfg)
    scraper = build_scraper(args)
    note = scraper.fetch_note(note_id, url=navigate_url, comments=comments)
    warnings: list[str] = []
    if transcribe_enabled:
        env = _build_transcribe_env(args, cfg)
        notes, t_warnings, _count = _maybe_transcribe_notes([note], True, env)
        note = notes[0]
        warnings.extend(t_warnings)
    data: dict[str, Any] = {"note": note}
    if args.out:
        path = Path(args.out).expanduser()
        atomic_write_text(path, render_note_markdown(note))
        data["out"] = str(path)
    return Result(data=data, text=_note_text(note), warnings=warnings)


def cmd_fav(args: argparse.Namespace) -> Result:
    limit = _limit(args.limit, maximum=200)
    scraper = build_scraper(args)
    payload = scraper.fetch_tab(args.tab, limit=limit)
    items = payload.get("items") or []
    data = {
        "user_id": str(payload.get("user_id") or ""),
        "tab": args.tab,
        "count": len(items),
        "items": items,
    }
    text = (
        f"{args.tab}（{len(items)} 条）\n" + _note_table(items) if items else f"{args.tab} 列表为空。"
    )
    return Result(data=data, text=text)


def cmd_search(args: argparse.Namespace) -> Result:
    keyword = (args.keyword or "").strip()
    if not keyword:
        raise InvalidArgumentError("搜索关键词不能为空。")
    limit = _limit(args.limit, maximum=200)
    scraper = build_scraper(args)
    payload = scraper.search(keyword, limit=limit)
    items = payload.get("items") or []
    data = {"keyword": keyword, "count": len(items), "items": items}
    text = (
        f"关键词「{keyword}」（{len(items)} 条）\n" + _note_table(items)
        if items
        else f"关键词「{keyword}」没有结果。"
    )
    return Result(data=data, text=text)


def cmd_track_list(args: argparse.Namespace) -> Result:
    store = build_store(args)
    bloggers = store.load_bloggers()
    data = {"file": str(store.bloggers_file), "count": len(bloggers), "bloggers": bloggers}
    rows = [
        [
            str(item.get("id") or "-"),
            str(item.get("name") or "-"),
            ",".join(item.get("tags") or []),
            str(item.get("last_sync_at") or "-"),
            str(len(item.get("seen_note_ids") or [])),
        ]
        for item in bloggers
    ]
    text = (
        f"追踪博主（{len(bloggers)} 位）\n"
        + _table(["用户 ID", "名称", "标签", "上次同步", "已见笔记"], rows, max_widths=[26, 18, 20, 26, 10])
        if bloggers
        else "追踪列表为空：用 'xhs-cli track add <url_or_id> --name NAME' 添加。"
    )
    return Result(data=data, text=text)


def cmd_track_add(args: argparse.Namespace) -> Result:
    user_id, url = normalize_user_target(args.target)
    name = (args.name or "").strip()
    if not name:
        raise InvalidArgumentError("--name 不能为空。")
    tags = [part.strip() for part in (args.tags or "").split(",") if part.strip()]
    store = build_store(args)
    bloggers = store.load_bloggers()
    record = new_blogger_record(
        user_id=user_id, name=name, url=url, tags=tags, note=args.note or ""
    )
    updated, stored, created = upsert_blogger(bloggers, record)
    path = store.save_bloggers(updated)
    data = {
        "created": created,
        "blogger": stored,
        "count": len(updated),
        "file": str(path),
    }
    action = "已添加" if created else "已更新"
    text = f"{action} {stored['name']}（{stored['id']}），共 {len(updated)} 位追踪博主。"
    return Result(data=data, text=text)


def cmd_track_remove(args: argparse.Namespace) -> Result:
    store = build_store(args)
    bloggers = store.load_bloggers()
    updated, removed = remove_blogger(bloggers, args.target)
    if removed is None:
        raise NotFoundError(
            f"追踪列表中没有 {args.target!r}。",
            hint="支持用户 ID 或名称（名称不区分大小写）；用 'xhs-cli track list' 查看。",
        )
    path = store.save_bloggers(updated)
    data = {"removed": removed, "count": len(updated), "file": str(path)}
    text = f"已移除 {removed['name']}（{removed['id']}），剩余 {len(updated)} 位。"
    return Result(data=data, text=text)


def cmd_track_sync(args: argparse.Namespace) -> Result:
    store = build_store(args)
    cfg = store.load_config()
    stored = store.load_bloggers()
    selected = stored
    if args.only:
        target = find_blogger(stored, args.only)
        if target is None:
            raise NotFoundError(
                f"追踪列表中没有 {args.only!r}。", hint="用 'xhs-cli track list' 查看可用的 ID 或名称。"
            )
        selected = [target]
    if not selected:
        raise InvalidArgumentError(
            "追踪列表为空。", hint="先执行 'xhs-cli track add <url_or_id> --name NAME'。"
        )

    limit = _limit(args.limit, maximum=200)
    out_raw = args.out_dir or cfg.default_out_dir
    if not out_raw and not args.dry_run:
        raise InvalidArgumentError(
            "未指定输出目录。",
            hint="使用 --out-dir DIR，或执行 'xhs-cli config set --out-dir DIR'。",
        )
    out_dir = Path(out_raw).expanduser() if out_raw else None
    transcribe_enabled = _resolve_transcribe_enabled(args, cfg)
    transcribe_env = _build_transcribe_env(args, cfg) if transcribe_enabled else None
    missing_env_warned = False
    scraper = build_scraper(args)

    warnings: list[str] = []
    results: list[dict[str, Any]] = []
    for blogger in selected:
        entry: dict[str, Any] = {
            "id": blogger["id"],
            "name": blogger["name"],
            "fetched": 0,
            "new_ids": [],
            "written": [],
            "skipped": 0,
            "transcribed": 0,
        }
        try:
            payload = scraper.fetch_blogger(
                blogger["id"], limit=limit, details=True, comments=DEFAULT_SYNC_COMMENTS
            )
        except XhsCliError as exc:
            entry["error"] = exc.to_dict()
            warnings.append(f"博主 {blogger['name']}（{blogger['id']}）同步失败（{exc.code}）：{exc}")
            results.append(entry)
            continue

        warnings.extend(payload.get("warnings") or [])
        profile = payload.get("profile") or {}
        author_dir = safe_filename(str(profile.get("name") or blogger["name"]))
        seen = set(blogger.get("seen_note_ids") or [])
        notes = payload.get("notes") or []
        entry["fetched"] = len(notes)
        for note in notes:
            note_id = str(note.get("note_id") or "")
            if not note_id or note_id in seen:
                entry["skipped"] += 1
                continue
            if out_dir is not None and note_id in existing_note_files(out_dir / author_dir):
                entry["skipped"] += 1
                seen.add(note_id)
                entry["new_ids"].append(note_id)
                continue
            if args.dry_run:
                planned = (
                    str(out_dir / author_dir / note_filename(note)) if out_dir else note_id
                )
                entry["written"].append(planned)
                entry["new_ids"].append(note_id)
                continue
            assert out_dir is not None
            if transcribe_enabled and transcribe_env is not None and is_video_note(note):
                if not transcribe_env.ready:
                    if not missing_env_warned:
                        warnings.append(
                            f"离线转写环境未就绪，已跳过视频口播转写：{transcribe_env.install_hint()}"
                        )
                        missing_env_warned = True
                else:
                    note, t_warning = transcribe_note(note, transcribe_env)
                    if t_warning:
                        warnings.append(t_warning)
                    elif str(note.get("transcript") or "").strip():
                        entry["transcribed"] += 1
            result = write_note(out_dir, note, subdir=author_dir)
            entry["written"].append(str(result.path))
            entry["new_ids"].append(note_id)
            seen.add(note_id)
        results.append(entry)

    if not args.dry_run:
        stamp = now_iso()
        by_id = {item["id"]: item for item in stored}
        for entry in results:
            if "error" in entry:
                continue
            record = by_id.get(entry["id"])
            if record is None:
                continue
            merged = set(record.get("seen_note_ids") or []) | set(entry["new_ids"])
            record["seen_note_ids"] = sorted(merged)
            record["last_sync_at"] = stamp
        store.save_bloggers(list(by_id.values()))

    written_total = sum(len(entry["written"]) for entry in results)
    skipped_total = sum(int(entry["skipped"]) for entry in results)
    transcribed_total = sum(int(entry["transcribed"]) for entry in results)
    data = {
        "dry_run": bool(args.dry_run),
        "out_dir": str(out_dir) if out_dir else "",
        "count": len(results),
        "written": written_total,
        "skipped": skipped_total,
        "transcribed": transcribed_total,
        "results": results,
    }
    rows = [
        [
            str(entry["name"]),
            str(entry["id"]),
            str(entry["fetched"]),
            str(len(entry["written"])),
            str(entry["skipped"]),
            "失败" if "error" in entry else "成功",
        ]
        for entry in results
    ]
    prefix = "试运行（未写文件、未更新 bloggers.json）" if args.dry_run else "同步完成"
    text = f"{prefix}：{len(results)} 位博主，新写入 {written_total} 篇，跳过 {skipped_total} 篇\n" + _table(
        ["名称", "用户 ID", "抓取", "写入", "跳过", "状态"], rows, max_widths=[18, 26, 8, 8, 8, 8]
    )
    return Result(data=data, text=text, warnings=warnings)


# --------------------------------------------------------------- write commands


def _write_guard_preview(args: argparse.Namespace, cfg: Any) -> dict[str, Any]:
    throttle = build_write_throttle(args, cfg)
    limiter = build_write_limiter(args)
    return {
        "delay_range_sec": [throttle.min_delay, throttle.max_delay],
        "delay_floor_sec": WRITE_MIN_DELAY_FLOOR,
        "requires_yes": True,
        "supports_dry_run": True,
        "draft_only_never_publish": True,
        "rate_limit": limiter.status(),
    }


def _cmd_note_toggle(args: argparse.Namespace, *, kind: str) -> Result:
    note_id, navigate_url = normalize_note_target(args.target)
    undo = bool(getattr(args, "undo", False))
    action = f"un{kind}" if undo else kind
    label_map = {
        "like": "点赞",
        "unlike": "取消点赞",
        "collect": "收藏",
        "uncollect": "取消收藏",
    }
    label = label_map[action]
    cfg = build_store(args).load_config()
    guard = _write_guard_preview(args, cfg)
    warnings = require_write_confirmation(
        dry_run=bool(args.dry_run), yes=bool(args.yes), action=label
    )
    if args.dry_run:
        data: dict[str, Any] = {
            "action": action,
            "note_id": note_id,
            "url": navigate_url,
            "undo": undo,
            "dry_run": True,
            "executed": False,
            "write_guard": guard,
        }
        text = (
            f"[预览] {label}笔记 {note_id}（{navigate_url}）\n"
            f"未连接 CDP、未执行写入。确认执行请去掉 --dry-run 并加上 --yes。"
        )
        return Result(data=data, text=text, warnings=warnings)

    writer = build_writer(args)
    outcome = (
        writer.like(note_id, url=navigate_url, undo=undo)
        if kind == "like"
        else writer.collect(note_id, url=navigate_url, undo=undo)
    )
    outcome["dry_run"] = False
    outcome["undo"] = undo
    if outcome.get("already_in_state"):
        text = f"笔记 {note_id} 已处于目标状态（{label}），未重复点击。"
    else:
        text = f"已完成{label}：笔记 {note_id}（active={outcome.get('active')}）。"
    return Result(data=outcome, text=text, warnings=warnings)


def cmd_like(args: argparse.Namespace) -> Result:
    return _cmd_note_toggle(args, kind="like")


def cmd_collect(args: argparse.Namespace) -> Result:
    return _cmd_note_toggle(args, kind="collect")


def cmd_follow(args: argparse.Namespace) -> Result:
    user_id, target_url = normalize_user_target(args.target)
    undo = bool(getattr(args, "undo", False))
    action = "unfollow" if undo else "follow"
    label = "取消关注" if undo else "关注"
    cfg = build_store(args).load_config()
    guard = _write_guard_preview(args, cfg)
    warnings = require_write_confirmation(
        dry_run=bool(args.dry_run), yes=bool(args.yes), action=label
    )
    if args.dry_run:
        data: dict[str, Any] = {
            "action": action,
            "user_id": user_id,
            "url": target_url,
            "undo": undo,
            "dry_run": True,
            "executed": False,
            "write_guard": guard,
        }
        text = (
            f"[预览] {label}用户 {user_id}（{target_url}）\n"
            f"未连接 CDP、未执行写入。确认执行请去掉 --dry-run 并加上 --yes。"
        )
        return Result(data=data, text=text, warnings=warnings)

    writer = build_writer(args)
    outcome = writer.follow(user_id, url=target_url, undo=undo)
    outcome["dry_run"] = False
    outcome["undo"] = undo
    if outcome.get("already_in_state"):
        text = f"用户 {user_id} 已处于目标状态（{label}），未重复点击。"
    else:
        text = f"已完成{label}：用户 {user_id}（following={outcome.get('following')}）。"
    return Result(data=outcome, text=text, warnings=warnings)


def cmd_comment(args: argparse.Namespace) -> Result:
    note_id, navigate_url = normalize_note_target(args.target)
    clean_text = validate_comment_text(args.text)
    cfg = build_store(args).load_config()
    guard = _write_guard_preview(args, cfg)
    warnings = require_write_confirmation(
        dry_run=bool(args.dry_run), yes=bool(args.yes), action="发表评论"
    )
    if args.dry_run:
        data: dict[str, Any] = {
            "action": "comment",
            "note_id": note_id,
            "url": navigate_url,
            "text": clean_text,
            "text_length": len(clean_text),
            "dry_run": True,
            "executed": False,
            "write_guard": guard,
        }
        text = (
            f"[预览] 评论笔记 {note_id}（{navigate_url}）\n"
            f"内容（{len(clean_text)} 字）：{clean_text}\n"
            f"未连接 CDP、未发送评论。确认执行请去掉 --dry-run 并加上 --yes。"
        )
        return Result(data=data, text=text, warnings=warnings)

    writer = build_writer(args)
    outcome = writer.comment(note_id, clean_text, url=navigate_url)
    outcome["dry_run"] = False
    text = f"已发送评论到笔记 {note_id}（{len(clean_text)} 字）。"
    return Result(data=outcome, text=text, warnings=warnings)


def cmd_draft_create(args: argparse.Namespace) -> Result:
    clean_title, clean_body, abs_images, draft_warnings = validate_draft_inputs(
        args.title, args.body, args.image or ()
    )
    cfg = build_store(args).load_config()
    guard = _write_guard_preview(args, cfg)
    warnings = require_write_confirmation(
        dry_run=bool(args.dry_run), yes=bool(args.yes), action="创建草稿（仅存草稿、不公开发布）"
    )
    warnings.extend(draft_warnings)
    if args.dry_run:
        data: dict[str, Any] = {
            "action": "draft_create",
            "url": CREATOR_PUBLISH_URL,
            "title": clean_title,
            "body": clean_body,
            "body_length": len(clean_body),
            "images": abs_images,
            "image_count": len(abs_images),
            "draft_only": True,
            "published": False,
            "dry_run": True,
            "executed": False,
            "write_guard": guard,
        }
        text = (
            f"[预览] 在创作者中心创建草稿（仅存草稿，绝不自动发布）\n"
            f"标题：{clean_title}\n"
            f"正文：{len(clean_body)} 字  图片：{len(abs_images)} 张\n"
            f"未连接 CDP、未写入创作者中心。确认执行请去掉 --dry-run 并加上 --yes。"
        )
        return Result(data=data, text=text, warnings=warnings)

    writer = build_writer(args)
    outcome = writer.create_draft(title=clean_title, body=clean_body, images=abs_images)
    outcome["dry_run"] = False
    # Draft warnings were already collected once above.
    outcome.pop("warnings", None)
    text = (
        f"已保存草稿（未公开发布）：《{clean_title}》（正文 {len(clean_body)} 字，图片 {len(abs_images)} 张）。"
    )
    return Result(data=outcome, text=text, warnings=warnings)


# ----------------------------------------------------------------------- parser


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser; --json works before and after the subcommand."""
    json_parent = argparse.ArgumentParser(add_help=False)
    json_parent.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="输出 JSON（可放在子命令前后）",
    )

    parser = argparse.ArgumentParser(
        prog="xhs-cli",
        description="小红书本机 Chrome CDP 命令行工具：默认只读，可选低频审慎写操作（需 --yes，支持 --dry-run）。",
    )
    parser.add_argument("--json", action="store_true", default=False, help="输出 JSON")
    parser.add_argument("--cdp-url", help="Chrome CDP 地址（仅限本机 loopback，默认读配置）")
    parser.add_argument("--config-dir", help="配置目录（默认 ~/.config/xhs-cli 或 XHS_CLI_CONFIG_DIR）")
    parser.add_argument("--delay", type=float, help="固定节流延迟秒数（覆盖配置的 min/max delay）")
    parser.add_argument(
        "--cdp-timeout", type=float, default=30.0, help="单次 CDP 请求超时秒数（默认 30）"
    )
    parser.add_argument("--version", action="version", version=f"xhs-cli {__version__}")
    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND")

    doctor = subparsers.add_parser("doctor", parents=[json_parent], help="环境、权限与连通性自检")
    doctor.add_argument("--offline", action="store_true", help="不连接 CDP，只检查本地配置与权限")
    doctor.set_defaults(handler=cmd_doctor)

    config = subparsers.add_parser("config", parents=[json_parent], help="查看或更新本地配置")
    config_sub = config.add_subparsers(dest="action", metavar="ACTION")
    config_show = config_sub.add_parser("show", parents=[json_parent], help="查看当前配置")
    config_show.set_defaults(handler=cmd_config_show)
    config_set = config_sub.add_parser("set", parents=[json_parent], help="更新配置")
    config_set.add_argument("--cdp-url", help="Chrome CDP 地址（仅限本机 loopback）")
    config_set.add_argument("--min-delay", type=float, help="最小节流延迟秒数")
    config_set.add_argument("--max-delay", type=float, help="最大节流延迟秒数")
    config_set.add_argument("--out-dir", help="track sync 默认输出目录")
    config_set.add_argument("--profile-dir", help="auth login 使用的浏览器 profile 目录")
    config_set.add_argument(
        "--transcribe",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="默认开启或关闭视频口播离线转写",
    )
    config_set.add_argument("--ffmpeg-bin", help="指定 ffmpeg 可执行文件路径（留空恢复自动探测）")
    config_set.add_argument("--whisper-bin", help="指定 whisper.cpp 可执行文件路径（留空恢复自动探测）")
    config_set.add_argument("--whisper-model", help="指定 whisper ggml 模型路径（留空恢复自动探测）")
    config_set.add_argument("--whisper-lang", help="指定 whisper 离线转写语言代码（默认 zh）")
    config_set.set_defaults(handler=cmd_config_set)

    auth = subparsers.add_parser("auth", parents=[json_parent], help="浏览器登录态管理")
    auth_sub = auth.add_subparsers(dest="action", metavar="ACTION")
    auth_login = auth_sub.add_parser("login", parents=[json_parent], help="拉起浏览器并等待扫码登录")
    auth_login.add_argument("--browser", help="浏览器可执行文件路径（默认自动检测）")
    auth_login.add_argument("--port", type=int, help="调试端口（默认取配置中的 cdp_url 端口）")
    auth_login.add_argument(
        "--timeout", type=float, default=180.0, help="等待登录的最长秒数（默认 180）"
    )
    auth_login.add_argument("--keep-open", action="store_true", help="登录成功后保持浏览器窗口打开")
    auth_login.set_defaults(handler=cmd_auth_login)
    auth_status = auth_sub.add_parser("status", parents=[json_parent], help="查看 profile 与登录态")
    auth_status.set_defaults(handler=cmd_auth_status)
    auth_logout = auth_sub.add_parser("logout", parents=[json_parent], help="清理本地浏览器 profile")
    auth_logout.add_argument("--yes", action="store_true", help="确认删除本地 profile")
    auth_logout.set_defaults(handler=cmd_auth_logout)

    following = subparsers.add_parser("following", parents=[json_parent], help="导出关注博主清单")
    following.add_argument("--limit", type=int, default=50, help="最多导出条数，1-500（默认 50）")
    following.add_argument("--out", help="写入文件（.json 为 JSON，其余为 Markdown）")
    following.set_defaults(handler=cmd_following)

    blogger = subparsers.add_parser("blogger", parents=[json_parent], help="博主档案与近期笔记")
    blogger.add_argument("target", help="24 位十六进制用户 ID 或 /user/profile/<id> 链接")
    blogger.add_argument("--limit", type=int, default=10, help="笔记条数，1-200（默认 10）")
    blogger.add_argument("--out-dir", help="把每篇笔记写成 Markdown 的目录")
    blogger.add_argument("--no-details", action="store_true", help="只抓卡片列表，不打开笔记详情")
    blogger.add_argument("--comments", type=int, default=5, help="每篇笔记的热评条数，0-50（默认 5）")
    blogger.add_argument(
        "--transcribe",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="使用本机 ffmpeg + whisper.cpp 离线转写视频口播笔记（覆盖配置）",
    )
    blogger.add_argument("--whisper-lang", help="离线转写语言代码（默认 zh）")
    blogger.set_defaults(handler=cmd_blogger)

    note = subparsers.add_parser("note", parents=[json_parent], help="单篇笔记详情")
    note.add_argument("target", help="24 位十六进制笔记 ID 或 /explore/<id> 链接")
    note.add_argument("--comments", type=int, default=5, help="热评条数，0-50（默认 5）")
    note.add_argument("--out", help="写入单个 Markdown 文件")
    note.add_argument(
        "--transcribe",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="使用本机 ffmpeg + whisper.cpp 离线转写视频口播（覆盖配置）",
    )
    note.add_argument("--whisper-lang", help="离线转写语言代码（默认 zh）")
    note.set_defaults(handler=cmd_note)

    fav = subparsers.add_parser("fav", parents=[json_parent], help="收藏 / 赞过 / 浏览记录")
    fav.add_argument(
        "--tab",
        default="fav",
        choices=sorted(("fav", "liked", "history")),
        help="fav=收藏，liked=赞过，history=浏览记录（默认 fav）",
    )
    fav.add_argument("--limit", type=int, default=20, help="条数，1-200（默认 20）")
    fav.set_defaults(handler=cmd_fav)

    search = subparsers.add_parser("search", parents=[json_parent], help="按关键词只读检索笔记")
    search.add_argument("keyword", help="搜索关键词")
    search.add_argument("--limit", type=int, default=20, help="条数，1-200（默认 20）")
    search.set_defaults(handler=cmd_search)

    track = subparsers.add_parser("track", parents=[json_parent], help="本地私密追踪博主")
    track_sub = track.add_subparsers(dest="action", metavar="ACTION")
    track_list = track_sub.add_parser("list", parents=[json_parent], help="列出追踪博主")
    track_list.set_defaults(handler=cmd_track_list)
    track_add = track_sub.add_parser("add", parents=[json_parent], help="添加或更新博主")
    track_add.add_argument("target", help="24 位十六进制用户 ID 或 /user/profile/<id> 链接")
    track_add.add_argument("--name", help="博主名称（必填）")
    track_add.add_argument("--tags", help="逗号分隔标签，如 t1,t2")
    track_add.add_argument("--note", help="备注")
    track_add.set_defaults(handler=cmd_track_add)
    track_remove = track_sub.add_parser("remove", parents=[json_parent], help="移除博主")
    track_remove.add_argument("target", help="用户 ID 或名称")
    track_remove.set_defaults(handler=cmd_track_remove)
    track_sync = track_sub.add_parser("sync", parents=[json_parent], help="按低频延迟同步新帖")
    track_sync.add_argument("--out-dir", help="Markdown 输出目录（默认读配置的 default_out_dir）")
    track_sync.add_argument("--limit", type=int, default=10, help="每位博主抓取条数，1-200（默认 10）")
    track_sync.add_argument("--only", help="只同步指定博主（用户 ID 或名称）")
    track_sync.add_argument("--dry-run", action="store_true", help="只报告计划，不写文件、不更新状态")
    track_sync.add_argument(
        "--transcribe",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="对新同步的视频口播笔记执行本机离线转写（覆盖配置）",
    )
    track_sync.add_argument("--whisper-lang", help="离线转写语言代码（默认 zh）")
    track_sync.set_defaults(handler=cmd_track_sync)

    like = subparsers.add_parser("like", parents=[json_parent], help="点赞或取消点赞单篇笔记（低频写，需 --yes）")
    like.add_argument("target", help="24 位十六进制笔记 ID 或 /explore/<id> 链接")
    like.add_argument("--undo", action="store_true", help="取消点赞")
    like.add_argument("--dry-run", action="store_true", help="仅预览计划，不连接 CDP、不写入")
    like.add_argument("--yes", action="store_true", help="显式确认执行真实写入")
    like.set_defaults(handler=cmd_like)

    collect = subparsers.add_parser(
        "collect", parents=[json_parent], help="收藏或取消收藏单篇笔记（低频写，需 --yes）"
    )
    collect.add_argument("target", help="24 位十六进制笔记 ID 或 /explore/<id> 链接")
    collect.add_argument("--undo", action="store_true", help="取消收藏")
    collect.add_argument("--dry-run", action="store_true", help="仅预览计划，不连接 CDP、不写入")
    collect.add_argument("--yes", action="store_true", help="显式确认执行真实写入")
    collect.set_defaults(handler=cmd_collect)

    follow = subparsers.add_parser(
        "follow", parents=[json_parent], help="关注或取消关注单个用户（低频写，需 --yes）"
    )
    follow.add_argument("target", help="24 位十六进制用户 ID 或 /user/profile/<id> 链接")
    follow.add_argument("--undo", action="store_true", help="取消关注")
    follow.add_argument("--dry-run", action="store_true", help="仅预览计划，不连接 CDP、不写入")
    follow.add_argument("--yes", action="store_true", help="显式确认执行真实写入")
    follow.set_defaults(handler=cmd_follow)

    comment = subparsers.add_parser(
        "comment", parents=[json_parent], help="在单篇笔记发表评论（低频写，需 --yes）"
    )
    comment.add_argument("target", help="24 位十六进制笔记 ID 或 /explore/<id> 链接")
    comment.add_argument("--text", required=True, help="评论正文（1-1000 字）")
    comment.add_argument("--dry-run", action="store_true", help="仅预览计划，不连接 CDP、不写入")
    comment.add_argument("--yes", action="store_true", help="显式确认执行真实写入")
    comment.set_defaults(handler=cmd_comment)

    draft = subparsers.add_parser(
        "draft", parents=[json_parent], help="创作者中心草稿管理（仅存草稿，绝不自动公开发布）"
    )
    draft_sub = draft.add_subparsers(dest="action", metavar="ACTION")
    draft_create = draft_sub.add_parser(
        "create", parents=[json_parent], help="在创作者中心填表并仅保存为草稿（需 --yes）"
    )
    draft_create.add_argument("--title", required=True, help="草稿标题")
    draft_create.add_argument("--body", required=True, help="草稿正文")
    draft_create.add_argument(
        "--image",
        action="append",
        default=[],
        help="本地图片路径（可重复传入多次，最多 18 张）",
    )
    draft_create.add_argument("--dry-run", action="store_true", help="仅预览计划，不连接 CDP、不写入")
    draft_create.add_argument("--yes", action="store_true", help="显式确认执行真实写入")
    draft_create.set_defaults(handler=cmd_draft_create)

    return parser


# ------------------------------------------------------------------------- main


def _emit_error(exc: XhsCliError, use_json: bool) -> int:
    if use_json:
        print(json.dumps({"ok": False, "error": exc.to_dict()}, ensure_ascii=False, indent=2))
    else:
        print(f"错误[{exc.code}]: {exc}", file=sys.stderr)
        if exc.hint:
            print(exc.hint, file=sys.stderr)
    return exc.exit_code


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
    action = getattr(args, "action", None)
    label = f"{command} {action}" if action else command

    try:
        result = handler(args)
    except XhsCliError as exc:
        return _emit_error(exc, use_json)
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
