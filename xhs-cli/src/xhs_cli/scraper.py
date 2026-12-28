"""Read-only Xiaohongshu page readers on top of the CDP bridge.

Every page script below only reads the DOM. The single exception is one click that
opens the following-list panel, plus gentle scrolling; no account data is written.
"""

from __future__ import annotations

import json
import random
import re
import time
import urllib.parse
from collections.abc import Callable
from typing import Any

from xhs_cli.cdp import BASE_URL, CDPClient, CDPSession, ensure_allowed_url
from xhs_cli.config import DEFAULT_MAX_DELAY, DEFAULT_MIN_DELAY, require_delay
from xhs_cli.errors import AuthRequiredError, InvalidArgumentError, NotFoundError, XhsCliError
from xhs_cli.formatting import now_iso
from xhs_cli.transcribe import normalize_video_meta

EXPLORE_URL = f"{BASE_URL}/explore"
ID_PATTERN = r"[0-9a-f]{24}"
ID_RE = re.compile(rf"^{ID_PATTERN}$")
PROFILE_TABS = {"fav": "fav", "liked": "liked", "history": "browseHistory"}
MAX_SCROLL_ROUNDS = 8
NOTE_SCROLL_DELTA = 900
RELATION_SCROLL_DELTA = 600
FOLLOWING_SCROLL_SELECTOR = ".xhs-following-scroll"

LOGIN_HINT = (
    "请在已连接的浏览器里登录 https://www.xiaohongshu.com（扫码即可），"
    "或执行 'xhs-cli auth login' 由 xhs-cli 拉起浏览器并等待登录完成。"
)


# ------------------------------------------------------------------ URL / ids


def profile_url(user_id: str, tab: str | None = None) -> str:
    """Profile URL, optionally with the fav / liked / browseHistory tab."""
    url = f"{BASE_URL}/user/profile/{user_id}"
    if tab:
        url = f"{url}?tab={PROFILE_TABS.get(tab, tab)}"
    return url


def note_url(note_id: str) -> str:
    """Canonical note URL."""
    return f"{BASE_URL}/explore/{note_id}"


def search_url(keyword: str) -> str:
    """Web search result URL for a keyword."""
    encoded = urllib.parse.quote(keyword, safe="")
    return f"{BASE_URL}/search_result?keyword={encoded}&source=web_search_result_notes"


def absolute_url(href: str) -> str:
    """Resolve a page-relative href and refuse anything outside the allowed host."""
    raw = (href or "").strip()
    if not raw:
        raise InvalidArgumentError("链接为空。")
    if raw.startswith("//"):
        raw = f"https:{raw}"
    elif raw.startswith("/"):
        raw = f"{BASE_URL}{raw}"
    return ensure_allowed_url(raw)


def extract_note_id(href: str) -> str:
    """Note id from a card or detail href.

    Never returns the user id of /user/profile/<uid>: that path's last segment is
    rejected, while /user/profile/<uid>/<note_id> yields the note id.
    """
    raw = (href or "").strip()
    if not raw:
        return ""
    path = urllib.parse.urlsplit(raw).path
    match = re.search(rf"/explore/({ID_PATTERN})", path) or re.search(
        rf"/discovery/item/({ID_PATTERN})", path
    )
    if match:
        return match.group(1)
    segments = [segment for segment in path.split("/") if segment]
    if not segments:
        return ""
    last = segments[-1]
    if not ID_RE.match(last):
        return ""
    if len(segments) >= 2 and segments[-2] == "profile":
        return ""
    return last


def extract_user_id(href: str) -> str:
    """User id from a /user/profile/<uid> href."""
    raw = (href or "").strip()
    if not raw:
        return ""
    path = urllib.parse.urlsplit(raw).path
    match = re.search(rf"/user/profile/({ID_PATTERN})", path)
    return match.group(1) if match else ""


