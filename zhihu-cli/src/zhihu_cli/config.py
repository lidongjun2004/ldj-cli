"""Secure local configuration and credential store (~/.config/zhihu-cli).

Only Zhihu login cookies are stored. They are written atomically with 0600
file / 0700 directory permissions and are never printed in plaintext: every
status view exposes presence and length only.
"""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from zhihu_cli.errors import ConfigError

DIR_MODE = 0o700
FILE_MODE = 0o600
CONFIG_FILENAME = "config.json"

ENV_CONFIG_DIR = "ZHIHU_CLI_CONFIG_DIR"
ENV_Z_C0 = "ZHIHU_CLI_Z_C0"
ENV_D_C0 = "ZHIHU_CLI_D_C0"
ENV_COOKIE = "ZHIHU_CLI_COOKIE"
ENV_XSRF = "ZHIHU_CLI_XSRF"

KNOWN_COOKIE_KEYS = ("z_c0", "d_c0")
XSRF_COOKIE_KEYS = ("_xsrf", "x-xsrftoken")

# Cookie values may contain "|", ":", "," and "=" but never whitespace or ";".
_VALUE_RE = re.compile(r"^[^\s;]+$")
_SPLIT_RE = re.compile(r"[;\n\r]+")


def default_config_dir() -> Path:
    """Resolve the config directory (overrideable via ZHIHU_CLI_CONFIG_DIR)."""
    override = os.environ.get(ENV_CONFIG_DIR, "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "zhihu-cli"


def parse_cookie_string(raw: str) -> dict[str, str]:
    """Parse a browser `Cookie:` header string into a mapping.

    Accepts `k=v; k2=v2` and newline separated pairs, tolerates a leading
    `Cookie:` label and surrounding quotes. The first occurrence of a
    duplicated name wins.
    """
    text = (raw or "").strip()
    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1]

    pairs: dict[str, str] = {}
    for chunk in _SPLIT_RE.split(text):
        item = chunk.strip()
        if not item or "=" not in item:
            continue
        name, _, value = item.partition("=")
        name = name.strip()
        value = value.strip().strip('"')
        if not name or name in pairs:
            continue
        pairs[name] = value
    return pairs


def format_cookie_extra(pairs: dict[str, str]) -> str:
    """Render extra risk-control cookies (everything except z_c0 / d_c0)."""
    return "; ".join(f"{k}={v}" for k, v in pairs.items() if k not in KNOWN_COOKIE_KEYS)


def _mask(value: str | None) -> dict[str, Any]:
    """Describe a secret without revealing any character of it."""
    if not value:
        return {"present": False, "length": 0}
    return {"present": True, "length": len(value)}


def _validate_value(name: str, value: str) -> str:
    cleaned = (value or "").strip()
    if not cleaned:
        raise ConfigError(f"{name} 不能为空。")
    if not _VALUE_RE.match(cleaned):
        raise ConfigError(f"{name} 含有非法字符（不允许空白或分号），请确认粘贴的是单个 Cookie 值。")
    return cleaned


def _normalize_extra(raw: str | None) -> str | None:
    if not raw or not raw.strip():
        return None
    pairs = parse_cookie_string(raw)
    for name, value in pairs.items():
        if not _VALUE_RE.match(value):
            raise ConfigError(f"cookie_extra 中的 {name} 含有非法字符（不允许空白或分号）。")
    extra = format_cookie_extra(pairs)
    return extra or None


@dataclass(slots=True)
class Credentials:
    """Zhihu login cookies plus their provenance."""

    z_c0: str | None = None
    d_c0: str | None = None
    cookie_extra: str | None = None
    source: str = "none"

    @property
    def configured(self) -> bool:
        return bool(self.z_c0)

    @property
    def xsrf_token(self) -> str | None:
        """Extract _xsrf / x-xsrftoken from cookie_extra for lightweight writes."""
        if not self.cookie_extra:
            return None
        pairs = parse_cookie_string(self.cookie_extra)
        for key in XSRF_COOKIE_KEYS:
            value = pairs.get(key)
            if value:
                return value
        return None

    def all_cookies(self) -> dict[str, str]:
        """Return all configured cookies as a name -> value mapping."""
        cookies: dict[str, str] = {}
        if self.z_c0:
            cookies["z_c0"] = self.z_c0
        if self.d_c0:
            cookies["d_c0"] = self.d_c0
        if self.cookie_extra:
            for key, value in parse_cookie_string(self.cookie_extra).items():
                if key not in cookies and value:
                    cookies[key] = value
        return cookies

    def cookie_header(self) -> str:
        parts: list[str] = []
        if self.z_c0:
            parts.append(f"z_c0={self.z_c0}")
        if self.d_c0:
            parts.append(f"d_c0={self.d_c0}")
        if self.cookie_extra:
            parts.append(self.cookie_extra)
        return "; ".join(parts)

    def masked(self) -> dict[str, Any]:
        """Credential summary that never contains plaintext."""
        return {
            "configured": self.configured,
            "source": self.source,
            "z_c0": _mask(self.z_c0),
            "d_c0": _mask(self.d_c0),
            "cookie_extra": _mask(self.cookie_extra),
            "xsrf_token": _mask(self.xsrf_token),
        }


