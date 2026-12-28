"""Low-frequency, cautious Xiaohongshu write operations over local Chrome CDP.

Safety design enforced here:

* Never reverse-engineers HTTP signing (x-s / x-t) or issues raw fetch/XHR writes;
  every mutation uses human-paced DOM interaction on the user's logged-in Chrome tab.
* Conservative step-to-step random delays (default 2.5-4.5s, floor 1.5s).
* Local sliding-window rate limiter (~/.config/xhs-cli/write-log.json, mode 0600):
  cooldown between writes plus hourly and daily caps (stores timestamps + action
  names only, never cookies, tokens or note contents).
* Single action per invocation; all write commands require --dry-run (preview)
  or explicit --yes (execute).
* Draft creation only saves a draft on creator.xiaohongshu.com and explicitly
  refuses any button whose text contains "发布" (publish).
"""

from __future__ import annotations

import os
import random
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from xhs_cli.cdp import CREATOR_BASE_URL, CDPClient, CDPSession
from xhs_cli.config import ConfigStore
from xhs_cli.errors import (
    AuthRequiredError,
    InvalidArgumentError,
    NotFoundError,
    RateLimitError,
)
from xhs_cli.scraper import JS_LOGIN_STATE, LOGIN_HINT, absolute_url, note_url, profile_url

CREATOR_PUBLISH_URL = f"{CREATOR_BASE_URL}/publish/publish?from=tab_switch&target=image"
CREATOR_LOGIN_HINT = (
    "请在已连接的 Chrome 中登录小红书创作者中心（https://creator.xiaohongshu.com），"
    "或先执行 'xhs-cli auth login --keep-open' 完成登录。"
)

DEFAULT_WRITE_MIN_DELAY = 2.5
DEFAULT_WRITE_MAX_DELAY = 4.5
WRITE_MIN_DELAY_FLOOR = 1.5

DEFAULT_WRITE_COOLDOWN_SEC = 15.0
MIN_WRITE_COOLDOWN_SEC = 5.0
DEFAULT_WRITE_MAX_PER_HOUR = 10
HARD_MAX_WRITE_PER_HOUR = 30
DEFAULT_WRITE_MAX_PER_DAY = 30
HARD_MAX_WRITE_PER_DAY = 100

ENV_WRITE_COOLDOWN = "XHS_CLI_WRITE_COOLDOWN"
ENV_WRITE_MAX_PER_HOUR = "XHS_CLI_WRITE_MAX_PER_HOUR"
ENV_WRITE_MAX_PER_DAY = "XHS_CLI_WRITE_MAX_PER_DAY"

MAX_COMMENT_LENGTH = 1000
MAX_DRAFT_TITLE_LENGTH = 100
RECOMMENDED_DRAFT_TITLE_LENGTH = 20
MAX_DRAFT_BODY_LENGTH = 2000
MAX_DRAFT_IMAGES = 18
ALLOWED_IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif"})

HOUR_SECONDS = 3600.0
DAY_SECONDS = 86400.0


# ------------------------------------------------------------------ page JS

JS_LIKE_PROBE = r"""/*xhs-cli:like_probe*/(() => {
  const root = document.querySelector("#noteContainer") || document;
  const el =
    root.querySelector(".engage-bar .like-wrapper") ||
    root.querySelector(".interact-container .like-wrapper") ||
    root.querySelector(".like-wrapper");
  if (!el) { return JSON.stringify({found: false}); }
  const rect = el.getBoundingClientRect();
  const cls = (el.className || "").toString().toLowerCase();
  const useEl = el.querySelector("use");
  const useHref = useEl ? (useEl.getAttribute("xlink:href") || useEl.getAttribute("href") || "") : "";
  const active =
    !!el.querySelector(".like-active, .active") ||
    cls.indexOf("active") !== -1 ||
    cls.indexOf("liked") !== -1 ||
    el.getAttribute("aria-pressed") === "true" ||
    /liked/i.test(useHref);
  const countEl = el.querySelector(".count");
  return JSON.stringify({
    found: true,
    active: active,
    count: countEl ? (countEl.textContent || "").trim() : "",
    x: Math.round(rect.left + rect.width / 2),
    y: Math.round(rect.top + rect.height / 2)
  });
})()"""