def normalize_user_target(text: str) -> tuple[str, str]:
    """Accept a 24-hex user id or any /user/profile/<id> URL; returns (id, url)."""
    raw = (text or "").strip()
    if not raw:
        raise InvalidArgumentError("博主标识不能为空。")
    lowered = raw.lower()
    if ID_RE.match(lowered):
        return lowered, profile_url(lowered)
    if "://" in raw or raw.startswith("/"):
        url = absolute_url(raw)
        user_id = extract_user_id(url)
        if user_id:
            return user_id, profile_url(user_id)
    match = re.search(rf"/user/profile/({ID_PATTERN})", lowered)
    if match:
        return match.group(1), profile_url(match.group(1))
    raise InvalidArgumentError(
        f"无法识别的博主标识：{text!r}",
        hint="支持 24 位十六进制用户 ID 或 https://www.xiaohongshu.com/user/profile/<id> 链接。",
    )


def normalize_note_target(text: str) -> tuple[str, str]:
    """Accept a 24-hex note id or an /explore/<id> / /discovery/item/<id> URL.

    Returns (note_id, navigate_url); navigate_url keeps a query string such as
    xsec_token when the caller supplied a full link.
    """
    raw = (text or "").strip()
    if not raw:
        raise InvalidArgumentError("笔记标识不能为空。")
    lowered = raw.lower()
    if ID_RE.match(lowered):
        return lowered, note_url(lowered)
    if "://" in raw or raw.startswith("/"):
        url = absolute_url(raw)
        note_id = extract_note_id(url)
        if note_id:
            return note_id, url
    match = re.search(rf"/(?:explore|discovery/item)/({ID_PATTERN})", lowered)
    if match:
        return match.group(1), note_url(match.group(1))
    raise InvalidArgumentError(
        f"无法识别的笔记标识：{text!r}",
        hint="支持 24 位十六进制笔记 ID，或 /explore/<id> 与 /discovery/item/<id> 链接。",
    )


# ------------------------------------------------------------------ page JS

JS_LOGIN_STATE = r"""/*xhs-cli:login_state*/(() => {
  const clean = (value) => (value || "").replace(/\s+/g, " ").trim();
  const idOf = (href) => {
    const match = (href || "").match(new RegExp("/user/profile/([0-9a-f]{24})"));
    return match ? match[1] : "";
  };
  const anyLink = document.querySelector("a[href*='/user/profile/']");
  const sideLink = document.querySelector(
    ".side-bar a[href*='/user/profile/'], .sidebar a[href*='/user/profile/'], " +
    "nav a[href*='/user/profile/']"
  );
  const modal = !!document.querySelector(".login-container, .login-modal");
  return JSON.stringify({
    url: location.href,
    has_profile_link: !!anyLink,
    login_modal: modal,
    logged_in: !!anyLink && !modal,
    user_id: idOf(anyLink ? anyLink.getAttribute("href") : ""),
    sidebar_user_id: idOf(sideLink ? sideLink.getAttribute("href") : "")
  });
})()"""

JS_PROFILE = r"""/*xhs-cli:profile*/(() => {
  const clean = (value) => (value || "").replace(/\s+/g, " ").trim();
  const text = (selector) => {
    const el = document.querySelector(selector);
    return el ? clean(el.textContent) : "";
  };
  const stats = Array.from(document.querySelectorAll(".user-interactions > div"))
    .map((el) => clean(el.textContent))
    .filter((value) => !!value);
  const tags = Array.from(document.querySelectorAll(".user-tags span"))
    .map((el) => clean(el.textContent))
    .filter((value) => !!value);
  const match = location.pathname.match(new RegExp("/user/profile/([0-9a-f]{24})"));
  return JSON.stringify({
    user_id: match ? match[1] : "",
    name: text(".user-name"),
    red_id: text(".user-redId"),
    ip_location: text(".user-IP"),
    desc: text(".user-desc"),
    tags: tags,
    stats: stats,
    url: location.href
  });
})()"""

