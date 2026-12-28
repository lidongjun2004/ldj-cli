"""Controlled browser (CDP) content-write flows for Zhihu.

High-risk content creation (commenting on answers/articles and posting pins)
runs inside a real locally controlled Chromium page over loopback CDP instead
of reverse-engineering Zhihu's anti-bot request signatures.

Only loopback CDP endpoints (127.0.0.1) and HTTPS zhihu.com pages are allowed.
Cookie values are injected via CDP Network.setCookies and never logged.
"""

from __future__ import annotations

import json
import time
import urllib.parse
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from zhihu_cli import browser_login
from zhihu_cli.client import _ensure_zhihu_url
from zhihu_cli.config import Credentials
from zhihu_cli.errors import (
    AuthExpiredError,
    BrowserWriteError,
    InvalidArgumentError,
    RiskControlError,
)
from zhihu_cli.parsers import canonical_url

DEFAULT_WRITE_TIMEOUT = 60.0
DEFAULT_POLL_INTERVAL = 0.25

COMMENT_MAX_LENGTH = 2000
PIN_MAX_LENGTH = 1000
PINS_URL = "https://www.zhihu.com/pins"

COMMENT_OPEN_SELECTORS: tuple[str, ...] = (
    'button[aria-label*="评论"]',
    ".ContentItem-action.Button--plain",
    ".Comments-container button",
)
COMMENT_EDITOR_SELECTORS: tuple[str, ...] = (
    '.Comments-container [contenteditable="true"]',
    '.CommentEditorV2-input [contenteditable="true"]',
    '.CommentEditor-input [contenteditable="true"]',
    '[data-testid="comment-editor"] [contenteditable="true"]',
    '.public-DraftEditor-content[contenteditable="true"]',
    'textarea[placeholder*="评论"]',
    '[contenteditable="true"][role="textbox"]',
)
COMMENT_SUBMIT_SELECTORS: tuple[str, ...] = (
    '.Comments-container button[type="submit"]',
    '.CommentEditorV2-footer button.Button--primary',
    '.CommentEditor-singleButton',
    '[data-testid="comment-submit"]',
    'button.Button--primary',
)

PIN_OPEN_SELECTORS: tuple[str, ...] = (
    'button[aria-label*="发想法"]',
    '[data-testid="pin-editor-trigger"]',
    '.PinEditor-trigger',
    '.GlobalWrite-navItem',
)
PIN_EDITOR_SELECTORS: tuple[str, ...] = (
    '.PinEditor-editor [contenteditable="true"]',
    '[data-testid="pin-editor"] [contenteditable="true"]',
    '.PinEditor [contenteditable="true"]',
    '.public-DraftEditor-content[contenteditable="true"]',
    'textarea[placeholder*="想法"]',
    '[contenteditable="true"][role="textbox"]',
)
PIN_SUBMIT_SELECTORS: tuple[str, ...] = (
    '.PinEditor-footer button.Button--primary',
    '[data-testid="pin-submit"]',
    '.PinEditor button[type="submit"]',
    'button.Button--primary',
)

SUBMIT_TEXT_MATCHES: tuple[str, ...] = ("发布", "发表评论", "评论", "发送")
RISK_MARKERS: tuple[str, ...] = ("unhuman", "安全验证", "请完成验证", "人机验证")


def validate_write_text(text: str, *, kind: str, max_length: int) -> str:
    """Validate non-empty content text and enforce a reasonable length cap."""
    cleaned = (text or "").strip()
    if not cleaned:
        raise InvalidArgumentError(f"{kind}内容不能为空。")
    if len(cleaned) > max_length:
        raise InvalidArgumentError(
            f"{kind}内容长度 {len(cleaned)} 超过上限 {max_length} 字，请精简后再试。"
        )
    return cleaned


