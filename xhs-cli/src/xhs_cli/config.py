"""Local configuration and the private blogger watch list (~/.config/xhs-cli, 0700 / 0600).

Layout (override the directory with --config-dir or XHS_CLI_CONFIG_DIR):

* config.json     - non-secret settings: cdp_url, min_delay, max_delay,
  default_out_dir, profile_dir, transcribe, ffmpeg_bin, whisper_bin,
  whisper_model, whisper_lang
* bloggers.json   - the user's private watch list
* chrome-profile/ - isolated, persistent browser profile used by "auth login"

The directory is created with mode 0700 and files are written atomically with mode
0600. No cookie, token or other credential is ever stored, read or printed.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from xhs_cli.errors import ConfigError, InvalidArgumentError
from xhs_cli.formatting import now_iso

DIR_MODE = 0o700
FILE_MODE = 0o600
CONFIG_FILENAME = "config.json"
BLOGGERS_FILENAME = "bloggers.json"
WRITE_LOG_FILENAME = "write-log.json"
PROFILE_DIR_NAME = "chrome-profile"

ENV_CONFIG_DIR = "XHS_CLI_CONFIG_DIR"
ENV_CDP_URL = "XHS_CLI_CDP_URL"
ENV_BROWSER = "XHS_CLI_BROWSER"
ENV_FFMPEG_BIN = "XHS_CLI_FFMPEG_BIN"
ENV_WHISPER_BIN = "XHS_CLI_WHISPER_BIN"
ENV_WHISPER_MODEL = "XHS_CLI_WHISPER_MODEL"
ENV_WHISPER_LANG = "XHS_CLI_WHISPER_LANG"

DEFAULT_CDP_URL = "http://127.0.0.1:9222"
DEFAULT_CDP_PORT = 9222
DEFAULT_MIN_DELAY = 1.2
DEFAULT_MAX_DELAY = 2.2
DEFAULT_WHISPER_LANG = "zh"
MIN_DELAY_FLOOR = 0.3
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

CONFIG_KEYS = (
    "cdp_url",
    "min_delay",
    "max_delay",
    "default_out_dir",
    "profile_dir",
    "transcribe",
    "ffmpeg_bin",
    "whisper_bin",
    "whisper_model",
    "whisper_lang",
)
BLOGGER_KEYS = (
    "id",
    "name",
    "url",
    "tags",
    "note",
    "added_at",
    "last_sync_at",
    "seen_note_ids",
)


def default_config_dir() -> Path:
    """Resolve the xhs-cli config directory (override with XHS_CLI_CONFIG_DIR)."""
    override = os.environ.get(ENV_CONFIG_DIR, "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "xhs-cli"


def is_loopback_host(host: str) -> bool:
    """True only for the local loopback names xhs-cli is allowed to talk to."""
    return (host or "").strip().lower() in LOOPBACK_HOSTS


def normalize_cdp_url(url: str) -> str:
    """Validate a CDP endpoint and return its canonical scheme://host:port form."""
    raw = (url or "").strip()
    if not raw:
        raise InvalidArgumentError("CDP 地址不能为空。")
    parsed = urllib.parse.urlsplit(raw if "://" in raw else f"http://{raw}")
    if parsed.scheme not in ("http", "https"):
        raise InvalidArgumentError(f"CDP 地址只支持 http/https：{raw!r}")
    host = (parsed.hostname or "").lower()
    if not is_loopback_host(host):
        raise InvalidArgumentError(
            f"CDP 地址必须是本机 loopback（127.0.0.1 / localhost / ::1）：{raw!r}"
        )
    if parsed.username or parsed.password:
        raise InvalidArgumentError("CDP 地址不能包含用户名或密码。")
    if parsed.path not in ("", "/"):
        raise InvalidArgumentError(f"CDP 地址不能包含路径：{raw!r}")
    try:
        port = parsed.port
    except ValueError:
        raise InvalidArgumentError(f"CDP 端口无效：{raw!r}") from None
    port = port or DEFAULT_CDP_PORT
    netloc = f"[{host}]" if ":" in host else host
    return f"{parsed.scheme}://{netloc}:{port}"


def cdp_port(cdp_url: str) -> int:
    """Port of a CDP URL (normalized first)."""
    parsed = urllib.parse.urlsplit(normalize_cdp_url(cdp_url))
    return parsed.port or DEFAULT_CDP_PORT


def _mode_octal(path: Path) -> str:
    return oct(stat.S_IMODE(path.stat().st_mode))


def _is_mode_exact(path: Path, expected: int) -> bool:
    return stat.S_IMODE(path.stat().st_mode) == expected