JS_NOTE_CARDS = r"""/*xhs-cli:note_cards*/(() => {
  const clean = (value) => (value || "").replace(/\s+/g, " ").trim();
  const noteIdOf = (href) => {
    if (!href) { return ""; }
    const path = href.split("?")[0].split("#")[0];
    const direct = path.match(new RegExp("/explore/([0-9a-f]{24})")) ||
      path.match(new RegExp("/discovery/item/([0-9a-f]{24})"));
    if (direct) { return direct[1]; }
    const segments = path.split("/").filter((part) => !!part);
    if (!segments.length) { return ""; }
    const last = segments[segments.length - 1];
    if (!/^[0-9a-f]{24}$/.test(last)) { return ""; }
    if (segments.length >= 2 && segments[segments.length - 2] === "profile") { return ""; }
    return last;
  };
  const items = Array.from(document.querySelectorAll("section.note-item")).map((section) => {
    const titleEl = section.querySelector("a.title");
    const authorEl = section.querySelector("a.author");
    const exploreLink = section.querySelector("a[href*='/explore/']");
    const coverLink = section.querySelector("a.cover");
    const exploreHref = exploreLink ? (exploreLink.getAttribute("href") || "") : "";
    const coverHref = coverLink ? (coverLink.getAttribute("href") || "") : "";
    let noteId = noteIdOf(exploreHref);
    if (!noteId) { noteId = noteIdOf(coverHref); }
    const authorHref = authorEl ? (authorEl.getAttribute("href") || "") : "";
    const authorMatch = authorHref.match(new RegExp("/user/profile/([0-9a-f]{24})"));
    const likeEl = section.querySelector(".like-wrapper .count");
    return {
      note_id: noteId,
      title: clean(titleEl ? titleEl.textContent : ""),
      author: clean(authorEl ? authorEl.textContent : ""),
      author_id: authorMatch ? authorMatch[1] : "",
      likes: clean(likeEl ? likeEl.textContent : ""),
      href: exploreHref || coverHref
    };
  });
  return JSON.stringify({url: location.href, count: items.length, items: items});
})()"""

JS_OPEN_FOLLOWING = r"""/*xhs-cli:open_following*/(() => {
  const blocks = Array.from(document.querySelectorAll(".user-interactions > div"));
  const target = blocks.find((el) => (el.textContent || "").indexOf("关注") !== -1);
  if (!target) { return JSON.stringify({clicked: false}); }
  target.click();
  return JSON.stringify({clicked: true});
})()"""

JS_RELATION_ITEMS = r"""/*xhs-cli:relation_items*/(() => {
  const clean = (value) => (value || "").replace(/\s+/g, " ").trim();
  const panel = document.querySelector(".xhs-relation-panel");
  if (!panel) { return JSON.stringify({open: false, items: []}); }
  const items = Array.from(panel.querySelectorAll(".xhs-relation-item")).map((el) => {
    const link = el.querySelector("a[href*='/user/profile/']");
    const href = link ? (link.getAttribute("href") || "") : "";
    const match = href.match(new RegExp("/user/profile/([0-9a-f]{24})"));
    const nameEl = el.querySelector(".xhs-relation-name");
    const descEl = el.querySelector(".xhs-relation-desc");
    return {
      name: clean(nameEl ? nameEl.textContent : ""),
      desc: clean(descEl ? descEl.textContent : ""),
      starred: !!el.querySelector(".xhs-relation-star"),
      user_id: match ? match[1] : "",
      url: match ? ("https://www.xiaohongshu.com/user/profile/" + match[1]) : ""
    };
  });
  return JSON.stringify({open: true, items: items});
})()"""