def comment_target_url(target_type: str, target_id: int) -> str:
    """Resolve the canonical Zhihu web URL for a comment target."""
    url = canonical_url(target_type, target_id)
    if not url:
        raise InvalidArgumentError(f"不支持的评论目标类型：{target_type}")
    return url


def preview_comment(
    *,
    target_type: str,
    target_id: int,
    text: str,
    cdp_url: str | None = None,
    browser: str | None = None,
    profile_dir: Path | str | None = None,
    headless: bool = False,
) -> dict[str, Any]:
    """Build a dry-run preview dict for `comment` without starting a browser."""
    cleaned = validate_write_text(text, kind="评论", max_length=COMMENT_MAX_LENGTH)
    url = comment_target_url(target_type, target_id)
    if cdp_url:
        _validate_cdp_url_syntax(cdp_url)
    return {
        "action": "comment",
        "protocol": "cdp",
        "tier": "content",
        "target_type": target_type,
        "target_id": target_id,
        "target_url": url,
        "text_length": len(cleaned),
        "text_preview": cleaned[:120],
        "cdp_url": cdp_url,
        "browser": browser,
        "profile_dir": str(Path(profile_dir).expanduser())
        if profile_dir
        else str(browser_login.default_profile_dir()),
        "headless": headless,
    }


def preview_pin(
    *,
    text: str,
    cdp_url: str | None = None,
    browser: str | None = None,
    profile_dir: Path | str | None = None,
    headless: bool = False,
) -> dict[str, Any]:
    """Build a dry-run preview dict for `pin post` without starting a browser."""
    cleaned = validate_write_text(text, kind="想法", max_length=PIN_MAX_LENGTH)
    if cdp_url:
        _validate_cdp_url_syntax(cdp_url)
    return {
        "action": "pin_post",
        "protocol": "cdp",
        "tier": "content",
        "target_url": PINS_URL,
        "text_length": len(cleaned),
        "text_preview": cleaned[:120],
        "cdp_url": cdp_url,
        "browser": browser,
        "profile_dir": str(Path(profile_dir).expanduser())
        if profile_dir
        else str(browser_login.default_profile_dir()),
        "headless": headless,
    }


def _validate_cdp_url_syntax(cdp_url: str) -> urllib.parse.ParseResult:
    parsed = urllib.parse.urlparse((cdp_url or "").strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("ws", "http"):
        raise InvalidArgumentError(
            f"--cdp-url 仅支持本机 ws:// 或 http:// 调试地址，收到：{cdp_url}"
        )
    if host not in (browser_login.LOOPBACK_HOST, "localhost"):
        raise InvalidArgumentError(
            f"--cdp-url 仅允许本机回环地址（127.0.0.1 / localhost），拒绝：{host or cdp_url}"
        )
    if parsed.port is None:
        raise InvalidArgumentError(f"--cdp-url 必须包含明确端口：{cdp_url}")
    return parsed


def resolve_cdp_ws_url(
    cdp_url: str,
    *,
    deadline: float,
    interval: float = DEFAULT_POLL_INTERVAL,
) -> str:
    """Resolve an explicit loopback ws:// or http:// CDP endpoint to a page WebSocket URL."""
    parsed = _validate_cdp_url_syntax(cdp_url)
    if parsed.scheme == "ws":
        normalized_host = browser_login.LOOPBACK_HOST
        path = parsed.path or "/"
        query = f"?{parsed.query}" if parsed.query else ""
        return f"ws://{normalized_host}:{parsed.port}{path}{query}"
    return browser_login.wait_for_target(
        parsed.port, deadline=deadline, interval=interval
    )


def sync_cookies(session: browser_login.CDPSession, credentials: Credentials) -> int:
    """Inject locally stored Zhihu cookies into the controlled browser session."""
    cookies = credentials.all_cookies()
    if not cookies:
        return 0
    payload = [
        {
            "name": name,
            "value": value,
            "domain": ".zhihu.com",
            "path": "/",
            "secure": True,
        }
        for name, value in cookies.items()
    ]
    try:
        session.call("Network.setCookies", {"cookies": payload})
    except browser_login.CDPError as exc:
        raise BrowserWriteError(f"同步本地知乎 Cookie 到受控浏览器失败：{exc}") from exc
    return len(payload)


def cdp_evaluate(
    session: browser_login.CDPSession,
    expression: str,
    *,
    await_promise: bool = True,
) -> Any:
    """Evaluate a JavaScript expression inside the page and return its JSON value."""
    try:
        reply = session.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
        )
    except browser_login.CDPError as exc:
        raise BrowserWriteError(f"页面脚本执行失败：{exc}") from exc

    if isinstance(reply.get("exceptionDetails"), dict):
        details = reply["exceptionDetails"]
        desc = (
            details.get("exception", {}).get("description")
            or details.get("text")
            or "未知脚本异常"
        )
        raise BrowserWriteError(f"页面脚本抛出异常：{desc}")

    result = reply.get("result")
    if isinstance(result, dict):
        return result.get("value")
    return None