def atomic_write_text(path: Path, text: str, *, mode: int = FILE_MODE) -> Path:
    """Write text atomically: mkstemp + fchmod + os.replace, never a partial file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_path, path)
        os.chmod(path, mode)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return path


def atomic_write_json(path: Path, payload: Any, *, mode: int = FILE_MODE) -> Path:
    """Serialize payload as JSON and write it atomically."""
    data = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    return atomic_write_text(path, data, mode=mode)


def require_delay(value: object, name: str) -> float:
    """Validate a delay the user asked for explicitly (never below the safety floor)."""
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise InvalidArgumentError(f"{name} 必须是数字（秒）。") from None
    if number < MIN_DELAY_FLOOR:
        raise InvalidArgumentError(
            f"{name}={number} 低于安全下限 {MIN_DELAY_FLOOR} 秒：xhs-cli 禁止高频抓取。"
        )
    return number


def coerce_delays(min_delay: object, max_delay: object) -> tuple[float, float, list[str]]:
    """Leniently read stored delays; returns (min, max, warnings)."""
    warnings: list[str] = []

    def one(value: object, default: float, name: str) -> float:
        if value in (None, ""):
            return default
        try:
            number = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            warnings.append(f"{name} 不是数字，已使用默认值 {default}。")
            return default
        if number < MIN_DELAY_FLOOR:
            warnings.append(f"{name}={number} 低于安全下限 {MIN_DELAY_FLOOR} 秒，已提升。")
            return MIN_DELAY_FLOOR
        return number

    low = one(min_delay, DEFAULT_MIN_DELAY, "min_delay")
    high = one(max_delay, DEFAULT_MAX_DELAY, "max_delay")
    if low > high:
        warnings.append(f"min_delay={low} 大于 max_delay={high}，已交换。")
        low, high = high, low
    return low, high, warnings


@dataclass
class Config:
    """Non-secret settings; never holds cookies, tokens or account identifiers."""

    cdp_url: str = DEFAULT_CDP_URL
    min_delay: float = DEFAULT_MIN_DELAY
    max_delay: float = DEFAULT_MAX_DELAY
    default_out_dir: str = ""
    profile_dir: str = ""
    transcribe: bool = False
    ffmpeg_bin: str = ""
    whisper_bin: str = ""
    whisper_model: str = ""
    whisper_lang: str = DEFAULT_WHISPER_LANG
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cdp_url": self.cdp_url,
            "min_delay": self.min_delay,
            "max_delay": self.max_delay,
            "default_out_dir": self.default_out_dir,
            "profile_dir": self.profile_dir,
            "transcribe": self.transcribe,
            "ffmpeg_bin": self.ffmpeg_bin,
            "whisper_bin": self.whisper_bin,
            "whisper_model": self.whisper_model,
            "whisper_lang": self.whisper_lang,
        }


def normalize_blogger(raw: dict[str, Any]) -> dict[str, Any]:
    """Coerce one watch-list record into the fixed field set."""
    tags = raw.get("tags")
    if isinstance(tags, str):
        tag_list = [part.strip() for part in tags.split(",") if part.strip()]
    elif isinstance(tags, list):
        tag_list = [str(part).strip() for part in tags if str(part).strip()]
    else:
        tag_list = []
    seen = raw.get("seen_note_ids")
    seen_ids = [str(item) for item in seen] if isinstance(seen, list) else []
    return {
        "id": str(raw.get("id") or "").strip(),
        "name": str(raw.get("name") or "").strip(),
        "url": str(raw.get("url") or "").strip(),
        "tags": tag_list,
        "note": str(raw.get("note") or ""),
        "added_at": str(raw.get("added_at") or ""),
        "last_sync_at": str(raw.get("last_sync_at") or ""),
        "seen_note_ids": seen_ids,
    }


def find_blogger(bloggers: list[dict[str, Any]], key: str) -> dict[str, Any] | None:
    """Find a watch-list record by exact id, then by case-insensitive name."""
    needle = str(key or "").strip()
    if not needle:
        return None
    for record in bloggers:
        if record.get("id") == needle:
            return record
    lowered = needle.lower()
    for record in bloggers:
        if str(record.get("name") or "").lower() == lowered:
            return record
    return None


def upsert_blogger(
    bloggers: list[dict[str, Any]], record: dict[str, Any]
) -> tuple[list[dict[str, Any]], dict[str, Any], bool]:
    """Add or update one record; returns (new list, stored record, created)."""
    updated = [dict(item) for item in bloggers]
    incoming = normalize_blogger(record)
    existing = find_blogger(updated, incoming["id"])
    if existing is None:
        updated.append(incoming)
        return updated, incoming, True
    for key in ("name", "url", "tags", "note"):
        if incoming[key]:
            existing[key] = incoming[key]
    return updated, existing, False


def remove_blogger(
    bloggers: list[dict[str, Any]], key: str
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Remove one record by id or name; returns (new list, removed record or None)."""
    target = find_blogger(bloggers, key)
    kept = [dict(item) for item in bloggers]
    if target is None:
        return kept, None
    return [item for item in kept if item.get("id") != target.get("id")], target