JS_COLLECT_PROBE = r"""/*xhs-cli:collect_probe*/(() => {
  const root = document.querySelector("#noteContainer") || document;
  const el =
    root.querySelector(".engage-bar .collect-wrapper") ||
    root.querySelector(".interact-container .collect-wrapper") ||
    root.querySelector(".collect-wrapper");
  if (!el) { return JSON.stringify({found: false}); }
  const rect = el.getBoundingClientRect();
  const cls = (el.className || "").toString().toLowerCase();
  const useEl = el.querySelector("use");
  const useHref = useEl ? (useEl.getAttribute("xlink:href") || useEl.getAttribute("href") || "") : "";
  const active =
    !!el.querySelector(".collect-active, .active") ||
    cls.indexOf("active") !== -1 ||
    cls.indexOf("collected") !== -1 ||
    el.getAttribute("aria-pressed") === "true" ||
    /collected/i.test(useHref);
  const countEl = el.querySelector(".count");
  return JSON.stringify({
    found: true,
    active: active,
    count: countEl ? (countEl.textContent || "").trim() : "",
    x: Math.round(rect.left + rect.width / 2),
    y: Math.round(rect.top + rect.height / 2)
  });
})()"""

JS_FOLLOW_PROBE = r"""/*xhs-cli:follow_probe*/(() => {
  const clean = (value) => (value || "").replace(/\s+/g, " ").trim();
  const candidates = Array.from(
    document.querySelectorAll(".user-info button, .follow-button, .reds-button-new, button")
  );
  const target = candidates.find((btn) => {
    const text = clean(btn.textContent);
    return text === "关注" || text === "回关" || text === "已关注" || text === "互相关注";
  });
  if (!target) { return JSON.stringify({found: false}); }
  const text = clean(target.textContent);
  const rect = target.getBoundingClientRect();
  const following = text === "已关注" || text === "互相关注";
  return JSON.stringify({
    found: true,
    following: following,
    label: text,
    x: Math.round(rect.left + rect.width / 2),
    y: Math.round(rect.top + rect.height / 2)
  });
})()"""

JS_FOLLOW_CONFIRM_PROBE = r"""/*xhs-cli:follow_confirm_probe*/(() => {
  const clean = (value) => (value || "").replace(/\s+/g, " ").trim();
  const dialogs = Array.from(
    document.querySelectorAll(".reds-modal, .confirm-modal, [role='dialog']")
  );
  for (const dialog of dialogs) {
    const buttons = Array.from(dialog.querySelectorAll("button"));
    const confirm = buttons.find((btn) => {
      const text = clean(btn.textContent);
      return text === "确定" || text === "确认" || text === "不再关注" || text === "取消关注";
    });
    if (confirm) {
      const rect = confirm.getBoundingClientRect();
      return JSON.stringify({
        found: true,
        label: clean(confirm.textContent),
        x: Math.round(rect.left + rect.width / 2),
        y: Math.round(rect.top + rect.height / 2)
      });
    }
  }
  return JSON.stringify({found: false});
})()"""

JS_COMMENT_INPUT_PROBE = r"""/*xhs-cli:comment_input_probe*/(() => {
  const root = document.querySelector("#noteContainer") || document;
  const input =
    root.querySelector("#content-textarea") ||
    root.querySelector(".comment-input [contenteditable='true']") ||
    root.querySelector(".input-box [contenteditable='true']") ||
    root.querySelector("textarea[placeholder*='评论']");
  if (input) {
    input.focus();
    const rect = input.getBoundingClientRect();
    return JSON.stringify({
      found: true,
      ready: true,
      x: Math.round(rect.left + rect.width / 2),
      y: Math.round(rect.top + rect.height / 2)
    });
  }
  const trigger =
    root.querySelector(".engage-bar .chat-wrapper") ||
    root.querySelector(".comment-input") ||
    root.querySelector(".input-box");
  if (trigger) {
    const rect = trigger.getBoundingClientRect();
    return JSON.stringify({
      found: true,
      ready: false,
      x: Math.round(rect.left + rect.width / 2),
      y: Math.round(rect.top + rect.height / 2)
    });
  }
  return JSON.stringify({found: false, ready: false});
})()"""

