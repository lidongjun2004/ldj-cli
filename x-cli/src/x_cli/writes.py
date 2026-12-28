"""Guarded, low-frequency write operations for x-cli.

Design principles:
* Read transport (`x_cli.client.HttpTransport`) remains strictly GET-only.
* Writes go through a dedicated, explicit abstraction (`WriteBackend`) with two
  implementations:
  1. `CDPWriteBackend`: executes low-frequency requests inside a real Chromium
     session over loopback Chrome DevTools Protocol (reusing `browser_login`).
  2. `GraphQLWriteBackend`: sends normalized POST requests with `ct0`
     (`x-csrf-token`), dynamic Bearer token and `OpsRegistry`-managed GraphQL
     `queryId` values (plus v1.1 friendships endpoints for follow/unfollow).
* Every write requires explicit `--yes` confirmation unless `--dry-run` is set.
* Every single CLI invocation performs at most one write operation
  (`MAX_OPS_PER_INVOCATION = 1`), guarded by persistent cooldown intervals and
  hourly/daily rolling caps stored in `write_state.json` (mode 0600).
* Secrets (`auth_token`, `ct0`, `bearer_token`) are never returned in previews,
  results or error payloads.
"""

from __future__ import annotations

import http.client
import json
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from x_cli import browser_login, parsers
from x_cli.client import (
    DEFAULT_TIMEOUT,
    USER_AGENT,
    X_API_BASE,
    X_GRAPHQL_BASE,
    XClient,
    _decode_json,
    _http_error,
    _looks_like_auth_error,
)
from x_cli.config import Config, ConfigStore
from x_cli.errors import (
    ApiError,
    AuthError,
    AuthRequiredError,
    BrowserError,
    BrowserNotFoundError,
    ConfigError,
    ConfirmationRequiredError,
    NetworkError,
    NotFoundError,
    OpsUnavailableError,
    RateLimitError,
    UsageError,
    XCliError,
)
from x_cli.graphql import X_HOME_URL, OpsRegistry, build_features

MAX_OPS_PER_INVOCATION = 1
MAX_TWEET_LENGTH = 280

WRITE_ALLOWED_METHODS = frozenset({"POST"})
WRITE_ALLOWED_HOSTS = frozenset({"x.com"})

WRITE_BACKENDS = ("auto", "cdp", "http")
SOURCE_WRITE_HTTP = "x_graphql_write"
SOURCE_WRITE_CDP = "x_cdp"
SOURCE_DRY_RUN = "dry_run"

X_FRIENDSHIPS_CREATE_URL = f"{X_API_BASE}/1.1/friendships/create.json"
X_FRIENDSHIPS_DESTROY_URL = f"{X_API_BASE}/1.1/friendships/destroy.json"

HOUR_SECONDS = 3600.0
DAY_SECONDS = 86400.0

# Conservative default pacing and rolling caps.
DEFAULT_MIN_INTERVAL_SECONDS = 15.0
DEFAULT_POST_MIN_INTERVAL_SECONDS = 30.0
DEFAULT_MAX_PER_HOUR = 10
DEFAULT_MAX_PER_DAY = 30
DEFAULT_POST_MAX_PER_HOUR = 3
DEFAULT_POST_MAX_PER_DAY = 10

# Hard safety bounds: config overrides may tighten or adjust within these limits,
# never disable throttling altogether.
HARD_MIN_INTERVAL_FLOOR = 5.0
HARD_POST_MIN_INTERVAL_FLOOR = 15.0
HARD_INTERVAL_CEILING = 3600.0
HARD_MAX_PER_HOUR_CEILING = 30
HARD_MAX_PER_DAY_CEILING = 100
HARD_POST_MAX_PER_HOUR_CEILING = 10
HARD_POST_MAX_PER_DAY_CEILING = 30

WRITE_ACTIONS = (
    "post",
    "like",
    "unlike",
    "bookmark",
    "unbookmark",
    "repost",
    "unrepost",
    "follow",
    "unfollow",
)

ACTION_TO_OPERATION: dict[str, str] = {
    "post": "CreateTweet",
    "like": "FavoriteTweet",
    "unlike": "UnfavoriteTweet",
    "bookmark": "CreateBookmark",
    "unbookmark": "DeleteBookmark",
    "repost": "CreateRetweet",
    "unrepost": "DeleteRetweet",
}

_AUTH_HINT = "Run x-cli auth login, or x-cli auth set --cookie-string '...' as a fallback."
_CONFIRM_HINT = "Preview safely with --dry-run first, then re-run with --yes to execute."


# -- input normalisation -------------------------------------------------
def normalize_post_text(value: str) -> str:
    """Validate tweet / reply text."""
    raw = "" if value is None else str(value)
    if "\x00" in raw:
        raise UsageError("Tweet text must not contain NUL bytes.")
    cleaned = raw.strip()
    if not cleaned:
        raise UsageError("Tweet text must not be empty.", hint="Pass --text 'your message'.")
    if len(cleaned) > MAX_TWEET_LENGTH:
        raise UsageError(
            f"Tweet text is {len(cleaned)} characters; standard limit is {MAX_TWEET_LENGTH}.",
            details={"length": len(cleaned), "limit": MAX_TWEET_LENGTH},
        )
    return cleaned


def normalize_backend(value: str) -> str:
    cleaned = (value or "auto").strip().lower()
    if cleaned not in WRITE_BACKENDS:
        raise UsageError(
            f"Unsupported write backend: {value!r}.",
            hint=f"Choose one of: {', '.join(WRITE_BACKENDS)}.",
        )
    return cleaned


def normalize_cdp_port(value: int | None) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or not (1 <= value <= 65535):
        raise UsageError(f"Invalid --cdp-port value: {value!r} (expected 1-65535).")
    return value