def new_blogger_record(
    *, user_id: str, name: str, url: str, tags: list[str], note: str
) -> dict[str, Any]:
    """Build a fresh watch-list record with an added_at stamp."""
    return normalize_blogger(
        {
            "id": user_id,
            "name": name,
            "url": url,
            "tags": tags,
            "note": note,
            "added_at": now_iso(),
            "last_sync_at": "",
            "seen_note_ids": [],
        }
    )


class ConfigStore:
    """Manages ~/.config/xhs-cli (directory 0700, files 0600)."""

    def __init__(self, config_dir: Path | str | None = None) -> None:
        self.config_dir = Path(config_dir).expanduser() if config_dir else default_config_dir()
        self.config_file = self.config_dir / CONFIG_FILENAME
        self.bloggers_file = self.config_dir / BLOGGERS_FILENAME
        self.write_log_file = self.config_dir / WRITE_LOG_FILENAME

    # ------------------------------------------------------------------ layout

    def ensure_dir(self) -> None:
        """Create the config directory with 0700 permissions."""
        self.config_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.config_dir, DIR_MODE)

    def exists(self) -> bool:
        return self.config_file.exists()

    def bloggers_exists(self) -> bool:
        return self.bloggers_file.exists()

    def profile_path(self, cfg: Config | None = None) -> Path:
        """Isolated browser profile directory used by auth login."""
        cfg = cfg or self.load_config()
        if cfg.profile_dir:
            return Path(cfg.profile_dir).expanduser()
        return self.config_dir / PROFILE_DIR_NAME

    def ensure_profile_dir(self, cfg: Config | None = None) -> Path:
        """Create the profile directory with 0700 permissions."""
        path = self.profile_path(cfg)
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, DIR_MODE)
        return path

    def _read_json(self, path: Path) -> dict[str, Any]:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigError(f"无法读取配置文件 {path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigError(f"配置文件结构异常: {path}")
        return raw

    # ------------------------------------------------------------------ config

    def load_config(self) -> Config:
        """Read config.json; invalid stored values fall back to defaults with a warning."""
        cfg = Config()
        if not self.config_file.exists():
            return cfg
        raw = self._read_json(self.config_file)
        stored_url = str(raw.get("cdp_url") or "").strip()
        if stored_url:
            try:
                cfg.cdp_url = normalize_cdp_url(stored_url)
            except InvalidArgumentError as exc:
                cfg.warnings.append(
                    f"config.json 中的 cdp_url 无效，已回退到 {DEFAULT_CDP_URL}：{exc}"
                )
        cfg.min_delay, cfg.max_delay, delay_warnings = coerce_delays(
            raw.get("min_delay"), raw.get("max_delay")
        )
        cfg.warnings.extend(delay_warnings)
        cfg.default_out_dir = str(raw.get("default_out_dir") or "").strip()
        cfg.profile_dir = str(raw.get("profile_dir") or "").strip()
        raw_transcribe = raw.get("transcribe")
        if isinstance(raw_transcribe, bool):
            cfg.transcribe = raw_transcribe
        elif raw_transcribe is not None:
            cfg.warnings.append("config.json 中的 transcribe 不是布尔值，已回退到 false。")
        cfg.ffmpeg_bin = str(raw.get("ffmpeg_bin") or "").strip()
        cfg.whisper_bin = str(raw.get("whisper_bin") or "").strip()
        cfg.whisper_model = str(raw.get("whisper_model") or "").strip()
        lang = str(raw.get("whisper_lang") or "").strip()
        cfg.whisper_lang = lang or DEFAULT_WHISPER_LANG
        return cfg

    def save_config(self, updates: dict[str, Any]) -> Config:
        """Validate and persist the given settings atomically; returns the new config."""
        cfg = self.load_config()
        data = cfg.to_dict()
        for key, value in updates.items():
            if key not in CONFIG_KEYS:
                raise InvalidArgumentError(f"未知的配置项：{key}")
            data[key] = value
        if "cdp_url" in updates:
            data["cdp_url"] = normalize_cdp_url(str(data["cdp_url"]))
        if "min_delay" in updates or "max_delay" in updates:
            low = require_delay(data.get("min_delay"), "min_delay")
            high = require_delay(data.get("max_delay"), "max_delay")
            if low > high:
                raise InvalidArgumentError(f"min_delay（{low}）不能大于 max_delay（{high}）。")
            data["min_delay"], data["max_delay"] = low, high
        if "default_out_dir" in updates:
            data["default_out_dir"] = str(data["default_out_dir"] or "").strip()
        if "profile_dir" in updates:
            data["profile_dir"] = str(data["profile_dir"] or "").strip()
        if "transcribe" in updates:
            if not isinstance(data["transcribe"], bool):
                raise InvalidArgumentError("transcribe 必须是布尔值。")
        for key in ("ffmpeg_bin", "whisper_bin", "whisper_model"):
            if key in updates:
                data[key] = str(data[key] or "").strip()
        if "whisper_lang" in updates:
            lang = str(data["whisper_lang"] or "").strip()
            data["whisper_lang"] = lang or DEFAULT_WHISPER_LANG
        self.ensure_dir()
        atomic_write_json(self.config_file, {"version": 1, **data})
        return self.load_config()

    # ---------------------------------------------------------------- bloggers

    def load_bloggers(self) -> list[dict[str, Any]]:
        """Read the private watch list; a missing file yields an empty list."""
        if not self.bloggers_file.exists():
            return []
        raw = self._read_json(self.bloggers_file)
        items = raw.get("bloggers")
        if not isinstance(items, list):
            return []
        return [normalize_blogger(item) for item in items if isinstance(item, dict)]

    def save_bloggers(self, bloggers: list[dict[str, Any]]) -> Path:
        """Persist the watch list atomically with 0600 permissions."""
        self.ensure_dir()
        payload = {"version": 1, "bloggers": [normalize_blogger(item) for item in bloggers]}
        return atomic_write_json(self.bloggers_file, payload)

    # --------------------------------------------------------------- write log

    def load_write_log(self) -> list[dict[str, Any]]:
        """Read local write timestamps (for anti-spam rate limiting only; no content/secrets)."""
        if not self.write_log_file.exists():
            return []
        raw = self._read_json(self.write_log_file)
        items = raw.get("events")
        if not isinstance(items, list):
            return []
        out: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                ts = float(item.get("ts"))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            action = str(item.get("action") or "").strip()
            if action:
                out.append({"ts": ts, "action": action})
        return out

    def save_write_log(self, events: list[dict[str, Any]]) -> Path:
        """Persist write-guard timestamps atomically with 0600 permissions."""
        self.ensure_dir()
        payload = {"version": 1, "events": events}
        return atomic_write_json(self.write_log_file, payload)

    # ------------------------------------------------------------- permissions

    def check_permissions(self) -> list[dict[str, Any]]:
        """Inspect directory and file modes for doctor / auth status."""
        checks: list[dict[str, Any]] = []

        if not self.config_dir.exists():
            checks.append(
                {
                    "path": str(self.config_dir),
                    "kind": "directory",
                    "expected": "0o700",
                    "actual": None,
                    "ok": True,
                    "note": "配置目录尚未创建（首次写入时将以 0700 创建）。",
                }
            )
            return checks

        checks.append(
            {
                "path": str(self.config_dir),
                "kind": "directory",
                "expected": "0o700",
                "actual": _mode_octal(self.config_dir),
                "ok": _is_mode_exact(self.config_dir, DIR_MODE),
            }
        )

        for path in (self.config_file, self.bloggers_file, self.write_log_file):
            if path.exists():
                checks.append(
                    {
                        "path": str(path),
                        "kind": "file",
                        "expected": "0o600",
                        "actual": _mode_octal(path),
                        "ok": _is_mode_exact(path, FILE_MODE),
                    }
                )

        profile = self.profile_path()
        if profile.exists():
            checks.append(
                {
                    "path": str(profile),
                    "kind": "directory",
                    "expected": "0o700",
                    "actual": _mode_octal(profile),
                    "ok": _is_mode_exact(profile, DIR_MODE),
                }
            )

        return checks

    def permission_warnings(self) -> list[str]:
        """Human-readable warnings for loose permissions (never includes values)."""
        warnings: list[str] = []
        for check in self.check_permissions():
            if check["ok"]:
                continue
            expected = str(check["expected"])
            warnings.append(
                f"权限告警: {check['path']} 当前权限 {check['actual']}，应为 {expected}，"
                f"请执行 chmod {expected.replace('0o', '')} 修复。"
            )
        return warnings