def check_page_guard(url: str, page_text: str = "") -> None:
    """Abort immediately if the page redirected to login or risk-control."""
    lowered_url = (url or "").lower()
    haystack = f"{lowered_url} {(page_text or '')[:1500].lower()}"
    if any(marker in haystack for marker in RISK_MARKERS):
        raise RiskControlError(
            "受控浏览器页面触发知乎安全验证（unhuman / 验证码），已中止写入。",
            hint="请降低频率，或在可见浏览器窗口中手动处理安全验证后再重试。",
        )
    if "/signin" in lowered_url or "/login" in lowered_url:
        raise AuthExpiredError(
            "受控浏览器被重定向到知乎登录页，当前登录态可能已失效。",
            hint="请重新执行 zhihu-cli auth login 更新登录态。",
        )


def navigate_and_wait(
    session: browser_login.CDPSession,
    url: str,
    *,
    deadline: float,
    interval: float = DEFAULT_POLL_INTERVAL,
) -> str:
    """Navigate to a trusted Zhihu HTTPS URL and wait until the DOM is ready."""
    _ensure_zhihu_url(url)
    try:
        session.call("Page.navigate", {"url": url})
    except browser_login.CDPError as exc:
        raise BrowserWriteError(f"导航到 {url} 失败：{exc}") from exc

    while True:
        state = cdp_evaluate(
            session,
            "({ready: document.readyState, href: window.location.href, "
            "text: (document.body && document.body.innerText || '').slice(0, 600)})",
            await_promise=False,
        )
        if isinstance(state, dict):
            href = str(state.get("href") or "")
            ready = str(state.get("ready") or "")
            body_text = str(state.get("text") or "")
            if href and href != "about:blank":
                check_page_guard(href, body_text)
                if ready in ("interactive", "complete"):
                    _ensure_zhihu_url(href)
                    return href
        if time.monotonic() >= deadline:
            raise BrowserWriteError(
                f"等待页面加载超时：{url}",
                hint="请检查网络连接或增大 --timeout。",
            )
        time.sleep(interval)


def _find_and_focus_js(selectors: Sequence[str]) -> str:
    encoded = json.dumps(list(selectors), ensure_ascii=False)
    return (
        "(() => {"
        f"const selectors = {encoded};"
        "for (const sel of selectors) {"
        "  const el = document.querySelector(sel);"
        "  if (!el) continue;"
        "  const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : {width: 1, height: 1};"
        "  if (rect.width === 0 && rect.height === 0) continue;"
        "  if (el.scrollIntoView) el.scrollIntoView({block: 'center'});"
        "  if (el.click) el.click();"
        "  if (el.focus) el.focus();"
        "  return {found: true, selector: sel};"
        "}"
        "return {found: false, selector: null};"
        "})()"
    )


