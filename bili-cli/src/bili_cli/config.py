"""Secure local configuration and cookie store (~/.config/bili-cli, 0700 / 0600)."""

from __future__ import annotations

import json
import os
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bili_cli.errors import ConfigError
from bili_cli.formatting import mask_secret

DIR_MODE = 0o700
FILE_MODE = 0o600
CONFIG_FILENAME = "config.json"

# config field name -> cookie name sent to bilibili.com
COOKIE_FIELDS: dict[str, str] = {
    "sessdata": "SESSDATA",
    "bili_jct": "bili_jct",
    "dedeuserid": "DedeUserID",
    "buvid3": "buvid3",
    "buvid4": "buvid4",
}

ENV_CONFIG_DIR = "BILI_CLI_CONFIG_DIR"
ENV_SESSDATA = "BILI_CLI_SESSDATA"
ENV_COOKIE = "BILI_CLI_COOKIE"


def default_config_dir() -> Path:
    """Resolve the bili-cli config directory (override with BILI_CLI_CONFIG_DIR)."""
    override = os.environ.get(ENV_CONFIG_DIR, "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "bili-cli"


def parse_cookie_string(text: str) -> dict[str, str]:
    """Extract the known cookie fields from a raw browser Cookie header string."""
    found: dict[str, str] = {}
    for chunk in (text or "").split(";"):
        part = chunk.strip()
        if not part or "=" not in part:
            continue
        name, _, value = part.partition("=")
        name = name.strip()
        value = value.strip().strip('"')
        if not value:
            continue
        for field_name, cookie_name in COOKIE_FIELDS.items():
            if name == cookie_name:
                found[field_name] = value
    return found


def _mode_octal(path: Path) -> str:
    return oct(stat.S_IMODE(path.stat().st_mode))


def _is_mode_exact(path: Path, expected: int) -> bool:
    return stat.S_IMODE(path.stat().st_mode) == expected


def _atomic_write_json(path: Path, payload: Any, *, mode: int = FILE_MODE) -> None:
    """Write JSON atomically with restrictive permissions before replacing the target."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, DIR_MODE)

    data = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
        os.replace(tmp_path, path)
        os.chmod(path, mode)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


@dataclass
class Credentials:
    """Cookie values plus where each value came from; never printed in clear text."""

    sessdata: str = ""
    bili_jct: str = ""
    dedeuserid: str = ""
    buvid3: str = ""
    buvid4: str = ""
    sources: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    @property
    def has_login(self) -> bool:
        """True when a SESSDATA cookie is available (logged-in session)."""
        return bool(self.sessdata)

    @property
    def has_csrf(self) -> bool:
        """True when both SESSDATA and bili_jct CSRF token are available."""
        return bool(self.sessdata and self.bili_jct)

    def cookie_header(self) -> str:
        """Build the Cookie request header value from the stored fields."""
        parts = []
        for field_name, cookie_name in COOKIE_FIELDS.items():
            value = getattr(self, field_name, "")
            if value:
                parts.append(f"{cookie_name}={value}")
        return "; ".join(parts)

    def masked(self) -> dict[str, Any]:
        """Masked, non-reversible summary safe for stdout, logs and JSON output."""
        return {
            "configured": self.has_login,
            "fields": {name: mask_secret(getattr(self, name)) for name in COOKIE_FIELDS},
            "sources": dict(self.sources),
        }


class ConfigStore:
    """Manages ~/.config/bili-cli/config.json (directory 0700, file 0600)."""

    def __init__(self, config_dir: Path | None = None) -> None:
        self.config_dir = (config_dir or default_config_dir()).expanduser()
        self.config_file = self.config_dir / CONFIG_FILENAME

    def ensure_dir(self) -> None:
        """Create the config directory with 0700 permissions."""
        self.config_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.config_dir, DIR_MODE)

    def exists(self) -> bool:
        return self.config_file.exists()

    def read(self) -> dict[str, str]:
        """Read stored cookie fields; missing file yields an empty mapping."""
        if not self.config_file.exists():
            return {}
        try:
            raw = json.loads(self.config_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigError(f"无法读取配置文件 {self.config_file}: {exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigError(f"配置文件结构异常: {self.config_file}")
        cookies = raw.get("cookies")
        if not isinstance(cookies, dict):
            cookies = raw
        return {name: str(cookies.get(name) or "") for name in COOKIE_FIELDS}

    def save(self, cookies: dict[str, str], *, merge: bool = True) -> Path:
        """Persist cookie fields atomically.

        With merge=True an empty incoming value keeps the stored one; fields that
        end up empty are not written at all.
        """
        current = self.read() if merge and self.config_file.exists() else {}
        merged: dict[str, str] = {}
        for name in COOKIE_FIELDS:
            value = str(cookies.get(name) or current.get(name) or "").strip()
            if value:
                merged[name] = value
        self.ensure_dir()
        _atomic_write_json(self.config_file, {"version": 1, "cookies": merged})
        return self.config_file

    def clear(self) -> bool:
        """Delete the config file; returns True when a file was removed."""
        if not self.config_file.exists():
            return False
        self.config_file.unlink()
        return True

    def check_permissions(self) -> list[dict[str, Any]]:
        """Inspect directory and file modes for `doctor` diagnostics."""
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

        if self.config_file.exists():
            checks.append(
                {
                    "path": str(self.config_file),
                    "kind": "file",
                    "expected": "0o600",
                    "actual": _mode_octal(self.config_file),
                    "ok": _is_mode_exact(self.config_file, FILE_MODE),
                }
            )

        return checks

    def permission_warnings(self) -> list[str]:
        """Human-readable warnings for loose permissions (never includes values)."""
        warnings: list[str] = []
        for check in self.check_permissions():
            if check["ok"]:
                continue
            warnings.append(
                f"权限告警: {check['path']} 当前权限 {check['actual']}，应为 {check['expected']}，"
                f"请执行 chmod {check['expected'].replace('0o', '')} 修复。"
            )
        return warnings

    def load(self) -> Credentials:
        """Load credentials from the config file, then apply environment overrides."""
        creds = Credentials()
        creds.warnings.extend(self.permission_warnings())

        if self.config_file.exists():
            stored = self.read()
            for name in COOKIE_FIELDS:
                value = stored.get(name, "")
                if value:
                    setattr(creds, name, value)
                    creds.sources[name] = "config"

        env_sessdata = os.environ.get(ENV_SESSDATA, "").strip()
        if env_sessdata:
            creds.sessdata = env_sessdata
            creds.sources["sessdata"] = "env"

        env_cookie = os.environ.get(ENV_COOKIE, "").strip()
        if env_cookie:
            for name, value in parse_cookie_string(env_cookie).items():
                setattr(creds, name, value)
                creds.sources[name] = "env"

        return creds