JS_COMMENT_SUBMIT_PROBE = r"""/*xhs-cli:comment_submit_probe*/(() => {
  const clean = (value) => (value || "").replace(/\s+/g, " ").trim();
  const root = document.querySelector("#noteContainer") || document;
  const buttons = Array.from(root.querySelectorAll("button.submit, .submit, button"));
  const submit = buttons.find((btn) => {
    const text = clean(btn.textContent);
    return text === "发送" || text === "评论";
  });
  if (!submit) { return JSON.stringify({found: false}); }
  const rect = submit.getBoundingClientRect();
  return JSON.stringify({
    found: true,
    disabled: !!submit.disabled || submit.getAttribute("aria-disabled") === "true",
    label: clean(submit.textContent),
    x: Math.round(rect.left + rect.width / 2),
    y: Math.round(rect.top + rect.height / 2)
  });
})()"""

JS_CREATOR_LOGIN_STATE = r"""/*xhs-cli:creator_login_state*/(() => {
  const href = location.href || "";
  const isLoginUrl = /\/login(\b|\/|\?)/i.test(location.pathname || "");
  const hasLoginBox = !!document.querySelector(".login-box, .login-container, .login-modal");
  return JSON.stringify({
    url: href,
    logged_in: !isLoginUrl && !hasLoginBox
  });
})()"""

JS_CREATOR_FORM_PROBE = r"""/*xhs-cli:creator_form_probe*/(() => {
  const fileInput = document.querySelector("input[type='file']");
  const titleInput =
    document.querySelector("input[placeholder*='标题']") ||
    document.querySelector(".title-input input") ||
    document.querySelector("input.d-text");
  const bodyInput =
    document.querySelector(".ql-editor") ||
    document.querySelector("[contenteditable='true'][data-placeholder*='正文']") ||
    document.querySelector("[contenteditable='true'][role='textbox']") ||
    document.querySelector("textarea[placeholder*='正文']");
  return JSON.stringify({
    has_file_input: !!fileInput,
    file_selector: fileInput ? "input[type='file']" : "",
    has_title: !!titleInput,
    has_body: !!bodyInput
  });
})()"""

JS_CREATOR_FOCUS_TITLE = r"""/*xhs-cli:creator_focus_title*/(() => {
  const input =
    document.querySelector("input[placeholder*='标题']") ||
    document.querySelector(".title-input input") ||
    document.querySelector("input.d-text");
  if (!input) { return JSON.stringify({found: false}); }
  input.focus();
  const rect = input.getBoundingClientRect();
  return JSON.stringify({
    found: true,
    x: Math.round(rect.left + rect.width / 2),
    y: Math.round(rect.top + rect.height / 2)
  });
})()"""

JS_CREATOR_FOCUS_BODY = r"""/*xhs-cli:creator_focus_body*/(() => {
  const input =
    document.querySelector(".ql-editor") ||
    document.querySelector("[contenteditable='true'][data-placeholder*='正文']") ||
    document.querySelector("[contenteditable='true'][role='textbox']") ||
    document.querySelector("textarea[placeholder*='正文']");
  if (!input) { return JSON.stringify({found: false}); }
  input.focus();
  const rect = input.getBoundingClientRect();
  return JSON.stringify({
    found: true,
    x: Math.round(rect.left + rect.width / 2),
    y: Math.round(rect.top + rect.height / 2)
  });
})()"""

JS_CREATOR_DRAFT_BUTTON_PROBE = r"""/*xhs-cli:creator_draft_button_probe*/(() => {
  const clean = (value) => (value || "").replace(/\s+/g, " ").trim();
  const buttons = Array.from(document.querySelectorAll("button, [role='button']"));
  const draftBtn = buttons.find((btn) => {
    const text = clean(btn.textContent);
    if (!text) { return false; }
    if (text.indexOf("发布") !== -1) { return false; }
    return (
      text === "暂存离开" ||
      text === "存草稿" ||
      text === "保存草稿" ||
      text.indexOf("存草稿") !== -1 ||
      text.indexOf("暂存") !== -1
    );
  });
  if (!draftBtn) { return JSON.stringify({found: false}); }
  const rect = draftBtn.getBoundingClientRect();
  return JSON.stringify({
    found: true,
    label: clean(draftBtn.textContent),
    disabled: !!draftBtn.disabled || draftBtn.getAttribute("aria-disabled") === "true",
    x: Math.round(rect.left + rect.width / 2),
    y: Math.round(rect.top + rect.height / 2)
  });
})()"""