def _click_any_js(selectors: Sequence[str], text_matches: Sequence[str] = ()) -> str:
    enc_sel = json.dumps(list(selectors), ensure_ascii=False)
    enc_txt = json.dumps(list(text_matches), ensure_ascii=False)
    return (
        "(() => {"
        f"const selectors = {enc_sel};"
        f"const matches = {enc_txt};"
        "const isVisible = (el) => {"
        "  const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : {width: 1, height: 1};"
        "  return rect.width > 0 || rect.height > 0;"
        "};"
        "for (const sel of selectors) {"
        "  const nodes = Array.from(document.querySelectorAll(sel));"
        "  for (const el of nodes) {"
        "    if (el.disabled || el.getAttribute('aria-disabled') === 'true') continue;"
        "    if (!isVisible(el)) continue;"
        "    const label = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').trim();"
        "    if (matches.length && label && !matches.some((m) => label.includes(m))) continue;"
        "    if (el.scrollIntoView) el.scrollIntoView({block: 'center'});"
        "    el.click();"
        "    return {clicked: true, selector: sel, label};"
        "  }"
        "}"
        "if (matches.length) {"
        "  for (const btn of Array.from(document.querySelectorAll('button'))) {"
        "    if (btn.disabled || btn.getAttribute('aria-disabled') === 'true') continue;"
        "    if (!isVisible(btn)) continue;"
        "    const label = (btn.innerText || btn.textContent || '').trim();"
        "    if (matches.some((m) => label === m || label.includes(m))) {"
        "      if (btn.scrollIntoView) btn.scrollIntoView({block: 'center'});"
        "      btn.click();"
        "      return {clicked: true, selector: 'button', label};"
        "    }"
        "  }"
        "}"
        "return {clicked: false, selector: null, label: null};"
        "})()"
    )


def focus_editor(
    session: browser_login.CDPSession,
    *,
    editor_selectors: Sequence[str],
    open_selectors: Sequence[str],
    deadline: float,
    interval: float = DEFAULT_POLL_INTERVAL,
) -> str:
    """Locate and focus the Zhihu rich-text editor, clicking an opener if needed."""
    opened = False
    while True:
        res = cdp_evaluate(session, _find_and_focus_js(editor_selectors), await_promise=False)
        if isinstance(res, dict) and res.get("found"):
            return str(res.get("selector") or "")
        if not opened and open_selectors:
            cdp_evaluate(session, _click_any_js(open_selectors), await_promise=False)
            opened = True
        if time.monotonic() >= deadline:
            raise BrowserWriteError(
                "未能在页面上定位到输入框。",
                hint="知乎页面结构可能已更新，或需要手动展开输入区域后配合 --cdp-url 重试。",
            )
        time.sleep(interval)


def insert_text(session: browser_login.CDPSession, text: str) -> None:
    """Type UTF-8 text into the currently focused editor via CDP Input.insertText."""
    try:
        session.call("Input.insertText", {"text": text})
    except browser_login.CDPError as exc:
        raise BrowserWriteError(f"向编辑器输入文本失败：{exc}") from exc


def click_submit(
    session: browser_login.CDPSession,
    *,
    submit_selectors: Sequence[str],
    text_matches: Sequence[str] = SUBMIT_TEXT_MATCHES,
    deadline: float,
    interval: float = DEFAULT_POLL_INTERVAL,
) -> dict[str, Any]:
    """Find and click the enabled publish/submit button."""
    while True:
        res = cdp_evaluate(
            session,
            _click_any_js(submit_selectors, text_matches),
            await_promise=False,
        )
        if isinstance(res, dict) and res.get("clicked"):
            return res
        if time.monotonic() >= deadline:
            raise BrowserWriteError(
                "未找到可点击的发布按钮（可能仍为禁用状态或页面结构变更）。",
                hint="可改用可见窗口配合 --cdp-url 观察页面状态。",
            )
        time.sleep(interval)