# -- write intents & specs -----------------------------------------------
@dataclass(frozen=True)
class WriteIntent:
    """Validated single write action."""

    action: str
    text: str = ""
    reply_to: str = ""
    tweet_id: str = ""
    handle: str = ""

    def target_summary(self) -> dict[str, Any]:
        if self.action == "post":
            return {
                "text": self.text,
                "text_length": len(self.text),
                "reply_to": self.reply_to or None,
            }
        if self.action in ("follow", "unfollow"):
            return {"handle": self.handle}
        return {"tweet_id": self.tweet_id}


def build_intent(
    action: str,
    *,
    text: str = "",
    reply_to: str = "",
    tweet_id: str = "",
    handle: str = "",
) -> WriteIntent:
    if action not in WRITE_ACTIONS:
        raise UsageError(f"Unknown write action: {action!r}.")
    if action == "post":
        cleaned_text = normalize_post_text(text)
        cleaned_reply = parsers.normalize_tweet_id(reply_to) if (reply_to or "").strip() else ""
        return WriteIntent(action="post", text=cleaned_text, reply_to=cleaned_reply)
    if action in ("follow", "unfollow"):
        return WriteIntent(action=action, handle=parsers.normalize_handle(handle))
    return WriteIntent(action=action, tweet_id=parsers.normalize_tweet_id(tweet_id))


@dataclass(frozen=True)
class WriteRequestSpec:
    """Normalized outbound POST request description (secret-free)."""

    action: str
    method: str
    url: str
    content_type: str
    referer: str
    payload: dict[str, Any]
    operation: str = ""
    requires_user_lookup: bool = False

    def encode_body(self) -> bytes:
        if self.content_type.startswith("application/x-www-form-urlencoded"):
            return urllib.parse.urlencode(self.payload).encode("utf-8")
        return json.dumps(self.payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

    def to_preview_dict(self) -> dict[str, Any]:
        return {
            "method": self.method,
            "url": self.url,
            "operation": self.operation or None,
            "content_type": self.content_type,
            "referer": self.referer,
            "csrf_header": "x-csrf-token (ct0)",
            "auth_scheme": "OAuth2Session + Bearer",
            "requires_user_lookup": self.requires_user_lookup,
            "payload": self.payload,
        }


def build_request_spec(
    intent: WriteIntent,
    *,
    query_id: str = "",
    features: Mapping[str, Any] | None = None,
    user_id: str = "",
) -> WriteRequestSpec:
    """Build the exact POST spec for any supported write action."""
    if intent.action in ("follow", "unfollow"):
        url = (
            X_FRIENDSHIPS_CREATE_URL
            if intent.action == "follow"
            else X_FRIENDSHIPS_DESTROY_URL
        )
        return WriteRequestSpec(
            action=intent.action,
            method="POST",
            url=url,
            content_type="application/x-www-form-urlencoded",
            referer=f"https://x.com/{intent.handle}",
            payload={
                "user_id": user_id or f"<lookup:{intent.handle}>",
                "include_profile_interstitial_type": "1",
                "skip_status": "true",
            },
            operation="",
            requires_user_lookup=not bool(user_id),
        )

    operation = ACTION_TO_OPERATION[intent.action]
    qid = query_id or f"<{operation}_queryId>"
    url = f"{X_GRAPHQL_BASE}/{qid}/{operation}"

    if intent.action == "post":
        variables: dict[str, Any] = {
            "tweet_text": intent.text,
            "dark_request": False,
            "media": {"media_entities": [], "possibly_sensitive": False},
            "semantic_annotation_ids": [],
        }
        if intent.reply_to:
            variables["reply"] = {
                "in_reply_to_tweet_id": intent.reply_to,
                "exclude_reply_user_ids": [],
            }
        payload: dict[str, Any] = {
            "variables": variables,
            "features": build_features(dict(features) if features else None),
            "queryId": qid,
        }
        referer = (
            f"https://x.com/i/status/{intent.reply_to}"
            if intent.reply_to
            else "https://x.com/compose/post"
        )
        return WriteRequestSpec(
            action="post",
            method="POST",
            url=url,
            content_type="application/json",
            referer=referer,
            payload=payload,
            operation=operation,
        )

    if intent.action in ("like", "unlike", "bookmark", "unbookmark"):
        variables = {"tweet_id": intent.tweet_id}
    elif intent.action == "repost":
        variables = {"tweet_id": intent.tweet_id, "dark_request": False}
    elif intent.action == "unrepost":
        variables = {"source_tweet_id": intent.tweet_id, "dark_request": False}
    else:  # pragma: no cover - guarded by build_intent
        raise UsageError(f"Unsupported write action: {intent.action!r}.")

    return WriteRequestSpec(
        action=intent.action,
        method="POST",
        url=url,
        content_type="application/json",
        referer=f"https://x.com/i/status/{intent.tweet_id}",
        payload={"variables": variables, "queryId": qid},
        operation=operation,
    )


# -- throttling & rolling quota guard ------------------------------------
@dataclass(frozen=True)
class WriteLimits:
    """Bounded conservative pacing and quota settings."""

    min_interval_seconds: float = DEFAULT_MIN_INTERVAL_SECONDS
    post_min_interval_seconds: float = DEFAULT_POST_MIN_INTERVAL_SECONDS
    max_per_hour: int = DEFAULT_MAX_PER_HOUR
    max_per_day: int = DEFAULT_MAX_PER_DAY
    post_max_per_hour: int = DEFAULT_POST_MAX_PER_HOUR
    post_max_per_day: int = DEFAULT_POST_MAX_PER_DAY

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> WriteLimits:
        if not raw:
            return cls()

        def _float(key: str, default: float, low: float, high: float) -> float:
            if key not in raw:
                return default
            val = raw[key]
            if isinstance(val, bool) or not isinstance(val, int | float):
                raise ConfigError(f"write_limits.{key} must be a number.")
            fval = float(val)
            if not (low <= fval <= high):
                raise ConfigError(
                    f"write_limits.{key} must be between {low} and {high} seconds."
                )
            return fval

        def _int(key: str, default: int, low: int, high: int) -> int:
            if key not in raw:
                return default
            val = raw[key]
            if isinstance(val, bool) or not isinstance(val, int):
                raise ConfigError(f"write_limits.{key} must be an integer.")
            if not (low <= val <= high):
                raise ConfigError(f"write_limits.{key} must be between {low} and {high}.")
            return val

        limits = cls(
            min_interval_seconds=_float(
                "min_interval_seconds",
                DEFAULT_MIN_INTERVAL_SECONDS,
                HARD_MIN_INTERVAL_FLOOR,
                HARD_INTERVAL_CEILING,
            ),
            post_min_interval_seconds=_float(
                "post_min_interval_seconds",
                DEFAULT_POST_MIN_INTERVAL_SECONDS,
                HARD_POST_MIN_INTERVAL_FLOOR,
                HARD_INTERVAL_CEILING,
            ),
            max_per_hour=_int("max_per_hour", DEFAULT_MAX_PER_HOUR, 1, HARD_MAX_PER_HOUR_CEILING),
            max_per_day=_int("max_per_day", DEFAULT_MAX_PER_DAY, 1, HARD_MAX_PER_DAY_CEILING),
            post_max_per_hour=_int(
                "post_max_per_hour", DEFAULT_POST_MAX_PER_HOUR, 1, HARD_POST_MAX_PER_HOUR_CEILING
            ),
            post_max_per_day=_int(
                "post_max_per_day", DEFAULT_POST_MAX_PER_DAY, 1, HARD_POST_MAX_PER_DAY_CEILING
            ),
        )
        if limits.max_per_hour > limits.max_per_day:
            raise ConfigError("write_limits.max_per_hour must not exceed max_per_day.")
        if limits.post_max_per_hour > limits.post_max_per_day:
            raise ConfigError("write_limits.post_max_per_hour must not exceed post_max_per_day.")
        return limits

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_ops_per_invocation": MAX_OPS_PER_INVOCATION,
            "min_interval_seconds": self.min_interval_seconds,
            "post_min_interval_seconds": self.post_min_interval_seconds,
            "max_per_hour": self.max_per_hour,
            "max_per_day": self.max_per_day,
            "post_max_per_hour": self.post_max_per_hour,
            "post_max_per_day": self.post_max_per_day,
        }