JS_CREATOR_DRAFT_STATUS = r"""/*xhs-cli:creator_draft_status*/(() => {
  const clean = (value) => (value || "").replace(/\s+/g, " ").trim();
  const dialogs = Array.from(
    document.querySelectorAll(".d-modal, .reds-modal, [role='dialog']")
  );
  for (const dialog of dialogs) {
    const buttons = Array.from(dialog.querySelectorAll("button"));
    const confirm = buttons.find((btn) => {
      const text = clean(btn.textContent);
      if (text.indexOf("发布") !== -1) { return false; }
      return text === "确定" || text === "确认" || text === "暂存离开" || text === "保存草稿";
    });
    if (confirm) {
      const rect = confirm.getBoundingClientRect();
      return JSON.stringify({
        saved: false,
        needs_confirm: true,
        label: clean(confirm.textContent),
        x: Math.round(rect.left + rect.width / 2),
        y: Math.round(rect.top + rect.height / 2)
      });
    }
  }
  const bodyText = clean(document.body ? document.body.innerText : "");
  const saved =
    bodyText.indexOf("草稿") !== -1 ||
    bodyText.indexOf("暂存成功") !== -1 ||
    bodyText.indexOf("保存成功") !== -1 ||
    /draft/i.test(location.href || "");
  return JSON.stringify({
    saved: saved,
    needs_confirm: false,
    url: location.href || ""
  });
})()"""


# --------------------------------------------------------------- validation


def validate_comment_text(text: str | None) -> str:
    """Ensure comment text is non-empty and within safe length limits."""
    clean = (text or "").strip()
    if not clean:
        raise InvalidArgumentError("评论内容不能为空：请使用 --text 传入评论正文。")
    if len(clean) > MAX_COMMENT_LENGTH:
        raise InvalidArgumentError(
            f"评论长度超出上限（{len(clean)} > {MAX_COMMENT_LENGTH} 字）。"
        )
    return clean


def validate_draft_inputs(
    title: str | None,
    body: str | None,
    images: Sequence[str] = (),
) -> tuple[str, str, list[str], list[str]]:
    """Validate draft title, body and optional local images; returns (title, body, abs_images, warnings)."""
    clean_title = (title or "").strip()
    clean_body = (body or "").strip()
    if not clean_title:
        raise InvalidArgumentError("草稿标题不能为空：请使用 --title 指定标题。")
    if len(clean_title) > MAX_DRAFT_TITLE_LENGTH:
        raise InvalidArgumentError(
            f"草稿标题过长（{len(clean_title)} > {MAX_DRAFT_TITLE_LENGTH} 字）。"
        )
    if not clean_body:
        raise InvalidArgumentError("草稿正文不能为空：请使用 --body 指定正文。")
    if len(clean_body) > MAX_DRAFT_BODY_LENGTH:
        raise InvalidArgumentError(
            f"草稿正文过长（{len(clean_body)} > {MAX_DRAFT_BODY_LENGTH} 字）。"
        )

    raw_images = [str(item).strip() for item in images if str(item).strip()]
    if len(raw_images) > MAX_DRAFT_IMAGES:
        raise InvalidArgumentError(
            f"草稿图片数量超出上限（{len(raw_images)} > {MAX_DRAFT_IMAGES} 张）。"
        )
    resolved_images: list[str] = []
    for raw in raw_images:
        path = Path(raw).expanduser()
        if not path.exists() or not path.is_file():
            raise InvalidArgumentError(f"图片文件不存在或不是普通文件：{raw}")
        if path.suffix.lower() not in ALLOWED_IMAGE_SUFFIXES:
            allowed = ", ".join(sorted(ALLOWED_IMAGE_SUFFIXES))
            raise InvalidArgumentError(f"不支持的图片格式（{path.suffix or '无后缀'}）：支持 {allowed}。")
        resolved_images.append(str(path.resolve()))

    warnings: list[str] = []
    if len(clean_title) > RECOMMENDED_DRAFT_TITLE_LENGTH:
        warnings.append(
            f"标题长度为 {len(clean_title)} 字，超过小红书常见 20 字标题上限，页面可能会截断。"
        )
    if not resolved_images:
        warnings.append("未提供 --image：若创作者中心要求图文草稿至少包含 1 张图片，请补充 --image。")
    return clean_title, clean_body, resolved_images, warnings


def require_write_confirmation(*, dry_run: bool, yes: bool, action: str) -> list[str]:
    """Enforce the --dry-run / --yes write gate; returns any soft warnings."""
    if dry_run:
        if yes:
            return [f"同时传入了 --dry-run 与 --yes：--dry-run 优先，本次仅预览 {action}，未执行写入。"]
        return []
    if not yes:
        raise InvalidArgumentError(
            f"写操作（{action}）会对小红书账号产生真实影响：请先用 --dry-run 预览，确认后显式加上 --yes 执行。",
            hint="预览：追加 --dry-run；确认执行：追加 --yes。",
        )
    return []