def wait_submit_outcome(
    session: browser_login.CDPSession,
    *,
    editor_selector: str,
    submitted_text: str,
    deadline: float,
    interval: float = DEFAULT_POLL_INTERVAL,
) -> dict[str, Any]:
    """Poll the page after clicking submit to verify completion or detect risk-control."""
    snippet = submitted_text[:24]
    js = (
        "(() => {"
        f"const sel = {json.dumps(editor_selector, ensure_ascii=False)};"
        f"const snippet = {json.dumps(snippet, ensure_ascii=False)};"
        "const editor = sel ? document.querySelector(sel) : null;"
        "const editorText = editor ? (editor.value !== undefined ? editor.value : (editor.innerText || '')).trim() : '';"
        "const bodyText = (document.body && document.body.innerText || '').slice(0, 4000);"
        "return {"
        "  href: window.location.href,"
        "  editor_present: Boolean(editor),"
        "  editor_empty: editorText.length === 0,"
        "  body_contains_snippet: Boolean(snippet && bodyText.includes(snippet)),"
        "  body_head: bodyText.slice(0, 600)"
        "};"
        "})()"
    )
    while True:
        state = cdp_evaluate(session, js, await_promise=False)
        if isinstance(state, dict):
            href = str(state.get("href") or "")
            body_head = str(state.get("body_head") or "")
            check_page_guard(href, body_head)
            if (
                not state.get("editor_present")
                or state.get("editor_empty")
                or state.get("body_contains_snippet")
            ):
                return {
                    "final_url": href,
                    "editor_cleared": bool(state.get("editor_empty") or not state.get("editor_present")),
                    "text_visible": bool(state.get("body_contains_snippet")),
                }
        if time.monotonic() >= deadline:
            raise BrowserWriteError(
                "点击发布后未能确认提交完成（编辑框内容未清空且未出现已发布内容）。",
                hint="请打开知乎确认是否已发布成功，切勿盲目重复提交。",
            )
        time.sleep(interval)


@dataclass(slots=True)
class BrowserWriteResult:
    """Structured outcome of a controlled browser CDP write action."""

    action: str
    target_url: str
    final_url: str
    text_length: int
    editor_selector: str
    submit_button: str | None
    confirmed: bool
    confirmation: dict[str, Any]
    cdp_mode: str
    elapsed_seconds: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "protocol": "cdp",
            "target_url": self.target_url,
            "final_url": self.final_url,
            "text_length": self.text_length,
            "editor_selector": self.editor_selector,
            "submit_button": self.submit_button,
            "confirmed": self.confirmed,
            "confirmation": self.confirmation,
            "cdp_mode": self.cdp_mode,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
        }


