"""Local write rate limiter (~/.config/zhihu-cli/write_rate_limit.json).

Guards every real write command with two safety tiers:
- light: Cookie + x-xsrftoken writes (vote, thank, collect add/remove, follow/unfollow)
- content: Controlled browser CDP writes (comment, pin post)

Dry-run previews only inspect the state and never mutate the history file.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from zhihu_cli.config import DIR_MODE, FILE_MODE, _atomic_write_json
from zhihu_cli.errors import ConfigError, RateLimitError

RATE_LIMIT_FILENAME = "write_rate_limit.json"
ENV_MIN_WRITE_INTERVAL = "ZHIHU_CLI_MIN_WRITE_INTERVAL"
WINDOW_SECONDS = 3600.0


@dataclass(frozen=True, slots=True)
class RateLimitPolicy:
    """Per-tier throttle thresholds."""

    tier: str
    min_interval_seconds: float
    max_per_hour: int


DEFAULT_POLICIES: dict[str, RateLimitPolicy] = {
    "light": RateLimitPolicy(tier="light", min_interval_seconds=3.0, max_per_hour=30),
    "content": RateLimitPolicy(tier="content", min_interval_seconds=30.0, max_per_hour=10),
}


def resolve_policy(tier: str) -> RateLimitPolicy:
    """Resolve effective throttle policy for a write tier."""
    if tier not in DEFAULT_POLICIES:
        raise ConfigError(f"未知的写操作风控等级：{tier}")
    base = DEFAULT_POLICIES[tier]
    raw_override = os.environ.get(ENV_MIN_WRITE_INTERVAL, "").strip()
    if not raw_override:
        return base
    try:
        override = float(raw_override)
    except ValueError:
        return base
    if override < 0:
        return base
    return RateLimitPolicy(
        tier=base.tier,
        min_interval_seconds=override,
        max_per_hour=base.max_per_hour,
    )


class WriteRateLimiter:
    """Persistent sliding-window rate limiter stored next to config.json."""

    def __init__(
        self,
        config_dir: Path,
        *,
        clock: Any | None = None,
    ) -> None:
        self.config_dir = config_dir.expanduser()
        self.state_file = self.config_dir / RATE_LIMIT_FILENAME
        self._now = clock or time.time

    def _load_events(self) -> dict[str, list[dict[str, Any]]]:
        if not self.state_file.exists():
            return {}
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigError(f"读取节流状态文件 {self.state_file} 失败：{exc}") from exc
        if not isinstance(raw, dict):
            return {}
        tiers = raw.get("tiers")
        if not isinstance(tiers, dict):
            return {}
        cleaned: dict[str, list[dict[str, Any]]] = {}
        for tier, items in tiers.items():
            if not isinstance(tier, str) or not isinstance(items, list):
                continue
            valid: list[dict[str, Any]] = []
            for item in items:
                if isinstance(item, dict) and isinstance(item.get("ts"), int | float):
                    valid.append(
                        {
                            "ts": float(item["ts"]),
                            "action": str(item.get("action") or ""),
                        }
                    )
            cleaned[tier] = valid
        return cleaned

    def _save_events(self, events: dict[str, list[dict[str, Any]]]) -> None:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.config_dir, DIR_MODE)
        payload = {"version": 1, "tiers": events}
        _atomic_write_json(self.state_file, payload, mode=FILE_MODE)

    def _prune(self, items: list[dict[str, Any]], now: float) -> list[dict[str, Any]]:
        cutoff = now - WINDOW_SECONDS
        return [item for item in items if float(item["ts"]) > cutoff]

    def inspect(self, tier: str) -> dict[str, Any]:
        """Inspect current throttle state without recording a write."""
        policy = resolve_policy(tier)
        now = float(self._now())
        events = self._load_events()
        recent = sorted(self._prune(events.get(tier, []), now), key=lambda item: item["ts"])

        retry_after = 0.0
        reason: str | None = None
        if recent and policy.min_interval_seconds > 0:
            elapsed = now - float(recent[-1]["ts"])
            if elapsed < policy.min_interval_seconds:
                retry_after = max(retry_after, policy.min_interval_seconds - elapsed)
                reason = "min_interval"

        if len(recent) >= policy.max_per_hour:
            oldest = float(recent[0]["ts"])
            wait_window = max(0.0, (oldest + WINDOW_SECONDS) - now)
            if wait_window >= retry_after:
                retry_after = wait_window
                reason = "hourly_cap"

        return {
            "tier": policy.tier,
            "min_interval_seconds": policy.min_interval_seconds,
            "max_per_hour": policy.max_per_hour,
            "used_last_hour": len(recent),
            "remaining_this_hour": max(0, policy.max_per_hour - len(recent)),
            "allowed_now": retry_after <= 0.0,
            "retry_after_seconds": round(retry_after, 2),
            "reason": reason,
        }

    def check_and_record(self, tier: str, *, action: str) -> dict[str, Any]:
        """Verify throttle limits and persist the write timestamp atomically."""
        policy = resolve_policy(tier)
        now = float(self._now())
        events = self._load_events()
        pruned: dict[str, list[dict[str, Any]]] = {
            name: self._prune(items, now) for name, items in events.items()
        }
        recent = sorted(pruned.get(tier, []), key=lambda item: item["ts"])

        if recent and policy.min_interval_seconds > 0:
            elapsed = now - float(recent[-1]["ts"])
            if elapsed < policy.min_interval_seconds:
                wait = round(policy.min_interval_seconds - elapsed, 2)
                raise RateLimitError(
                    f"写操作触发本地频率保护（{tier} 最小间隔 {policy.min_interval_seconds:g}s），"
                    f"请等待约 {wait:g}s 后重试。",
                    hint="这是本地防风控保护；如需预览请使用 --dry-run。",
                )

        if len(recent) >= policy.max_per_hour:
            oldest = float(recent[0]["ts"])
            wait = round(max(1.0, (oldest + WINDOW_SECONDS) - now), 1)
            raise RateLimitError(
                f"写操作触发本地小时上限保护（{tier} 近 1 小时已执行 {len(recent)}/{policy.max_per_hour} 次），"
                f"约 {wait:g}s 后释放配额。",
                hint="请降低写操作频率，避免触发知乎账号风控。",
            )

        recent.append({"ts": now, "action": action})
        pruned[tier] = recent
        self._save_events(pruned)

        return {
            "tier": policy.tier,
            "min_interval_seconds": policy.min_interval_seconds,
            "max_per_hour": policy.max_per_hour,
            "used_last_hour": len(recent),
            "remaining_this_hour": max(0, policy.max_per_hour - len(recent)),
            "allowed_now": True,
            "retry_after_seconds": 0.0,
            "reason": None,
        }