# --------------------------------------------------------- throttle & limiter


class WriteThrottle:
    """More conservative random delay for write actions (floor >= 1.5s)."""

    def __init__(
        self,
        min_delay: float = DEFAULT_WRITE_MIN_DELAY,
        max_delay: float = DEFAULT_WRITE_MAX_DELAY,
        *,
        sleep: Callable[[float], None] = time.sleep,
        uniform: Callable[[float, float], float] = random.uniform,
    ) -> None:
        try:
            low = float(min_delay)
            high = float(max_delay)
        except (TypeError, ValueError):
            raise InvalidArgumentError("写操作延迟必须是数字（秒）。") from None
        if low < WRITE_MIN_DELAY_FLOOR or high < WRITE_MIN_DELAY_FLOOR:
            raise InvalidArgumentError(
                f"写操作延迟低于安全下限 {WRITE_MIN_DELAY_FLOOR} 秒：禁止高频写操作。"
            )
        if low > high:
            raise InvalidArgumentError(f"写操作最小延迟（{low}）不能大于最大延迟（{high}）。")
        self.min_delay = low
        self.max_delay = high
        self._sleep = sleep
        self._uniform = uniform
        self.calls = 0

    def wait(self) -> float:
        """Sleep a conservative random interval inside [min_delay, max_delay]."""
        delay = self._uniform(self.min_delay, self.max_delay)
        self.calls += 1
        if delay > 0:
            self._sleep(delay)
        return delay