def _run_cdp_write(
    *,
    action: str,
    target_url: str,
    text: str,
    editor_selectors: Sequence[str],
    open_selectors: Sequence[str],
    submit_selectors: Sequence[str],
    credentials: Credentials | None = None,
    cdp_url: str | None = None,
    browser: str | None = None,
    profile_dir: Path | str | None = None,
    timeout: float = DEFAULT_WRITE_TIMEOUT,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    headless: bool = False,
    progress: Callable[[str], None] | None = None,
) -> BrowserWriteResult:
    started = time.monotonic()
    deadline = started + max(timeout, 1.0)
    say = progress or (lambda _msg: None)

    process: Any = None
    websocket: browser_login.WebSocketClient | None = None
    cdp_mode = "attached" if cdp_url else "managed"

    try:
        if cdp_url:
            say(f"正在连接本机受控浏览器：{cdp_url}")
            ws_url = resolve_cdp_ws_url(cdp_url, deadline=deadline, interval=poll_interval)
        else:
            browser_path = browser_login.detect_browser(browser)
            profile = browser_login.ensure_profile_dir(profile_dir)
            port = browser_login.allocate_port()
            say(f"正在启动受控浏览器：{browser_path}")
            process = browser_login.launch_browser(
                browser_path,
                port=port,
                profile_dir=profile,
                url="about:blank",
                headless=headless,
            )

            def alive() -> bool:
                return process.poll() is None

            ws_url = browser_login.wait_for_target(
                port, deadline=deadline, interval=poll_interval, alive=alive
            )

        websocket = browser_login.WebSocketClient(ws_url)
        websocket.connect()
        session = browser_login.CDPSession(websocket)
        session.call("Page.enable")
        session.call("Runtime.enable")
        session.call("Network.enable")

        if credentials is not None and credentials.configured:
            sync_cookies(session, credentials)

        say(f"正在打开目标页面：{target_url}")
        navigate_and_wait(session, target_url, deadline=deadline, interval=poll_interval)

        editor_sel = focus_editor(
            session,
            editor_selectors=editor_selectors,
            open_selectors=open_selectors,
            deadline=deadline,
            interval=poll_interval,
        )
        insert_text(session, text)
        submit_info = click_submit(
            session,
            submit_selectors=submit_selectors,
            deadline=deadline,
            interval=poll_interval,
        )
        confirmation = wait_submit_outcome(
            session,
            editor_selector=editor_sel,
            submitted_text=text,
            deadline=deadline,
            interval=poll_interval,
        )
        return BrowserWriteResult(
            action=action,
            target_url=target_url,
            final_url=str(confirmation.get("final_url") or target_url),
            text_length=len(text),
            editor_selector=editor_sel,
            submit_button=submit_info.get("label") or submit_info.get("selector"),
            confirmed=True,
            confirmation=confirmation,
            cdp_mode=cdp_mode,
            elapsed_seconds=time.monotonic() - started,
        )
    finally:
        if websocket is not None:
            websocket.close()
        if process is not None:
            browser_login.close_browser(process)


def post_comment(
    *,
    target_type: str,
    target_id: int,
    text: str,
    credentials: Credentials | None = None,
    cdp_url: str | None = None,
    browser: str | None = None,
    profile_dir: Path | str | None = None,
    timeout: float = DEFAULT_WRITE_TIMEOUT,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    headless: bool = False,
    progress: Callable[[str], None] | None = None,
) -> BrowserWriteResult:
    """Post a comment on a Zhihu answer or article via controlled browser CDP."""
    cleaned = validate_write_text(text, kind="评论", max_length=COMMENT_MAX_LENGTH)
    url = comment_target_url(target_type, target_id)
    return _run_cdp_write(
        action="comment",
        target_url=url,
        text=cleaned,
        editor_selectors=COMMENT_EDITOR_SELECTORS,
        open_selectors=COMMENT_OPEN_SELECTORS,
        submit_selectors=COMMENT_SUBMIT_SELECTORS,
        credentials=credentials,
        cdp_url=cdp_url,
        browser=browser,
        profile_dir=profile_dir,
        timeout=timeout,
        poll_interval=poll_interval,
        headless=headless,
        progress=progress,
    )


def post_pin(
    *,
    text: str,
    credentials: Credentials | None = None,
    cdp_url: str | None = None,
    browser: str | None = None,
    profile_dir: Path | str | None = None,
    timeout: float = DEFAULT_WRITE_TIMEOUT,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    headless: bool = False,
    progress: Callable[[str], None] | None = None,
) -> BrowserWriteResult:
    """Post a Zhihu Pin (想法) via controlled browser CDP."""
    cleaned = validate_write_text(text, kind="想法", max_length=PIN_MAX_LENGTH)
    return _run_cdp_write(
        action="pin_post",
        target_url=PINS_URL,
        text=cleaned,
        editor_selectors=PIN_EDITOR_SELECTORS,
        open_selectors=PIN_OPEN_SELECTORS,
        submit_selectors=PIN_SUBMIT_SELECTORS,
        credentials=credentials,
        cdp_url=cdp_url,
        browser=browser,
        profile_dir=profile_dir,
        timeout=timeout,
        poll_interval=poll_interval,
        headless=headless,
        progress=progress,
    )