def _atomic_write_json(path: Path, payload: Any, *, mode: int = FILE_MODE) -> None:
    """Atomically write JSON with restrictive permissions before replacing target."""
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


def _mode_octal(path: Path) -> str:
    return oct(stat.S_IMODE(path.stat().st_mode))


def _is_mode_exact(path: Path, expected: int) -> bool:
    return stat.S_IMODE(path.stat().st_mode) == expected


def _apply_env(base: Credentials) -> Credentials:
    """Environment variables win over the stored config file."""
    z_c0 = os.environ.get(ENV_Z_C0, "").strip()
    d_c0 = os.environ.get(ENV_D_C0, "").strip()
    cookie_raw = os.environ.get(ENV_COOKIE, "").strip()
    xsrf = os.environ.get(ENV_XSRF, "").strip()
    if not (z_c0 or d_c0 or cookie_raw or xsrf):
        return base

    parsed = parse_cookie_string(cookie_raw) if cookie_raw else {}
    extra_pairs = parse_cookie_string(base.cookie_extra or "")
    extra_pairs.update({k: v for k, v in parsed.items() if k not in KNOWN_COOKIE_KEYS})
    if xsrf:
        extra_pairs["_xsrf"] = xsrf
    extra = format_cookie_extra(extra_pairs) or None
    return Credentials(
        z_c0=z_c0 or parsed.get("z_c0") or base.z_c0,
        d_c0=d_c0 or parsed.get("d_c0") or base.d_c0,
        cookie_extra=extra,
        source="env",
    )


class ConfigStore:
    """Manages ~/.config/zhihu-cli/config.json (0700 dir, 0600 file)."""

    def __init__(self, config_dir: Path | None = None) -> None:
        self.config_dir = (config_dir or default_config_dir()).expanduser()
        self.config_file = self.config_dir / CONFIG_FILENAME
        self.warnings: list[str] = []

    def ensure_dir(self) -> None:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.config_dir, DIR_MODE)

    def read_raw(self) -> dict[str, Any] | None:
        if not self.config_file.exists():
            return None
        try:
            raw = json.loads(self.config_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigError(f"读取 {self.config_file} 失败：{exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigError(f"配置文件格式错误（应为 JSON 对象）：{self.config_file}")
        return raw

    def _record_permission_warnings(self) -> None:
        if self.config_dir.exists() and not _is_mode_exact(self.config_dir, DIR_MODE):
            self.warnings.append(
                f"配置目录 {self.config_dir} 权限为 {_mode_octal(self.config_dir)}，应为 0o700。"
            )
        if self.config_file.exists() and not _is_mode_exact(self.config_file, FILE_MODE):
            self.warnings.append(
                f"凭证文件 {self.config_file} 权限为 {_mode_octal(self.config_file)}，应为 0o600。"
            )

    def load(self) -> Credentials:
        """Load credentials, applying env overrides and recording permission warnings."""
        self.warnings = []
        data = self.read_raw()
        if data is not None:
            self._record_permission_warnings()

        stored = Credentials(
            z_c0=(str(data.get("z_c0")).strip() or None) if data and data.get("z_c0") else None,
            d_c0=(str(data.get("d_c0")).strip() or None) if data and data.get("d_c0") else None,
            cookie_extra=(str(data.get("cookie_extra")).strip() or None)
            if data and data.get("cookie_extra")
            else None,
            source="config",
        )
        if not stored.configured:
            stored.source = "none"
        return _apply_env(stored)

    def save(
        self,
        *,
        z_c0: str,
        d_c0: str | None = None,
        cookie_extra: str | None = None,
    ) -> Path:
        """Validate and atomically persist credentials with 0600 permissions."""
        payload: dict[str, Any] = {
            "version": 1,
            "z_c0": _validate_value("z_c0", z_c0),
        }
        if d_c0:
            payload["d_c0"] = _validate_value("d_c0", d_c0)
        extra = _normalize_extra(cookie_extra)
        if extra:
            payload["cookie_extra"] = extra

        self.ensure_dir()
        _atomic_write_json(self.config_file, payload, mode=FILE_MODE)
        return self.config_file

    def clear(self) -> bool:
        """Delete the stored credentials. Returns True when a file was removed."""
        if not self.config_file.exists():
            return False
        self.config_file.unlink()
        return True

    def check_permissions(self) -> list[dict[str, Any]]:
        """Inspect directory and file modes for doctor diagnostics."""
        checks: list[dict[str, Any]] = []

        if not self.config_dir.exists():
            checks.append(
                {
                    "path": str(self.config_dir),
                    "kind": "directory",
                    "expected": "0o700",
                    "actual": None,
                    "ok": True,
                    "note": "配置目录尚未创建（首次写入时以 0700 创建）。",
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

    def status(self) -> dict[str, Any]:
        """Masked credential and permission status (safe to print)."""
        creds = self.load()
        return {
            "config_dir": str(self.config_dir),
            "config_file": str(self.config_file),
            "config_file_exists": self.config_file.exists(),
            "permissions": self.check_permissions(),
            "warnings": list(self.warnings),
            "credentials": creds.masked(),
        }