def _default_jitter() -> float:
    return random.uniform(0.2, 0.8)


class WriteGuard:
    """Enforces gentle intervals and rolling hourly/daily caps using write_state.json."""

    def __init__(
        self,
        store: ConfigStore,
        limits: WriteLimits | None = None,
        *,
        now: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[], float] = _default_jitter,
    ) -> None:
        self._store = store
        self.limits = limits or WriteLimits()
        self._now = now
        self._sleep = sleep
        self._jitter = jitter

    def _recent_events(self, current: float) -> list[dict[str, Any]]:
        raw = self._store.read_write_state()
        events = raw.get("events")
        if not isinstance(events, list):
            return []
        cutoff = current - DAY_SECONDS
        cleaned: list[dict[str, Any]] = []
        for item in events:
            if not isinstance(item, dict):
                continue
            ts = item.get("ts")
            action = str(item.get("action") or "")
            if isinstance(ts, int | float) and cutoff <= float(ts) <= current + 60.0 and action:
                cleaned.append({"ts": float(ts), "action": action})
        cleaned.sort(key=lambda entry: entry["ts"])
        return cleaned

    def _evaluate(self, action: str, current: float) -> dict[str, Any]:
        events = self._recent_events(current)
        hour_cutoff = current - HOUR_SECONDS

        total_day = len(events)
        total_hour = sum(1 for item in events if item["ts"] >= hour_cutoff)
        post_events = [item for item in events if item["action"] == "post"]
        post_day = len(post_events)
        post_hour = sum(1 for item in post_events if item["ts"] >= hour_cutoff)

        last_any_ts = events[-1]["ts"] if events else None
        last_post_ts = post_events[-1]["ts"] if post_events else None

        min_interval = (
            self.limits.post_min_interval_seconds
            if action == "post"
            else self.limits.min_interval_seconds
        )
        retry_after = 0.0
        reason = ""
        error_code = ""

        # 1. Rolling window caps (cannot be bypassed with --wait).
        if total_day >= self.limits.max_per_day:
            oldest = events[0]["ts"]
            retry_after = max(1.0, (oldest + DAY_SECONDS) - current)
            reason = f"Daily write limit reached ({total_day}/{self.limits.max_per_day})."
            error_code = "WRITE_LIMIT_EXCEEDED"
        elif total_hour >= self.limits.max_per_hour:
            hour_events = [item for item in events if item["ts"] >= hour_cutoff]
            oldest_hour = hour_events[0]["ts"]
            retry_after = max(1.0, (oldest_hour + HOUR_SECONDS) - current)
            reason = f"Hourly write limit reached ({total_hour}/{self.limits.max_per_hour})."
            error_code = "WRITE_LIMIT_EXCEEDED"
        elif action == "post" and post_day >= self.limits.post_max_per_day:
            oldest_post = post_events[0]["ts"]
            retry_after = max(1.0, (oldest_post + DAY_SECONDS) - current)
            reason = f"Daily post limit reached ({post_day}/{self.limits.post_max_per_day})."
            error_code = "WRITE_LIMIT_EXCEEDED"
        elif action == "post" and post_hour >= self.limits.post_max_per_hour:
            hour_posts = [item for item in post_events if item["ts"] >= hour_cutoff]
            oldest_post_hour = hour_posts[0]["ts"]
            retry_after = max(1.0, (oldest_post_hour + HOUR_SECONDS) - current)
            reason = f"Hourly post limit reached ({post_hour}/{self.limits.post_max_per_hour})."
            error_code = "WRITE_LIMIT_EXCEEDED"
        else:
            # 2. Gentle cooldown interval between consecutive writes.
            wait_any = (
                max(0.0, (last_any_ts + self.limits.min_interval_seconds) - current)
                if last_any_ts is not None
                else 0.0
            )
            wait_post = (
                max(0.0, (last_post_ts + self.limits.post_min_interval_seconds) - current)
                if action == "post" and last_post_ts is not None
                else 0.0
            )
            cooldown = max(wait_any, wait_post)
            if cooldown > 0.0:
                retry_after = cooldown
                reason = (
                    f"Write cooldown active; wait {cooldown:.1f}s "
                    f"(minimum interval {min_interval:.0f}s)."
                )
                error_code = "WRITE_THROTTLED"

        return {
            "action": action,
            "allowed_now": not bool(error_code),
            "error_code": error_code or None,
            "reason": reason or None,
            "retry_after_seconds": round(retry_after, 2),
            "min_interval_seconds": min_interval,
            "max_ops_per_invocation": MAX_OPS_PER_INVOCATION,
            "hour_used": post_hour if action == "post" else total_hour,
            "hour_limit": (
                self.limits.post_max_per_hour if action == "post" else self.limits.max_per_hour
            ),
            "day_used": post_day if action == "post" else total_day,
            "day_limit": (
                self.limits.post_max_per_day if action == "post" else self.limits.max_per_day
            ),
            "total_hour_used": total_hour,
            "total_hour_limit": self.limits.max_per_hour,
            "total_day_used": total_day,
            "total_day_limit": self.limits.max_per_day,
            "last_write_at": last_any_ts,
        }

    def inspect(self, action: str) -> dict[str, Any]:
        """Read-only snapshot of pacing and rolling caps (never mutates disk)."""
        return self._evaluate(action, self._now())

    def acquire(self, action: str, *, wait: bool = False) -> dict[str, Any]:
        """Verify guard constraints; optionally sleep through cooldown when wait=True."""
        snapshot = self._evaluate(action, self._now())
        waited = 0.0
        if not snapshot["allowed_now"]:
            code = snapshot["error_code"] or "WRITE_THROTTLED"
            if code == "WRITE_THROTTLED" and wait:
                delay = float(snapshot["retry_after_seconds"]) + max(0.0, float(self._jitter()))
                if delay > 0.0:
                    self._sleep(delay)
                    waited = round(delay, 2)
                snapshot = self._evaluate(action, self._now())
            if not snapshot["allowed_now"]:
                code = snapshot["error_code"] or "WRITE_THROTTLED"
                hint = (
                    "Wait for the cooldown to finish, or pass --wait to pause automatically."
                    if code == "WRITE_THROTTLED"
                    else "Wait for the rolling window to reset before issuing more writes."
                )
                raise RateLimitError(
                    str(snapshot["reason"] or "Write throttled."),
                    code=code,
                    hint=hint,
                    details={
                        "action": action,
                        "retry_after_seconds": snapshot["retry_after_seconds"],
                        "hour_used": snapshot["hour_used"],
                        "hour_limit": snapshot["hour_limit"],
                        "day_used": snapshot["day_used"],
                        "day_limit": snapshot["day_limit"],
                    },
                )
        snapshot["waited_seconds"] = waited
        return snapshot

    def record(self, action: str) -> dict[str, Any]:
        """Persist one executed write event and return the updated snapshot."""
        current = self._now()
        events = self._recent_events(current)
        events.append({"ts": current, "action": action})
        self._store.write_write_state({"version": 1, "events": events})
        return self._evaluate(action, current)

    def summary(self) -> dict[str, Any]:
        """Diagnostic summary for `doctor`."""
        current = self._now()
        events = self._recent_events(current)
        hour_cutoff = current - HOUR_SECONDS
        total_hour = sum(1 for item in events if item["ts"] >= hour_cutoff)
        post_day = sum(1 for item in events if item["action"] == "post")
        post_hour = sum(
            1 for item in events if item["action"] == "post" and item["ts"] >= hour_cutoff
        )
        return {
            "limits": self.limits.to_dict(),
            "usage": {
                "total_hour_used": total_hour,
                "total_day_used": len(events),
                "post_hour_used": post_hour,
                "post_day_used": post_day,
                "last_write_at": events[-1]["ts"] if events else None,
            },
        }


