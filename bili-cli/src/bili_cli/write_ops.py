"""Write-operation safety helpers: offline BV/AV conversion, dry-run preview and gentle throttling."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from bili_cli.config import Credentials, _atomic_write_json, default_config_dir
from bili_cli.errors import InvalidArgumentError
from bili_cli.formatting import mask_secret

BVID_RE = re.compile(r"^BV1[0-9A-Za-z]{9}$")

# Standard Bilibili BV <-> AV bijection constants (compatible with >= 2^32 aids).
_XOR_CODE = 23442827791579
_MASK_CODE = 2251799813685247
_MAX_AID = 1 << 51
_ALPHABET = "FcwAPNKTMug3GV5Lj7EJnHpWsx4tb8haYeviqBz6rkCy12mUSDQX9RdoZf"
_ALPHABET_INDEX = {ch: idx for idx, ch in enumerate(_ALPHABET)}
_BASE = len(_ALPHABET)

WRITE_STATE_FILENAME = "write_state.json"
DEFAULT_WRITE_INTERVAL_SECONDS = 2.0
ACTION_MIN_INTERVALS: dict[str, float] = {
    "watchlater.add": 2.0,
    "watchlater.remove": 2.0,
    "favorite.add": 2.0,
    "favorite.remove": 2.0,
    "like": 2.0,
    "like.undo": 2.0,
    "coin": 2.0,
    "follow": 3.0,
    "unfollow": 3.0,
    "comment.post": 10.0,
}

COMMENT_MAX_LENGTH = 1000


def bv2av(bvid: str) -> int:
    """Convert a Bilibili BV ID (BV1...) to its integer aid offline."""
    text = (bvid or "").strip()
    if not BVID_RE.match(text):
        raise InvalidArgumentError(f"无法识别的 BV 号：{bvid!r}。")
    chars = list(text)
    chars[3], chars[9] = chars[9], chars[3]
    chars[4], chars[7] = chars[7], chars[4]
    acc = 0
    for ch in chars[3:]:
        idx = _ALPHABET_INDEX.get(ch)
        if idx is None:
            raise InvalidArgumentError(f"BV 号包含非法字符：{bvid!r}。")
        acc = acc * _BASE + idx
    aid = (acc & _MASK_CODE) ^ _XOR_CODE
    if aid <= 0:
        raise InvalidArgumentError(f"无法从 BV 号解析有效 av 号：{bvid!r}。")
    return aid


def av2bv(aid: int) -> str:
    """Convert a positive integer aid to its Bilibili BV ID offline."""
    if not isinstance(aid, int) or isinstance(aid, bool) or aid <= 0 or aid >= _MAX_AID:
        raise InvalidArgumentError(f"无效的 av 号：{aid!r}。")
    chars = list("BV1000000000")
    value = (_MAX_AID | aid) ^ _XOR_CODE
    pos = len(chars) - 1
    while value > 0 and pos >= 3:
        chars[pos] = _ALPHABET[value % _BASE]
        value //= _BASE
        pos -= 1
    chars[3], chars[9] = chars[9], chars[3]
    chars[4], chars[7] = chars[7], chars[4]
    return "".join(chars)


def resolve_video_ids(target: str) -> tuple[str, int]:
    """Resolve a BV ID, av ID, or numeric aid into a normalized (bvid, aid) pair offline."""
    text = (target or "").strip()
    if BVID_RE.match(text):
        return text, bv2av(text)
    lowered = text.lower()
    if lowered.startswith("av") and lowered[2:].isdigit():
        aid = int(lowered[2:])
        if aid <= 0:
            raise InvalidArgumentError(f"无法识别的视频标识：{target!r}（av 号必须为正整数）。")
        return av2bv(aid), aid
    if text.isdigit():
        aid = int(text)
        if aid <= 0:
            raise InvalidArgumentError(f"无法识别的视频标识：{target!r}（av 号必须为正整数）。")
        return av2bv(aid), aid
    raise InvalidArgumentError(f"无法识别的视频标识：{target!r}（支持 BV 号或 av 号）。")


def required_interval(action: str) -> float:
    """Return the minimum interval in seconds for the given write action."""
    return max(DEFAULT_WRITE_INTERVAL_SECONDS, ACTION_MIN_INTERVALS.get(action, 0.0))


def redact_form_params(params: Mapping[str, Any], credentials: Credentials) -> dict[str, Any]:
    """Return a copy of form parameters with CSRF token masked so secrets never leak."""
    redacted: dict[str, Any] = {}
    for key, value in params.items():
        if key == "csrf":
            redacted[key] = (
                mask_secret(credentials.bili_jct) if credentials.bili_jct else "(missing:bili_jct)"
            )
        else:
            redacted[key] = value
    if "csrf" not in redacted:
        redacted["csrf"] = (
            mask_secret(credentials.bili_jct) if credentials.bili_jct else "(missing:bili_jct)"
        )
    return redacted


def missing_auth_warnings(credentials: Credentials) -> list[str]:
    """Describe missing login/CSRF credentials for dry-run previews without failing."""
    warnings: list[str] = []
    if not credentials.has_login:
        warnings.append(
            "当前未配置 SESSDATA 登录态；真实写入前请先执行 `bili-cli auth login` 扫码登录。"
        )
    if not credentials.bili_jct:
        warnings.append(
            "当前会话缺少 bili_jct CSRF Token；真实写入前请执行 `bili-cli auth login` 重新扫码登录。"
        )
    return warnings


class WriteThrottle:
    """Cross-process gentle write rate limiter stored in ~/.config/bili-cli/write_state.json.

    Stores only numeric UNIX timestamps (never cookies or user content).
    """

    def __init__(
        self,
        config_dir: Path | None = None,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        default_interval: float = DEFAULT_WRITE_INTERVAL_SECONDS,
        action_intervals: Mapping[str, float] | None = None,
    ) -> None:
        self.config_dir = (config_dir or default_config_dir()).expanduser()
        self.state_file = self.config_dir / WRITE_STATE_FILENAME
        self._clock = clock
        self._sleep = sleep
        self._default_interval = max(0.0, float(default_interval))
        self._action_intervals = dict(
            ACTION_MIN_INTERVALS if action_intervals is None else action_intervals
        )

    def interval_for(self, action: str) -> float:
        return max(self._default_interval, float(self._action_intervals.get(action, 0.0)))

    def _read_state(self) -> dict[str, Any]:
        if not self.state_file.exists():
            return {"last_write_at": 0.0, "actions": {}}
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"last_write_at": 0.0, "actions": {}}
        if not isinstance(raw, dict):
            return {"last_write_at": 0.0, "actions": {}}
        actions = raw.get("actions")
        return {
            "last_write_at": float(raw.get("last_write_at") or 0.0),
            "actions": dict(actions) if isinstance(actions, dict) else {},
        }

    def pending_wait(self, action: str) -> float:
        """Seconds remaining before the next write action should be sent."""
        now = float(self._clock())
        state = self._read_state()
        last_global = float(state.get("last_write_at") or 0.0)
        actions = state.get("actions") or {}
        last_action = float(actions.get(action) or 0.0)

        global_wait = (
            max(0.0, (last_global + self._default_interval) - now) if last_global > 0 else 0.0
        )
        action_interval = self.interval_for(action)
        action_wait = (
            max(0.0, (last_action + action_interval) - now) if last_action > 0 else 0.0
        )
        return max(global_wait, action_wait)

    def wait_if_needed(self, action: str) -> float:
        """Sleep gently when the previous write happened too recently; return seconds waited."""
        wait_seconds = self.pending_wait(action)
        if wait_seconds > 0:
            self._sleep(wait_seconds)
            return round(wait_seconds, 3)
        return 0.0

    def record(self, action: str) -> None:
        """Persist the latest write timestamp atomically with 0600 permissions."""
        now = float(self._clock())
        state = self._read_state()
        actions = dict(state.get("actions") or {})
        actions[action] = now
        payload = {"version": 1, "last_write_at": now, "actions": actions}
        _atomic_write_json(self.state_file, payload)