JS_NOTE_DETAIL = r"""/*xhs-cli:note_detail*/(() => {
  const clean = (value) => (value || "").replace(/\s+/g, " ").trim();
  const root = document.querySelector("#noteContainer") || document;
  const firstText = (selectors) => {
    for (const selector of selectors) {
      const el = root.querySelector(selector);
      if (el) {
        const value = clean(el.textContent);
        if (value) { return value; }
      }
    }
    return "";
  };
  const descEl = root.querySelector("#detail-desc");
  const desc = descEl ? (descEl.innerText || descEl.textContent || "").trim() : "";
  const tags = Array.from(root.querySelectorAll("a#hash-tag, .tag"))
    .map((el) => clean(el.textContent))
    .filter((value) => !!value);
  const images = Array.from(root.querySelectorAll(".swiper-slide img, .note-slider img"))
    .map((img) => img.getAttribute("src") || img.getAttribute("data-src") || "")
    .filter((value) => /^https?:/.test(value));
  const comments = Array.from(root.querySelectorAll(".parent-comment > .comment-item")).map((item) => {
    const nameEl = item.querySelector(".author-wrapper .name");
    const contentEl = item.querySelector(".content");
    const likeEl = item.querySelector(".like-wrapper .count");
    return {
      author: clean(nameEl ? nameEl.textContent : ""),
      content: clean(contentEl ? contentEl.textContent : ""),
      likes: clean(likeEl ? likeEl.textContent : "")
    };
  });
  const authorEl = root.querySelector(".author-container .name") ||
    root.querySelector("a.author .name") || root.querySelector("a.author");
  const authorLink = root.querySelector(
    ".author-container a[href*='/user/profile/'], a.author[href*='/user/profile/']"
  );
  const authorMatch = authorLink
    ? (authorLink.getAttribute("href") || "").match(new RegExp("/user/profile/([0-9a-f]{24})"))
    : null;
  const idMatch = location.pathname.match(
    new RegExp("/(?:explore|discovery/item)/([0-9a-f]{24})")
  );
  const noteId = idMatch ? idMatch[1] : "";
  const videoUrls = [];
  const pushUrl = (u) => {
    if (typeof u !== "string") { return; }
    let s = u.trim();
    if (!s || /^blob:/i.test(s) || /^data:/i.test(s)) { return; }
    if (s.indexOf("//") === 0) { s = "https:" + s; }
    if (/^https?:\/\//i.test(s) && videoUrls.indexOf(s) === -1) {
      videoUrls.push(s);
    }
  };
  let noteType = "";
  let videoDuration = null;
  let hasVideo = false;
  try {
    const st = window.__INITIAL_STATE__;
    const detailMap = st && st.note && st.note.noteDetailMap ? st.note.noteDetailMap : null;
    let stateNote = null;
    if (detailMap) {
      if (noteId && detailMap[noteId] && detailMap[noteId].note) {
        stateNote = detailMap[noteId].note;
      } else {
        const keys = Object.keys(detailMap);
        for (const k of keys) {
          if (detailMap[k] && detailMap[k].note) {
            stateNote = detailMap[k].note;
            break;
          }
        }
      }
    }
    if (stateNote) {
      if (typeof stateNote.type === "string" && stateNote.type) {
        noteType = stateNote.type.toLowerCase();
      }
      const video = stateNote.video;
      if (video && typeof video === "object") {
        hasVideo = true;
        if (video.capa && typeof video.capa.duration === "number") {
          videoDuration = video.capa.duration;
        } else if (video.media && video.media.video && typeof video.media.video.duration === "number") {
          videoDuration = video.media.video.duration;
        }
        const stream = video.media && video.media.stream ? video.media.stream : video.stream;
        if (stream && typeof stream === "object") {
          const codecs = ["h264", "h265", "av1", "h266"].concat(Object.keys(stream));
          for (const codec of codecs) {
            const list = stream[codec];
            if (!Array.isArray(list)) { continue; }
            for (const entry of list) {
              if (!entry || typeof entry !== "object") { continue; }
              pushUrl(entry.masterUrl || entry.master_url || entry.url);
              const backups = entry.backupUrls || entry.backup_urls;
              if (Array.isArray(backups)) {
                for (const b of backups) { pushUrl(b); }
              }
            }
          }
        }
      }
    }
  } catch (_err) {}
  const videoEls = Array.from(root.querySelectorAll("video"));
  if (videoEls.length > 0) { hasVideo = true; }
  for (const v of videoEls) {
    pushUrl(v.currentSrc || "");
    pushUrl(v.getAttribute("src") || "");
    const sources = Array.from(v.querySelectorAll("source"));
    for (const srcEl of sources) {
      pushUrl(srcEl.getAttribute("src") || "");
    }
  }
  if (hasVideo || videoUrls.length > 0) { noteType = "video"; }
  else if (!noteType) { noteType = "normal"; }
  return JSON.stringify({
    note_id: noteId,
    url: location.href,
    title: firstText(["#detail-title"]),
    desc: desc,
    date: firstText([".bottom-container .date"]),
    author: authorEl ? clean(authorEl.textContent) : "",
    author_id: authorMatch ? authorMatch[1] : "",
    likes: firstText([
      ".engage-bar .like-wrapper .count",
      ".interact-container .like-wrapper .count",
      ".like-wrapper .count"
    ]),
    collects: firstText([".collect-wrapper .count"]),
    comments_count: firstText([".chat-wrapper .count"]),
    tags: tags,
    images: images,
    comments: comments,
    note_type: noteType,
    video_url: videoUrls.length ? videoUrls[0] : "",
    video_urls: videoUrls,
    video_duration: videoDuration
  });
})()"""