# -- response parsing ----------------------------------------------------
def _extract_graphql_data(
    operation: str, payload: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    errors = payload.get("errors")
    warnings: list[str] = []
    if isinstance(errors, list) and errors:
        messages = [str(item.get("message") or item) for item in errors if isinstance(item, dict)]
        if not isinstance(payload.get("data"), dict):
            text = "; ".join(messages) or f"{operation} failed."
            if _looks_like_auth_error(messages):
                raise AuthError(
                    text,
                    hint="Refresh auth_token and ct0 via x-cli auth login or auth set.",
                    details={"operation": operation},
                )
            raise ApiError(text, details={"operation": operation})
        warnings.extend(messages)
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ApiError(f"{operation} response contained no data.", details={"operation": operation})
    return data, warnings


def parse_write_response(
    intent: WriteIntent, payload: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """Normalize X GraphQL / v1.1 write responses into a stable dict."""
    if intent.action in ("follow", "unfollow"):
        errors = payload.get("errors")
        if isinstance(errors, list) and errors:
            messages = [
                str(item.get("message") or item) for item in errors if isinstance(item, dict)
            ]
            text = "; ".join(messages) or f"{intent.action} failed."
            if _looks_like_auth_error(messages):
                raise AuthError(text, details={"action": intent.action, "handle": intent.handle})
            if any("not found" in msg.lower() or "cannot find" in msg.lower() for msg in messages):
                raise NotFoundError(text, details={"handle": intent.handle})
            raise ApiError(text, details={"action": intent.action, "handle": intent.handle})
        screen_name = str(payload.get("screen_name") or intent.handle)
        user_id = str(payload.get("id_str") or payload.get("id") or "")
        return (
            {
                "handle": screen_name,
                "user_id": user_id,
                "following": intent.action == "follow"
                and not bool(payload.get("follow_request_sent")),
                "follow_request_sent": bool(payload.get("follow_request_sent")),
            },
            [],
        )

    operation = ACTION_TO_OPERATION[intent.action]
    data, warnings = _extract_graphql_data(operation, payload)

    if intent.action == "post":
        created = data.get("create_tweet")
        tweet_results = created.get("tweet_results") if isinstance(created, dict) else None
        raw_result = tweet_results.get("result") if isinstance(tweet_results, dict) else None
        tweet = parsers.parse_tweet(raw_result) if isinstance(raw_result, dict) else None
        tweet_id = ""
        url = ""
        if tweet is not None:
            tweet_id = str(tweet.get("id") or "")
            url = str(tweet.get("url") or "")
        elif isinstance(raw_result, dict):
            tweet_id = str(raw_result.get("rest_id") or "")
            if tweet_id:
                url = f"https://x.com/i/status/{tweet_id}"
        if not tweet_id:
            raise ApiError(
                "CreateTweet succeeded without returning a tweet id.",
                details={"operation": operation},
            )
        result: dict[str, Any] = {
            "tweet_id": tweet_id,
            "url": url,
            "reply_to": intent.reply_to or None,
        }
        if tweet is not None:
            result["tweet"] = tweet
        return result, warnings

    if intent.action == "like":
        status = str(data.get("favorite_tweet") or "Done")
        return {"tweet_id": intent.tweet_id, "liked": True, "status": status}, warnings

    if intent.action == "unlike":
        status = str(data.get("unfavorite_tweet") or "Done")
        return {"tweet_id": intent.tweet_id, "liked": False, "status": status}, warnings

    if intent.action == "bookmark":
        status = str(data.get("tweet_bookmark_put") or "Done")
        return {"tweet_id": intent.tweet_id, "bookmarked": True, "status": status}, warnings

    if intent.action == "unbookmark":
        status = str(data.get("tweet_bookmark_delete") or "Done")
        return {"tweet_id": intent.tweet_id, "bookmarked": False, "status": status}, warnings

    if intent.action == "repost":
        node = data.get("create_retweet")
        rt_results = node.get("retweet_results") if isinstance(node, dict) else None
        rt_result = rt_results.get("result") if isinstance(rt_results, dict) else None
        retweet_id = str(rt_result.get("rest_id") or "") if isinstance(rt_result, dict) else ""
        return (
            {
                "tweet_id": intent.tweet_id,
                "reposted": True,
                "retweet_id": retweet_id or None,
            },
            warnings,
        )

    if intent.action == "unrepost":
        return {"tweet_id": intent.tweet_id, "reposted": False}, warnings

    raise UsageError(f"Unsupported write action: {intent.action!r}.")


# -- dedicated POST-only transport ---------------------------------------
class WriteHttpTransport:
    """Dedicated POST-only HTTPS transport strictly scoped to x.com with CSRF checks."""

    def __init__(self, *, proxy: str = "", timeout: float = DEFAULT_TIMEOUT) -> None:
        self.timeout = timeout
        handlers: list[urllib.request.BaseHandler] = []
        if proxy:
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        self._opener = urllib.request.build_opener(*handlers)

    def post(
        self,
        url: str,
        *,
        body: bytes,
        headers: Mapping[str, str],
    ) -> tuple[int, bytes]:
        return self.request("POST", url, body=body, headers=headers)

    def request(
        self,
        method: str,
        url: str,
        *,
        body: bytes = b"",
        headers: Mapping[str, str] | None = None,
    ) -> tuple[int, bytes]:
        upper = method.upper()
        if upper not in WRITE_ALLOWED_METHODS:
            raise UsageError(f"Write transport only allows POST, got {method!r}.")
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or (parsed.hostname or "") not in WRITE_ALLOWED_HOSTS:
            raise UsageError(
                f"Refusing write request to {url!r}: only https on {sorted(WRITE_ALLOWED_HOSTS)} is allowed."
            )
        hdrs = dict(headers or {})
        lower_keys = {k.lower(): v for k, v in hdrs.items()}
        if not str(lower_keys.get("x-csrf-token") or "").strip():
            raise AuthRequiredError("Write requests require x-csrf-token (ct0).", hint=_AUTH_HINT)
        cookie_hdr = str(lower_keys.get("cookie") or "")
        if "auth_token=" not in cookie_hdr or "ct0=" not in cookie_hdr:
            raise AuthRequiredError(
                "Write requests require auth_token and ct0 cookies.", hint=_AUTH_HINT
            )
        if not str(lower_keys.get("authorization") or "").startswith("Bearer "):
            raise OpsUnavailableError(
                "Write requests require a Bearer Authorization header.",
                code="BEARER_UNAVAILABLE",
            )

        request = urllib.request.Request(url, data=body, headers=hdrs, method="POST")
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            err_body = exc.read() if exc.fp is not None else b""
            raise _http_error(exc.code, url, err_body) from exc
        except urllib.error.URLError as exc:
            raise NetworkError(f"Write request to {parsed.hostname} failed: {exc.reason}") from exc
        except (TimeoutError, OSError, http.client.HTTPException) as exc:
            raise NetworkError(f"Write request to {parsed.hostname} failed: {exc}") from exc


# -- backend protocol & implementations ----------------------------------
@dataclass
class BackendResult:
    backend: str
    source: str
    spec: WriteRequestSpec
    result: dict[str, Any]
    warnings: list[str]
    attempted_write: bool = True


class WriteBackend(Protocol):
    name: str
    source: str

    def execute(self, intent: WriteIntent) -> BackendResult:
        """Execute a single validated write intent."""


class GraphQLWriteBackend:
    """Direct HTTP write backend using ct0 (x-csrf-token) and OpsRegistry queryIds."""

    name = "http"
    source = SOURCE_WRITE_HTTP

    def __init__(
        self,
        config: Config,
        store: ConfigStore,
        *,
        read_client: XClient | None = None,
        write_transport: WriteHttpTransport | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self.config = config
        self.store = store
        self.read_client = read_client or XClient(config, store, timeout=timeout)
        self.write_transport = write_transport or WriteHttpTransport(
            proxy=config.proxy, timeout=timeout
        )

    def _headers(self, spec: WriteRequestSpec) -> dict[str, str]:
        self.read_client.require_credentials(spec.action)
        return {
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "Authorization": f"Bearer {self.read_client.registry.bearer_token()}",
            "Content-Type": spec.content_type,
            "Cookie": f"auth_token={self.config.auth_token}; ct0={self.config.ct0}",
            "Origin": "https://x.com",
            "Referer": spec.referer,
            "x-csrf-token": self.config.ct0,
            "x-twitter-active-user": "yes",
            "x-twitter-auth-type": "OAuth2Session",
            "x-twitter-client-language": "en",
        }

    def execute(self, intent: WriteIntent) -> BackendResult:
        self.read_client.require_credentials(intent.action)
        user_id = ""
        query_id = ""
        if intent.action in ("follow", "unfollow"):
            profile = self.read_client.user_by_screen_name(intent.handle)
            user_id = str(profile["user"].get("id") or "")
            if not user_id:
                raise NotFoundError(
                    f"Could not resolve user id for @{intent.handle}.",
                    details={"handle": intent.handle},
                )
        else:
            operation = ACTION_TO_OPERATION[intent.action]
            query_id = self.read_client.registry.query_id(operation)

        spec = build_request_spec(
            intent,
            query_id=query_id,
            features=self.config.features,
            user_id=user_id,
        )
        headers = self._headers(spec)
        try:
            _status, body = self.write_transport.post(
                spec.url, body=spec.encode_body(), headers=headers
            )
        except NotFoundError as exc:
            if spec.operation:
                raise OpsUnavailableError(
                    f"GraphQL operation {spec.operation} returned HTTP 404 (queryId may have rotated).",
                    hint="Run x-cli doctor --refresh-ops, or update query_ids in config.json. "
                    "The write was not retried automatically.",
                    details={"operation": spec.operation, "http_status": 404},
                ) from exc
            raise

        payload = _decode_json(body, f"{intent.action} response")
        result, warnings = parse_write_response(intent, payload)
        return BackendResult(
            backend=self.name,
            source=self.source,
            spec=spec,
            result=result,
            warnings=warnings,
            attempted_write=True,
        )


def _cdp_eval_fetch(
    cdp: browser_login.CDPClient,
    url: str,
    *,
    method: str,
    headers: Mapping[str, str],
    body: str | None = None,
) -> tuple[int, bytes]:
    """Run a single same-origin fetch() inside the controlled browser tab."""
    init: dict[str, Any] = {
        "method": method,
        "credentials": "include",
        "headers": dict(headers),
    }
    if body is not None:
        init["body"] = body
    expression = (
        "(async () => {"
        f" const resp = await fetch({json.dumps(url)}, {json.dumps(init)});"
        " const text = await resp.text();"
        " return JSON.stringify({status: resp.status, body: text});"
        "})()"
    )
    result = cdp.call(
        "Runtime.evaluate",
        {"expression": expression, "awaitPromise": True, "returnByValue": True},
    )
    if isinstance(result.get("exceptionDetails"), dict):
        raise browser_login.CDPError(
            f"Browser fetch failed during {method} request.",
            details={"method": method},
        )
    value = result.get("result")
    raw = value.get("value") if isinstance(value, dict) else None
    if not isinstance(raw, str):
        raise browser_login.CDPError("Browser fetch returned an unexpected payload.")
    try:
        envelope = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise browser_login.CDPError("Browser fetch did not return valid JSON.") from exc
    status = int(envelope.get("status") or 0)
    body_text = str(envelope.get("body") or "")
    body_bytes = body_text.encode("utf-8")
    if status < 200 or status >= 300:
        raise _http_error(status, url, body_bytes)
    return status, body_bytes


class CDPWriteBackend:
    """Controlled Chromium CDP backend operating inside a real logged-in x.com session."""

    name = "cdp"
    source = SOURCE_WRITE_CDP

    def __init__(
        self,
        config: Config,
        store: ConfigStore,
        *,
        browser: str = "",
        profile_dir: str = "",
        cdp_port: int | None = None,
        timeout: float = browser_login.DEVTOOLS_STARTUP_TIMEOUT,
        read_client: XClient | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.browser = browser
        self.profile_dir = profile_dir
        self.cdp_port = normalize_cdp_port(cdp_port)
        self.timeout = timeout
        self.read_client = read_client

    def _connect_ws_url(self) -> tuple[str, Any]:
        """Return (ws_url, launched_proc_or_None)."""
        if self.cdp_port is not None:
            targets = browser_login.devtools_get_json(self.cdp_port, "/json/list")
            ws_url = browser_login.pick_page_target(targets)
            if not ws_url:
                raise BrowserError(
                    f"No page target found on DevTools port {self.cdp_port}.",
                    hint="Open https://x.com in that Chromium instance and try again.",
                )
            return ws_url, None

        browser_path = browser_login.find_browser(self.browser)
        profile = browser_login.resolve_profile_dir(self.profile_dir, store=self.store)
        port = browser_login.allocate_port()
        args = browser_login.build_browser_args(port=port, profile_dir=profile, url=X_HOME_URL)
        proc = browser_login.launch_browser(browser_path, args)
        try:
            ws_url = browser_login.wait_for_page_target(proc, port, timeout=self.timeout)
        except Exception:
            browser_login.shutdown_browser(proc)
            raise
        return ws_url, proc

    def _session_credentials(self, cdp: browser_login.CDPClient) -> dict[str, str]:
        """Read live auth_token/ct0 from the browser cookie jar (prefers browser ct0)."""
        cookies = browser_login.read_cookies(cdp)
        found, _rejected = browser_login.select_credentials(cookies)
        if "auth_token" in found and "ct0" in found:
            return found
        if self.config.has_credentials and "ct0" in found:
            return {"auth_token": self.config.auth_token, "ct0": found["ct0"]}
        if not found:
            raise AuthRequiredError(
                "No logged-in X session found in the controlled browser profile.",
                hint="Run x-cli auth login first, or pass --backend http with configured cookies.",
            )
        missing = [name for name in browser_login.COOKIE_NAMES if name not in found]
        raise AuthRequiredError(
            f"Browser session is missing required cookies: {', '.join(missing)}.",
            hint="Run x-cli auth login to refresh the browser profile.",
        )

    def _cdp_registry(
        self, cdp: browser_login.CDPClient, session_creds: Mapping[str, str]
    ) -> OpsRegistry:
        effective = Config(
            auth_token=session_creds.get("auth_token", self.config.auth_token),
            ct0=session_creds.get("ct0", self.config.ct0),
            proxy=self.config.proxy,
            bearer_token=self.config.bearer_token,
            write_backend=self.config.write_backend,
            write_limits=dict(self.config.write_limits),
            query_ids=dict(self.config.query_ids),
            features=dict(self.config.features),
            sources=dict(self.config.sources),
        )
        return OpsRegistry(
            effective,
            self.store,
            fetch=lambda url, *, authenticated: browser_login._cdp_fetch(
                cdp, url, authenticated=authenticated
            ),
        )

    def _resolve_user_id_via_cdp(
        self,
        cdp: browser_login.CDPClient,
        registry: OpsRegistry,
        *,
        handle: str,
        bearer: str,
        ct0: str,
    ) -> str:
        query_id = registry.query_id("UserByScreenName")
        variables = json.dumps(
            {"screen_name": handle, "withSafetyModeUserFields": True},
            separators=(",", ":"),
            ensure_ascii=False,
        )
        features = json.dumps(
            build_features(self.config.features),
            separators=(",", ":"),
            ensure_ascii=False,
        )
        query = urllib.parse.urlencode({"variables": variables, "features": features})
        url = f"{X_GRAPHQL_BASE}/{query_id}/UserByScreenName?{query}"
        headers = {
            "authorization": f"Bearer {bearer}",
            "x-csrf-token": ct0,
            "x-twitter-active-user": "yes",
            "x-twitter-auth-type": "OAuth2Session",
            "x-twitter-client-language": "en",
        }
        _status, body = _cdp_eval_fetch(cdp, url, method="GET", headers=headers)
        payload = _decode_json(body, "UserByScreenName response")
        data, _warnings = _extract_graphql_data("UserByScreenName", payload)
        container = data.get("user")
        inner = container.get("result") if isinstance(container, dict) else None
        user = parsers.parse_user(inner)
        if user is None or not user.get("id"):
            raise NotFoundError(f"User not found: {handle}", details={"handle": handle})
        return str(user["id"])

    def execute(self, intent: WriteIntent) -> BackendResult:
        ws_url, proc = self._connect_ws_url()
        try:
            with browser_login.CDPClient(ws_url) as cdp:
                session_creds = self._session_credentials(cdp)
                ct0 = session_creds["ct0"]
                registry = self._cdp_registry(cdp, session_creds)
                bearer = registry.bearer_token()

                user_id = ""
                query_id = ""
                if intent.action in ("follow", "unfollow"):
                    user_id = self._resolve_user_id_via_cdp(
                        cdp, registry, handle=intent.handle, bearer=bearer, ct0=ct0
                    )
                else:
                    operation = ACTION_TO_OPERATION[intent.action]
                    query_id = registry.query_id(operation)

                spec = build_request_spec(
                    intent,
                    query_id=query_id,
                    features=self.config.features,
                    user_id=user_id,
                )
                headers = {
                    "authorization": f"Bearer {bearer}",
                    "content-type": spec.content_type,
                    "x-csrf-token": ct0,
                    "x-twitter-active-user": "yes",
                    "x-twitter-auth-type": "OAuth2Session",
                    "x-twitter-client-language": "en",
                }
                try:
                    _status, body = _cdp_eval_fetch(
                        cdp,
                        spec.url,
                        method="POST",
                        headers=headers,
                        body=spec.encode_body().decode("utf-8"),
                    )
                except NotFoundError as exc:
                    if spec.operation:
                        raise OpsUnavailableError(
                            f"GraphQL operation {spec.operation} returned HTTP 404 "
                            "(queryId may have rotated).",
                            hint="Run x-cli doctor --refresh-ops, or update query_ids in config.json. "
                            "The write was not retried automatically.",
                            details={"operation": spec.operation, "http_status": 404},
                        ) from exc
                    raise
        finally:
            if proc is not None:
                browser_login.shutdown_browser(proc)

        payload = _decode_json(body, f"{intent.action} response")
        result, warnings = parse_write_response(intent, payload)
        return BackendResult(
            backend=self.name,
            source=self.source,
            spec=spec,
            result=result,
            warnings=warnings,
            attempted_write=True,
        )


# -- backend resolution & unified executor -------------------------------
def _profile_has_session(profile_dir: Path) -> bool:
    if not profile_dir.is_dir():
        return False
    try:
        return any(profile_dir.iterdir())
    except OSError:
        return False


def resolve_write_backend(
    requested: str,
    config: Config,
    store: ConfigStore,
    *,
    browser: str = "",
    profile_dir: str = "",
    cdp_port: int | None = None,
) -> tuple[str, str]:
    """Return (resolved_backend, reason). Never launches a browser."""
    choice = normalize_backend(requested or config.write_backend or "auto")
    if choice == "http":
        return "http", "selected explicitly (http)"
    if choice == "cdp":
        return "cdp", "selected explicitly (cdp)"

    if cdp_port is not None:
        return "cdp", f"auto selected cdp (--cdp-port {cdp_port})"

    candidate_profile = (
        Path(profile_dir).expanduser()
        if profile_dir.strip()
        else store.config_dir / browser_login.PROFILE_DIRNAME
    )
    if _profile_has_session(candidate_profile):
        try:
            browser_login.find_browser(browser)
        except BrowserNotFoundError:
            return "http", "auto fell back to http (no Chromium-based browser found)"
        return "cdp", "auto selected cdp (controlled browser profile available)"
    return "http", "auto selected http (no controlled browser profile initialized yet)"


class WriteExecutor:
    """Enforces --dry-run / --yes confirmation, throttling and backend dispatch."""

    def __init__(
        self,
        config: Config,
        store: ConfigStore,
        *,
        guard: WriteGuard | None = None,
        http_backend: WriteBackend | None = None,
        cdp_backend: WriteBackend | None = None,
        browser: str = "",
        profile_dir: str = "",
        cdp_port: int | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self.config = config
        self.store = store
        self.limits = WriteLimits.from_mapping(config.write_limits)
        self.guard = guard or WriteGuard(store, self.limits)
        self._http_backend = http_backend
        self._cdp_backend = cdp_backend
        self.browser = browser
        self.profile_dir = profile_dir
        self.cdp_port = normalize_cdp_port(cdp_port)
        self.timeout = timeout

    def _get_backend(self, name: str) -> WriteBackend:
        if name == "cdp":
            if self._cdp_backend is not None:
                return self._cdp_backend
            return CDPWriteBackend(
                self.config,
                self.store,
                browser=self.browser,
                profile_dir=self.profile_dir,
                cdp_port=self.cdp_port,
            )
        if self._http_backend is not None:
            return self._http_backend
        return GraphQLWriteBackend(self.config, self.store, timeout=self.timeout)

    def _preview(
        self,
        intent: WriteIntent,
        *,
        backend_name: str,
        backend_reason: str,
        yes_also_passed: bool,
    ) -> dict[str, Any]:
        # Purely offline preview: reads cache/config only, never touches network/browser/write_state.
        registry = OpsRegistry(self.config, self.store, fetch=None)
        known = registry.load_known_query_ids()
        operation = ACTION_TO_OPERATION.get(intent.action, "")
        query_id = known.get(operation, "") if operation else ""
        spec = build_request_spec(intent, query_id=query_id, features=self.config.features)
        guard_snapshot = self.guard.inspect(intent.action)
        warnings: list[str] = []
        if yes_also_passed:
            warnings.append("--dry-run takes precedence over --yes; no write was executed.")
        if not self.config.has_credentials and backend_name == "http":
            warnings.append("No X cookies configured; real execution will require x-cli auth login.")
        if operation and not query_id:
            warnings.append(
                f"queryId for {operation} is not cached yet; real execution will discover it "
                "or require x-cli doctor --refresh-ops."
            )
        if not guard_snapshot["allowed_now"] and guard_snapshot.get("reason"):
            warnings.append(f"Guard notice: {guard_snapshot['reason']}")
        return {
            "action": intent.action,
            "dry_run": True,
            "executed": False,
            "backend": backend_name,
            "backend_reason": backend_reason,
            "target": intent.target_summary(),
            "request": spec.to_preview_dict(),
            "guard": guard_snapshot,
            "credentials_configured": self.config.has_credentials,
            "warnings": warnings,
        }

    def run(
        self,
        intent: WriteIntent,
        *,
        dry_run: bool = False,
        yes: bool = False,
        backend: str = "",
        wait: bool = False,
    ) -> tuple[dict[str, Any], str, bool, list[str]]:
        """Run or preview a single write intent.

        Returns ``(data, source, authenticated, warnings)``.
        """
        resolved_backend, backend_reason = resolve_write_backend(
            backend,
            self.config,
            self.store,
            browser=self.browser,
            profile_dir=self.profile_dir,
            cdp_port=self.cdp_port,
        )

        if dry_run:
            preview = self._preview(
                intent,
                backend_name=resolved_backend,
                backend_reason=backend_reason,
                yes_also_passed=yes,
            )
            warnings = list(preview.pop("warnings", []))
            return preview, SOURCE_DRY_RUN, self.config.has_credentials, warnings

        if not yes:
            raise ConfirmationRequiredError(
                f"Refusing to execute '{intent.action}' without explicit --yes confirmation.",
                hint=_CONFIRM_HINT,
                details={
                    "action": intent.action,
                    "target": intent.target_summary(),
                    "backend": resolved_backend,
                },
            )

        if resolved_backend == "http" and not self.config.has_credentials:
            raise AuthRequiredError(
                f"{intent.action} requires X cookies.",
                hint=_AUTH_HINT,
            )

        guard_before = self.guard.acquire(intent.action, wait=wait)
        waited_seconds = guard_before.get("waited_seconds", 0.0)

        impl = self._get_backend(resolved_backend)
        try:
            outcome = impl.execute(intent)
        except XCliError as exc:
            # Record rate-limit responses from X as well to protect against hot loops.
            if exc.details.get("http_status") == 429:
                self.guard.record(intent.action)
            raise

        guard_after = self.guard.record(intent.action)
        guard_after["waited_seconds"] = waited_seconds

        data: dict[str, Any] = {
            "action": intent.action,
            "dry_run": False,
            "executed": True,
            "backend": outcome.backend,
            "backend_reason": backend_reason,
            "target": intent.target_summary(),
            "request": outcome.spec.to_preview_dict(),
            "result": outcome.result,
            "guard": guard_after,
        }
        return data, outcome.source, True, list(outcome.warnings)