def _env_float(name: str, default: float, *, minimum: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return max(minimum, value)


def _env_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(minimum, min(maximum, value))


class WriteRateLimiter:
    """Sliding-window local anti-spam limiter persisted in write-log.json (0600)."""

    def __init__(
        self,
        store: ConfigStore,
        *,
        cooldown_sec: float | None = None,
        max_per_hour: int | None = None,
        max_per_day: int | None = None,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.cooldown_sec = (
            max(MIN_WRITE_COOLDOWN_SEC, float(cooldown_sec))
            if cooldown_sec is not None
            else _env_float(
                ENV_WRITE_COOLDOWN, DEFAULT_WRITE_COOLDOWN_SEC, minimum=MIN_WRITE_COOLDOWN_SEC
            )
        )
        self.max_per_hour = (
            max(1, min(HARD_MAX_WRITE_PER_HOUR, int(max_per_hour)))
            if max_per_hour is not None
            else _env_int(
                ENV_WRITE_MAX_PER_HOUR,
                DEFAULT_WRITE_MAX_PER_HOUR,
                minimum=1,
                maximum=HARD_MAX_WRITE_PER_HOUR,
            )
        )
        self.max_per_day = (
            max(1, min(HARD_MAX_WRITE_PER_DAY, int(max_per_day)))
            if max_per_day is not None
            else _env_int(
                ENV_WRITE_MAX_PER_DAY,
                DEFAULT_WRITE_MAX_PER_DAY,
                minimum=1,
                maximum=HARD_MAX_WRITE_PER_DAY,
            )
        )
        self._now = now

    def _recent_events(self, current: float) -> list[dict[str, Any]]:
        cutoff = current - DAY_SECONDS
        return [
            item
            for item in self.store.load_write_log()
            if float(item["ts"]) >= cutoff and float(item["ts"]) <= current + 60.0
        ]

    def status(self) -> dict[str, Any]:
        """Current quota and cooldown snapshot (purely read-only)."""
        current = self._now()
        recent_day = self._recent_events(current)
        recent_hour = [item for item in recent_day if float(item["ts"]) >= current - HOUR_SECONDS]
        cooldown_remaining = 0.0
        if recent_day:
            latest = max(float(item["ts"]) for item in recent_day)
            elapsed = max(0.0, current - latest)
            cooldown_remaining = max(0.0, round(self.cooldown_sec - elapsed, 2))
        allowed = (
            cooldown_remaining <= 0.0
            and len(recent_hour) < self.max_per_hour
            and len(recent_day) < self.max_per_day
        )
        return {
            "allowed": allowed,
            "cooldown_sec": self.cooldown_sec,
            "cooldown_remaining_sec": cooldown_remaining,
            "used_last_hour": len(recent_hour),
            "max_per_hour": self.max_per_hour,
            "used_last_day": len(recent_day),
            "max_per_day": self.max_per_day,
        }

    def check(self) -> dict[str, Any]:
        """Assert cooldown and sliding-window caps; raise RateLimitError if exceeded."""
        snap = self.status()
        if snap["cooldown_remaining_sec"] > 0:
            raise RateLimitError(
                f"写操作触发冷却保护：距上次写入过近，请等待 {snap['cooldown_remaining_sec']:.1f} 秒后再试。",
                hint=f"当前单次写冷却下限为 {self.cooldown_sec:.0f} 秒，避免触发小红书高频风控。",
            )
        if snap["used_last_hour"] >= self.max_per_hour:
            raise RateLimitError(
                f"写操作已达近 1 小时安全上限（{snap['used_last_hour']}/{self.max_per_hour}）。",
                hint="请稍后再操作，避免账号触发风控限流。",
            )
        if snap["used_last_day"] >= self.max_per_day:
            raise RateLimitError(
                f"写操作已达近 24 小时安全上限（{snap['used_last_day']}/{self.max_per_day}）。",
                hint="今日低频写配额已用完，请明日再试。",
            )
        return snap

    def record(self, action: str) -> dict[str, Any]:
        """Record one completed write action and prune records older than 24h."""
        current = self._now()
        kept = self._recent_events(current)
        kept.append({"ts": round(current, 3), "action": str(action)})
        self.store.save_write_log(kept)
        return self.status()


# -------------------------------------------------------------------- writer


class XhsWriter:
    """Cautious, single-action CDP writer with login, idempotency and rate guards."""

    def __init__(
        self,
        client: CDPClient,
        throttle: WriteThrottle | None = None,
        limiter: WriteRateLimiter | None = None,
    ) -> None:
        self.client = client
        self.throttle = throttle or WriteThrottle()
        self.limiter = limiter

    @staticmethod
    def _read(page: CDPSession, script: str) -> Any:
        return page.evaluate_json(script)

    def _require_web_login(self, page: CDPSession, action: str) -> str:
        state = self._read(page, JS_LOGIN_STATE)
        state = state if isinstance(state, dict) else {}
        if state.get("login_modal") or not state.get("logged_in"):
            raise AuthRequiredError(f"{action}需要登录态。", hint=LOGIN_HINT)
        return str(state.get("sidebar_user_id") or state.get("user_id") or "")

    def _require_creator_login(self, page: CDPSession) -> None:
        state = self._read(page, JS_CREATOR_LOGIN_STATE)
        state = state if isinstance(state, dict) else {}
        if not state.get("logged_in"):
            raise AuthRequiredError(
                "创作者中心未检测到登录态，无法保存草稿。",
                hint=CREATOR_LOGIN_HINT,
            )

    def _check_rate_limit(self) -> None:
        if self.limiter is not None:
            self.limiter.check()

    def _record_write(self, action: str) -> dict[str, Any] | None:
        if self.limiter is not None:
            return self.limiter.record(action)
        return None

    # ------------------------------------------------------------ note toggle

    def _toggle_note_action(
        self,
        *,
        action_name: str,
        label: str,
        probe_script: str,
        note_id: str,
        url: str,
        undo: bool,
    ) -> dict[str, Any]:
        self._check_rate_limit()
        target_url = absolute_url(url) if url else note_url(note_id)
        desired = not undo
        action = f"un{action_name}" if undo else action_name
        with self.client.open_page(target_url, allow_write=True) as page:
            self.throttle.wait()
            self._require_web_login(page, label)
            before = self._read(page, probe_script)
            before = before if isinstance(before, dict) else {}
            if not before.get("found"):
                raise NotFoundError(
                    f"未在笔记页找到{label}按钮（{note_id}）。",
                    hint="请确认笔记存在、链接包含必要的 xsec_token，且页面已完整加载。",
                )
            currently_active = bool(before.get("active"))
            if currently_active == desired:
                return {
                    "action": action,
                    "note_id": note_id,
                    "url": target_url,
                    "executed": False,
                    "changed": False,
                    "already_in_state": True,
                    "active": currently_active,
                    "rate_limit": self.limiter.status() if self.limiter else None,
                }
            page.click(int(before.get("x") or 0), int(before.get("y") or 0))
            self.throttle.wait()
            after = self._read(page, probe_script)
            after = after if isinstance(after, dict) else {}
            final_active = bool(after.get("active")) if after.get("found") else desired
        rate_after = self._record_write(action)
        return {
            "action": action,
            "note_id": note_id,
            "url": target_url,
            "executed": True,
            "changed": final_active != currently_active,
            "already_in_state": False,
            "active": final_active,
            "rate_limit": rate_after,
        }

    def like(self, note_id: str, *, url: str = "", undo: bool = False) -> dict[str, Any]:
        """Like or unlike a single note via gentle CDP click."""
        return self._toggle_note_action(
            action_name="like",
            label="取消点赞" if undo else "点赞",
            probe_script=JS_LIKE_PROBE,
            note_id=note_id,
            url=url,
            undo=undo,
        )

    def collect(self, note_id: str, *, url: str = "", undo: bool = False) -> dict[str, Any]:
        """Collect or uncollect a single note via gentle CDP click."""
        return self._toggle_note_action(
            action_name="collect",
            label="取消收藏" if undo else "收藏",
            probe_script=JS_COLLECT_PROBE,
            note_id=note_id,
            url=url,
            undo=undo,
        )

    # ----------------------------------------------------------------- follow

    def follow(self, user_id: str, *, url: str = "", undo: bool = False) -> dict[str, Any]:
        """Follow or unfollow a single user on their profile page via gentle CDP click."""
        self._check_rate_limit()
        target_url = absolute_url(url) if url else profile_url(user_id)
        desired = not undo
        action = "unfollow" if undo else "follow"
        label = "取消关注" if undo else "关注"
        with self.client.open_page(target_url, allow_write=True) as page:
            self.throttle.wait()
            self._require_web_login(page, label)
            before = self._read(page, JS_FOLLOW_PROBE)
            before = before if isinstance(before, dict) else {}
            if not before.get("found"):
                raise NotFoundError(
                    f"未在博主主页找到关注按钮（{user_id}）。",
                    hint="请确认用户主页存在且不是当前登录账号自己的主页。",
                )
            currently_following = bool(before.get("following"))
            if currently_following == desired:
                return {
                    "action": action,
                    "user_id": user_id,
                    "url": target_url,
                    "executed": False,
                    "changed": False,
                    "already_in_state": True,
                    "following": currently_following,
                    "rate_limit": self.limiter.status() if self.limiter else None,
                }
            page.click(int(before.get("x") or 0), int(before.get("y") or 0))
            self.throttle.wait()
            if undo:
                confirm = self._read(page, JS_FOLLOW_CONFIRM_PROBE)
                confirm = confirm if isinstance(confirm, dict) else {}
                if confirm.get("found"):
                    page.click(int(confirm.get("x") or 0), int(confirm.get("y") or 0))
                    self.throttle.wait()
            after = self._read(page, JS_FOLLOW_PROBE)
            after = after if isinstance(after, dict) else {}
            final_following = bool(after.get("following")) if after.get("found") else desired
        rate_after = self._record_write(action)
        return {
            "action": action,
            "user_id": user_id,
            "url": target_url,
            "executed": True,
            "changed": final_following != currently_following,
            "already_in_state": False,
            "following": final_following,
            "rate_limit": rate_after,
        }

    # ---------------------------------------------------------------- comment

    def comment(self, note_id: str, text: str, *, url: str = "") -> dict[str, Any]:
        """Post one comment on a note using CDP focus + Input.insertText + click submit."""
        clean_text = validate_comment_text(text)
        self._check_rate_limit()
        target_url = absolute_url(url) if url else note_url(note_id)
        with self.client.open_page(target_url, allow_write=True) as page:
            self.throttle.wait()
            self._require_web_login(page, "发表评论")
            probe = self._read(page, JS_COMMENT_INPUT_PROBE)
            probe = probe if isinstance(probe, dict) else {}
            if not probe.get("found"):
                raise NotFoundError(
                    f"未在笔记页找到评论输入框（{note_id}）。",
                    hint="该笔记可能关闭了评论，或需要带 xsec_token 的完整链接。",
                )
            page.click(int(probe.get("x") or 0), int(probe.get("y") or 0))
            if not probe.get("ready"):
                self.throttle.wait()
                probe = self._read(page, JS_COMMENT_INPUT_PROBE)
                probe = probe if isinstance(probe, dict) else {}
                if not probe.get("found"):
                    raise NotFoundError("点击评论入口后未能聚焦评论输入框。")
                page.click(int(probe.get("x") or 0), int(probe.get("y") or 0))
            self.throttle.wait()
            page.insert_text(clean_text)
            self.throttle.wait()
            submit = self._read(page, JS_COMMENT_SUBMIT_PROBE)
            submit = submit if isinstance(submit, dict) else {}
            if not submit.get("found"):
                raise NotFoundError(
                    "未找到评论发送按钮。",
                    hint="页面结构可能发生变化，请先在浏览器中手动确认。",
                )
            if submit.get("disabled"):
                raise NotFoundError("评论发送按钮处于禁用状态，未能发送。")
            page.click(int(submit.get("x") or 0), int(submit.get("y") or 0))
            self.throttle.wait()
        rate_after = self._record_write("comment")
        return {
            "action": "comment",
            "note_id": note_id,
            "url": target_url,
            "text": clean_text,
            "executed": True,
            "changed": True,
            "rate_limit": rate_after,
        }

    # ----------------------------------------------------------- draft create

    def create_draft(
        self,
        *,
        title: str,
        body: str,
        images: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Fill creator.xiaohongshu.com note editor and save as DRAFT only (never publish)."""
        clean_title, clean_body, abs_images, warnings = validate_draft_inputs(title, body, images)
        self._check_rate_limit()
        with self.client.open_page(
            CREATOR_PUBLISH_URL, allow_write=True, allow_creator=True
        ) as page:
            self.throttle.wait()
            self._require_creator_login(page)
            form = self._read(page, JS_CREATOR_FORM_PROBE)
            form = form if isinstance(form, dict) else {}
            if abs_images:
                selector = str(form.get("file_selector") or "input[type='file']")
                page.set_file_input_files(selector, abs_images)
                self.throttle.wait()

            title_probe = self._read(page, JS_CREATOR_FOCUS_TITLE)
            title_probe = title_probe if isinstance(title_probe, dict) else {}
            if not title_probe.get("found"):
                raise NotFoundError(
                    "未在创作者中心找到标题输入框。",
                    hint="若创作者中心要求先上传图片才显示编辑器，请传入 --image <路径>。",
                )
            page.click(int(title_probe.get("x") or 0), int(title_probe.get("y") or 0))
            page.insert_text(clean_title)
            self.throttle.wait()

            body_probe = self._read(page, JS_CREATOR_FOCUS_BODY)
            body_probe = body_probe if isinstance(body_probe, dict) else {}
            if not body_probe.get("found"):
                raise NotFoundError("未在创作者中心找到正文输入框。")
            page.click(int(body_probe.get("x") or 0), int(body_probe.get("y") or 0))
            page.insert_text(clean_body)
            self.throttle.wait()

            draft_btn = self._read(page, JS_CREATOR_DRAFT_BUTTON_PROBE)
            draft_btn = draft_btn if isinstance(draft_btn, dict) else {}
            if not draft_btn.get("found"):
                raise NotFoundError(
                    "未在创作者中心找到「存草稿 / 暂存离开」按钮（为安全起见，已拒绝自动发布）。",
                    hint="请在浏览器中检查创作者中心草稿按钮状态。",
                )
            btn_label = str(draft_btn.get("label") or "")
            if "发布" in btn_label:
                raise NotFoundError("检测到疑似发布按钮，已中止操作以防止误公开发布。")
            if draft_btn.get("disabled"):
                raise NotFoundError("存草稿按钮处于禁用状态，未能保存草稿。")
            page.click(int(draft_btn.get("x") or 0), int(draft_btn.get("y") or 0))
            self.throttle.wait()

            status = self._read(page, JS_CREATOR_DRAFT_STATUS)
            status = status if isinstance(status, dict) else {}
            if status.get("needs_confirm"):
                confirm_label = str(status.get("label") or "")
                if "发布" not in confirm_label:
                    page.click(int(status.get("x") or 0), int(status.get("y") or 0))
                    self.throttle.wait()
                    status = self._read(page, JS_CREATOR_DRAFT_STATUS)
                    status = status if isinstance(status, dict) else {}

        rate_after = self._record_write("draft_create")
        return {
            "action": "draft_create",
            "url": CREATOR_PUBLISH_URL,
            "title": clean_title,
            "body_length": len(clean_body),
            "images": abs_images,
            "image_count": len(abs_images),
            "draft_only": True,
            "published": False,
            "executed": True,
            "saved_confirmed": bool(status.get("saved")),
            "draft_button_label": btn_label,
            "warnings": warnings,
            "rate_limit": rate_after,
        }