_JS_SCROLL_PROBE_TEMPLATE = r"""/*xhs-cli:scroll_probe*/(() => {
  const selector = __SELECTOR__;
  const el = selector ? document.querySelector(selector) : null;
  if (selector && !el) { return JSON.stringify({found: false}); }
  if (el) {
    const rect = el.getBoundingClientRect();
    return JSON.stringify({
      found: true,
      x: Math.round(rect.left + rect.width / 2),
      y: Math.round(rect.top + rect.height / 2),
      top: el.scrollTop,
      height: el.scrollHeight,
      client: el.clientHeight
    });
  }
  return JSON.stringify({
    found: true,
    x: Math.round(window.innerWidth / 2),
    y: Math.round(window.innerHeight / 2),
    top: Math.round(window.scrollY),
    height: document.documentElement.scrollHeight,
    client: window.innerHeight
  });
})()"""

_JS_SCROLL_BY_TEMPLATE = r"""/*xhs-cli:scroll_by*/(() => {
  const selector = __SELECTOR__;
  const delta = __DELTA__;
  const el = selector ? document.querySelector(selector) : null;
  if (selector && !el) { return JSON.stringify({scrolled: false}); }
  if (el) { el.scrollTop += delta; } else { window.scrollBy(0, delta); }
  return JSON.stringify({scrolled: true});
})()"""


def js_scroll_probe(selector: str | None) -> str:
    """Read-only scroll state probe for a selector (or the window when None)."""
    return _JS_SCROLL_PROBE_TEMPLATE.replace("__SELECTOR__", json.dumps(selector))


def js_scroll_by(selector: str | None, delta: int) -> str:
    """Gentle scripted scroll fallback used only when a wheel event did not move."""
    return _JS_SCROLL_BY_TEMPLATE.replace("__SELECTOR__", json.dumps(selector)).replace(
        "__DELTA__", str(int(delta))
    )


# ------------------------------------------------------------------- throttle


class Throttle:
    """Low-frequency random delay between page actions (no concurrency anywhere)."""

    def __init__(
        self,
        min_delay: float = DEFAULT_MIN_DELAY,
        max_delay: float = DEFAULT_MAX_DELAY,
        *,
        sleep: Callable[[float], None] = time.sleep,
        uniform: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self.min_delay = require_delay(min_delay, "min_delay")
        self.max_delay = require_delay(max_delay, "max_delay")
        if self.min_delay > self.max_delay:
            raise InvalidArgumentError(
                f"min_delay（{self.min_delay}）不能大于 max_delay（{self.max_delay}）。"
            )
        self._sleep = sleep
        self._uniform = uniform
        self.calls = 0

    def wait(self) -> float:
        """Sleep a random delay inside [min_delay, max_delay]; returns the seconds used."""
        delay = self._uniform(self.min_delay, self.max_delay)
        self.calls += 1
        if delay > 0:
            self._sleep(delay)
        return delay


# --------------------------------------------------------------- note records


def normalize_comment(raw: dict[str, Any]) -> dict[str, str]:
    """One top-level comment."""
    return {
        "author": str(raw.get("author") or "").strip(),
        "content": str(raw.get("content") or "").strip(),
        "likes": str(raw.get("likes") or "").strip(),
    }


def normalize_card(raw: dict[str, Any]) -> dict[str, Any]:
    """Turn one card payload into the common note shape (detail fields stay empty)."""
    href = str(raw.get("href") or "").strip()
    note_id = str(raw.get("note_id") or "").strip() or extract_note_id(href)
    video_meta = normalize_video_meta(raw)
    note: dict[str, Any] = {
        "note_id": note_id,
        "title": str(raw.get("title") or "").strip(),
        "author": str(raw.get("author") or "").strip(),
        "author_id": str(raw.get("author_id") or "").strip(),
        "url": note_url(note_id) if note_id else "",
        "href": href,
        "date": str(raw.get("date") or "").strip(),
        "likes": str(raw.get("likes") or "").strip(),
        "collects": "",
        "comments_count": "",
        "desc": "",
        "tags": [],
        "images": [],
        "comments": [],
        "note_type": video_meta["note_type"],
        "video_url": video_meta["video_url"],
        "video_urls": video_meta["video_urls"],
        "transcript": str(raw.get("transcript") or "").strip(),
        "fetched_at": now_iso(),
    }
    if video_meta["video_duration"] is not None:
        note["video_duration"] = video_meta["video_duration"]
    return note


def merge_detail(card: dict[str, Any], detail: dict[str, Any]) -> dict[str, Any]:
    """Overlay detail fields on a card without losing card-only values."""
    note = dict(card)
    for key in ("title", "author", "author_id", "date", "likes", "collects", "comments_count", "desc"):
        value = detail.get(key)
        if isinstance(value, str) and value.strip():
            note[key] = value.strip()
    for key in ("tags", "images"):
        value = detail.get(key)
        if isinstance(value, list) and value:
            note[key] = [str(item).strip() for item in value if str(item).strip()]
    comments = detail.get("comments")
    if isinstance(comments, list):
        note["comments"] = [
            normalize_comment(item) for item in comments if isinstance(item, dict)
        ]
    video_meta = normalize_video_meta(detail)
    if video_meta["note_type"]:
        note["note_type"] = video_meta["note_type"]
    elif not note.get("note_type"):
        note["note_type"] = "normal"
    if video_meta["video_url"]:
        note["video_url"] = video_meta["video_url"]
    if video_meta["video_urls"]:
        note["video_urls"] = video_meta["video_urls"]
    if video_meta["video_duration"] is not None:
        note["video_duration"] = video_meta["video_duration"]
    transcript = detail.get("transcript")
    if isinstance(transcript, str) and transcript.strip():
        note["transcript"] = transcript.strip()
    elif "transcript" not in note:
        note["transcript"] = ""
    if not note["note_id"]:
        note["note_id"] = str(detail.get("note_id") or "").strip()
    if note["note_id"]:
        note["url"] = note_url(note["note_id"])
    return note


# -------------------------------------------------------------------- scraper


class XhsScraper:
    """Read-only page readers; every method opens its own temporary tab."""

    def __init__(self, client: CDPClient, throttle: Throttle | None = None) -> None:
        self.client = client
        self.throttle = throttle or Throttle()

    # ---------------------------------------------------------------- helpers

    @staticmethod
    def _read(page: CDPSession, script: str) -> Any:
        return page.evaluate_json(script)

    def login_state(self, page: CDPSession) -> dict[str, Any]:
        """Login heuristics: profile link present and no login modal."""
        state = self._read(page, JS_LOGIN_STATE)
        return state if isinstance(state, dict) else {}

    @staticmethod
    def _require_login(state: dict[str, Any], what: str) -> str:
        if state.get("login_modal") or not state.get("logged_in"):
            raise AuthRequiredError(f"{what}需要登录态。", hint=LOGIN_HINT)
        return str(state.get("sidebar_user_id") or state.get("user_id") or "")

    def _scroll(self, page: CDPSession, selector: str | None, delta: int) -> None:
        """One gentle scroll: wheel event first, scripted scrollTop only as fallback."""
        before = self._read(page, js_scroll_probe(selector)) or {}
        if before.get("found"):
            x = int(before.get("x") or 0)
            y = int(before.get("y") or 0)
            if x or y:
                page.wheel(x, y, delta)
        self.throttle.wait()
        after = self._read(page, js_scroll_probe(selector)) or {}
        if before.get("found") and after.get("top") == before.get("top"):
            self._read(page, js_scroll_by(selector, delta))
            self.throttle.wait()

    def _collect_cards(self, page: CDPSession, limit: int) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for round_index in range(MAX_SCROLL_ROUNDS + 1):
            payload = self._read(page, JS_NOTE_CARDS) or {}
            added = 0
            for raw in payload.get("items") or []:
                if not isinstance(raw, dict):
                    continue
                key = str(raw.get("note_id") or raw.get("href") or "").strip()
                if not key or key in seen:
                    continue
                seen.add(key)
                items.append(raw)
                added += 1
                if len(items) >= limit:
                    break
            if len(items) >= limit:
                break
            if round_index >= 1 and added == 0:
                break
            self._scroll(page, None, NOTE_SCROLL_DELTA)
        return items[:limit]

    def _collect_relations(self, page: CDPSession, limit: int) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for round_index in range(MAX_SCROLL_ROUNDS + 1):
            payload = self._read(page, JS_RELATION_ITEMS) or {}
            if not payload.get("open"):
                break
            added = 0
            for raw in payload.get("items") or []:
                if not isinstance(raw, dict):
                    continue
                key = str(raw.get("user_id") or raw.get("name") or "").strip()
                if not key or key in seen:
                    continue
                seen.add(key)
                items.append(
                    {
                        "name": str(raw.get("name") or "").strip(),
                        "desc": str(raw.get("desc") or "").strip(),
                        "starred": bool(raw.get("starred")),
                        "user_id": str(raw.get("user_id") or "").strip(),
                        "url": str(raw.get("url") or "").strip(),
                    }
                )
                added += 1
                if len(items) >= limit:
                    break
            if len(items) >= limit:
                break
            if round_index >= 1 and added == 0:
                break
            self._scroll(page, FOLLOWING_SCROLL_SELECTOR, RELATION_SCROLL_DELTA)
        return items[:limit]

    def _extract_detail(self, page: CDPSession, note_id: str, comments: int) -> dict[str, Any]:
        detail = self._read(page, JS_NOTE_DETAIL)
        detail = detail if isinstance(detail, dict) else {}
        video_meta = normalize_video_meta(detail)
        if not detail.get("title") and not detail.get("desc") and not video_meta["video_url"]:
            state = self.login_state(page)
            if state.get("login_modal"):
                page.press_escape()
                self.throttle.wait()
                retry = self._read(page, JS_NOTE_DETAIL)
                detail = retry if isinstance(retry, dict) else {}
                video_meta = normalize_video_meta(detail)
        if not detail.get("title") and not detail.get("desc") and not video_meta["video_url"]:
            raise NotFoundError(
                f"未能读取笔记 {note_id} 的正文。",
                hint="该笔记可能已删除、需要登录，或链接缺少 xsec_token 参数。",
            )
        raw_comments = detail.get("comments")
        if isinstance(raw_comments, list):
            detail["comments"] = raw_comments[: max(0, comments)]
        return detail

    # ---------------------------------------------------------------- readers

    def fetch_following(self, *, limit: int = 50) -> dict[str, Any]:
        """Open the following-list panel of the logged-in account and read it slowly."""
        with self.client.open_page(EXPLORE_URL) as page:
            user_id = self._require_login(self.login_state(page), "导出关注列表")
            if user_id:
                page.navigate(profile_url(user_id))
                self.throttle.wait()
            opened = self._read(page, JS_OPEN_FOLLOWING) or {}
            if not opened.get("clicked"):
                raise NotFoundError(
                    "未能打开关注列表弹窗（.user-interactions 中没有「关注」入口）。",
                    hint="确认账号已登录且个人主页已加载完成。",
                )
            self.throttle.wait()
            items = self._collect_relations(page, limit)
        return {"user_id": user_id, "items": items}

    def fetch_blogger(
        self, user_id: str, *, limit: int = 10, details: bool = True, comments: int = 5
    ) -> dict[str, Any]:
        """Profile header plus the most recent notes, optionally with note details."""
        warnings: list[str] = []
        with self.client.open_page(profile_url(user_id)) as page:
            profile = self._read(page, JS_PROFILE)
            profile = profile if isinstance(profile, dict) else {}
            if not profile.get("name") and not profile.get("user_id"):
                state = self.login_state(page)
                if state.get("login_modal") or not state.get("logged_in"):
                    raise AuthRequiredError("读取博主主页需要登录态。", hint=LOGIN_HINT)
                raise NotFoundError(
                    f"未能读取博主 {user_id} 的主页。",
                    hint="确认用户 ID 正确，且该主页可访问。",
                )
            profile["user_id"] = str(profile.get("user_id") or user_id)
            profile["url"] = profile_url(user_id)
            cards = self._collect_cards(page, limit)
            notes: list[dict[str, Any]] = []
            for card in cards:
                note = normalize_card(card)
                if details and note["note_id"]:
                    target = note["href"] or note["url"]
                    try:
                        page.navigate(absolute_url(target))
                        self.throttle.wait()
                        detail = self._extract_detail(page, note["note_id"], comments)
                    except XhsCliError as exc:
                        warnings.append(
                            f"笔记 {note['note_id']} 详情读取失败（{exc.code}）：{exc}"
                        )
                    else:
                        note = merge_detail(note, detail)
                notes.append(note)
                self.throttle.wait()
        return {"profile": profile, "notes": notes, "warnings": warnings}

    def fetch_note(self, note_id: str, *, url: str = "", comments: int = 5) -> dict[str, Any]:
        """One note: title, body, images, date, counters and top comments."""
        target = absolute_url(url) if url else note_url(note_id)
        with self.client.open_page(target) as page:
            self.throttle.wait()
            detail = self._extract_detail(page, note_id, comments)
        note = normalize_card(
            {
                "note_id": str(detail.get("note_id") or note_id),
                "title": detail.get("title"),
                "author": detail.get("author"),
                "author_id": detail.get("author_id"),
                "likes": detail.get("likes"),
                "href": target,
            }
        )
        return merge_detail(note, detail)

    def fetch_tab(self, tab: str, *, limit: int = 20) -> dict[str, Any]:
        """Favorites / liked / browse history of the logged-in account."""
        if tab not in PROFILE_TABS:
            raise InvalidArgumentError(f"未知的标签页：{tab!r}（支持 fav / liked / history）。")
        with self.client.open_page(EXPLORE_URL) as page:
            user_id = self._require_login(self.login_state(page), "导出收藏 / 赞过 / 浏览记录")
            if not user_id:
                raise AuthRequiredError(
                    "未能从侧边栏识别当前登录账号的用户 ID。", hint=LOGIN_HINT
                )
            page.navigate(profile_url(user_id, tab=tab))
            self.throttle.wait()
            cards = self._collect_cards(page, limit)
        return {
            "user_id": user_id,
            "tab": tab,
            "items": [normalize_card(card) for card in cards],
        }

    def search(self, keyword: str, *, limit: int = 20) -> dict[str, Any]:
        """Keyword search result cards."""
        text = (keyword or "").strip()
        if not text:
            raise InvalidArgumentError("搜索关键词不能为空。")
        with self.client.open_page(search_url(text)) as page:
            state = self.login_state(page)
            if state.get("login_modal"):
                raise AuthRequiredError("搜索结果需要登录态。", hint=LOGIN_HINT)
            cards = self._collect_cards(page, limit)
        return {"keyword": text, "items": [normalize_card(card) for card in cards]}
