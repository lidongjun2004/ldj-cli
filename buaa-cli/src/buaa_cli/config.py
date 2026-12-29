"""Secure local configuration, dual-slot session store and optional credential storage.

Layout under `~/.config/buaa-cli/` (0700, override via `BUAA_CLI_CONFIG_DIR`):
- `config.json` (0600): non-secret preferences (campus, dorm meter IDs, default
  route, student kind, finance/grade diff baselines).
- `session.json` (0600): isolated `direct` and `webvpn` Cookie slots. Never
  logged or printed in plaintext.
- Optional saved SSO credentials for silent ticket renewal:
  - macOS Keychain via `/usr/bin/security` (preferred on darwin), OR
  - `credentials.json` (0600) encrypted with a machine-local key file (`key.bin`
    0600) using Fernet/AES, never hardcoded in source or tests.
"""

from __future__ import annotations

import base64
import json
import os
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from buaa_cli.errors import ConfigError

DIR_MODE = 0o700
FILE_MODE = 0o600

CONFIG_FILENAME = "config.json"
SESSION_FILENAME = "session.json"
CREDENTIALS_FILENAME = "credentials.json"
KEY_FILENAME = "key.bin"

ENV_CONFIG_DIR = "BUAA_CLI_CONFIG_DIR"
KEYCHAIN_SERVICE = "buaa-cli.sso"

VALID_ROUTES = ("auto", "direct", "webvpn")
VALID_CAMPUSES = ("shahe", "xueyuanlu")
VALID_STUDENT_KINDS = ("undergraduate", "graduate")


def default_config_dir() -> Path:
    override = os.environ.get(ENV_CONFIG_DIR, "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "buaa-cli"


def _is_posix_perm_platform() -> bool:
    return os.name != "nt"


def _safe_chmod(path: Path, mode: int) -> None:
    if _is_posix_perm_platform():
        os.chmod(path, mode)


def _mode_octal(path: Path) -> str:
    if not _is_posix_perm_platform():
        return "ntfs-acl"
    return oct(stat.S_IMODE(path.stat().st_mode))


def _is_mode_exact(path: Path, expected: int) -> bool:
    if not _is_posix_perm_platform():
        return True
    return stat.S_IMODE(path.stat().st_mode) == expected


def _atomic_write_bytes(path: Path, raw: bytes, *, mode: int = FILE_MODE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _safe_chmod(path.parent, DIR_MODE)

    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        if _is_posix_perm_platform() and hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        os.replace(tmp_path, path)
        _safe_chmod(path, mode)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _atomic_write_json(path: Path, payload: Any, *, mode: int = FILE_MODE) -> None:
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    _atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


@dataclass(slots=True)
class CookieRecord:
    """One serialized cookie entry inside a route-isolated slot."""

    name: str
    value: str
    domain: str
    path: str = "/"
    secure: bool = True
    http_only: bool = False
    expires: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "value": self.value,
            "domain": self.domain,
            "path": self.path,
            "secure": self.secure,
            "http_only": self.http_only,
            "expires": self.expires,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> CookieRecord:
        return cls(
            name=str(raw.get("name") or ""),
            value=str(raw.get("value") or ""),
            domain=str(raw.get("domain") or ""),
            path=str(raw.get("path") or "/"),
            secure=bool(raw.get("secure", True)),
            http_only=bool(raw.get("http_only", False)),
            expires=float(raw["expires"]) if raw.get("expires") is not None else None,
        )


@dataclass(slots=True)
class DualSlotSession:
    """Route-isolated Cookie container: `direct` and `webvpn` never mix."""

    direct: list[CookieRecord] = field(default_factory=list)
    webvpn: list[CookieRecord] = field(default_factory=list)
    username: str | None = None
    auth_mode: str = "none"
    updated_at: str | None = None

    def slot(self, name: str) -> list[CookieRecord]:
        if name == "direct":
            return self.direct
        if name == "webvpn":
            return self.webvpn
        raise ConfigError(f"未知会话槽位：{name}")

    def upsert(self, slot_name: str, record: CookieRecord) -> None:
        # Never persist iclass.buaa.edu.cn cookies in primary session (prevents 8346/8347 deadlock)
        if record.domain.lstrip(".").lower() == "iclass.buaa.edu.cn":
            return
        items = self.slot(slot_name)
        dom = record.domain.lower()
        for idx, existing in enumerate(items):
            if (
                existing.name == record.name
                and existing.domain.lower() == dom
                and existing.path == record.path
            ):
                items[idx] = record
                return
        items.append(record)

    def has_castgc(self, slot_name: str | None = None) -> bool:
        slots = [self.slot(slot_name)] if slot_name else [self.direct, self.webvpn]
        return any(c.name == "CASTGC" and bool(c.value) for s in slots for c in s)

    @staticmethod
    def _is_webvpn_ticket_cookie(cookie: CookieRecord) -> bool:
        return (
            cookie.name == "wengine_vpn_ticketd_buaa_edu_cn"
            or cookie.name.startswith("wengine_vpn_ticket")
        ) and bool(cookie.value)

    def has_webvpn_ticket(self) -> bool:
        return any(self._is_webvpn_ticket_cookie(c) for c in self.webvpn)

    def masked(self) -> dict[str, Any]:
        """Return safe status metadata with zero secret values."""
        def _slot_summary(items: list[CookieRecord]) -> dict[str, Any]:
            names = sorted({c.name for c in items})
            domains = sorted({c.domain.lstrip(".") for c in items})
            return {
                "cookie_count": len(items),
                "has_castgc": any(c.name == "CASTGC" and bool(c.value) for c in items),
                "has_webvpn_ticket": any(self._is_webvpn_ticket_cookie(c) for c in items),
                "cookie_names": names,
                "domains": domains,
            }

        masked_user = None
        if self.username:
            u = self.username
            masked_user = f"{u[:2]}***{u[-3:]}" if len(u) > 5 else "***"

        return {
            "configured": self.has_castgc(),
            "auth_mode": self.auth_mode,
            "username_masked": masked_user,
            "updated_at": self.updated_at,
            "direct": _slot_summary(self.direct),
            "webvpn": _slot_summary(self.webvpn),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "username": self.username,
            "auth_mode": self.auth_mode,
            "updated_at": self.updated_at,
            "direct": [c.to_dict() for c in self.direct if c.domain.lstrip(".").lower() != "iclass.buaa.edu.cn"],
            "webvpn": [c.to_dict() for c in self.webvpn if c.domain.lstrip(".").lower() != "iclass.buaa.edu.cn"],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> DualSlotSession:
        direct_raw = raw.get("direct") if isinstance(raw.get("direct"), list) else []
        webvpn_raw = raw.get("webvpn") if isinstance(raw.get("webvpn"), list) else []
        return cls(
            direct=[
                CookieRecord.from_dict(item)
                for item in direct_raw
                if isinstance(item, dict) and str(item.get("domain", "")).lstrip(".").lower() != "iclass.buaa.edu.cn"
            ],
            webvpn=[
                CookieRecord.from_dict(item)
                for item in webvpn_raw
                if isinstance(item, dict) and str(item.get("domain", "")).lstrip(".").lower() != "iclass.buaa.edu.cn"
            ],
            username=str(raw["username"]).strip() if raw.get("username") else None,
            auth_mode=str(raw.get("auth_mode") or "none"),
            updated_at=str(raw["updated_at"]) if raw.get("updated_at") else None,
        )


@dataclass(slots=True)
class SavedCredentials:
    """User-authorized local SSO credentials for silent ticket renewal."""

    username: str
    password: str
    backend: str = "file"


class ConfigStore:
    """Manages `~/.config/buaa-cli/` files with 0700/0600 permissions."""

    def __init__(self, config_dir: Path | None = None) -> None:
        self.config_dir = (config_dir or default_config_dir()).expanduser()
        self.config_file = self.config_dir / CONFIG_FILENAME
        self.session_file = self.config_dir / SESSION_FILENAME
        self.credentials_file = self.config_dir / CREDENTIALS_FILENAME
        self.key_file = self.config_dir / KEY_FILENAME
        self.warnings: list[str] = []

    def ensure_dir(self) -> None:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        _safe_chmod(self.config_dir, DIR_MODE)

    # --- non-secret config.json ---

    def load_config(self) -> dict[str, Any]:
        if not self.config_file.exists():
            return {
                "version": 1,
                "route": "auto",
                "campus": "shahe",
                "student_kind": "undergraduate",
                "timeout": 20.0,
                "dorm": {},
                "seen_finance_ids": [],
                "seen_grade_codes": [],
            }
        try:
            raw = json.loads(self.config_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigError(f"读取 {self.config_file} 失败：{exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigError(f"配置文件格式错误：{self.config_file}")
        return raw

    def save_config(self, cfg: dict[str, Any]) -> Path:
        self.ensure_dir()
        _atomic_write_json(self.config_file, cfg, mode=FILE_MODE)
        return self.config_file

    # --- dual-slot session.json ---

    def load_session(self) -> DualSlotSession:
        self.warnings = []
        if not self.session_file.exists():
            return DualSlotSession()
        self._check_perm_warning(self.config_dir, DIR_MODE, "配置目录")
        self._check_perm_warning(self.session_file, FILE_MODE, "会话文件")
        try:
            raw = json.loads(self.session_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigError(f"读取 {self.session_file} 失败：{exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigError(f"会话文件格式错误：{self.session_file}")
        return DualSlotSession.from_dict(raw)

    def save_session(self, session: DualSlotSession) -> Path:
        self.ensure_dir()
        _atomic_write_json(self.session_file, session.to_dict(), mode=FILE_MODE)
        return self.session_file

    def clear_session(self) -> bool:
        removed = False
        if self.session_file.exists():
            self.session_file.unlink()
            removed = True
        return removed

    # --- optional local credentials (Keychain or encrypted 0600 file) ---

    def _ensure_fernet(self) -> Fernet:
        self.ensure_dir()
        if self.key_file.exists():
            key = self.key_file.read_bytes().strip()
        else:
            key = Fernet.generate_key()
            _atomic_write_bytes(self.key_file, key + b"\n", mode=FILE_MODE)
        return Fernet(key)

    def _keychain_available(self) -> bool:
        return sys.platform == "darwin" and Path("/usr/bin/security").is_file()

    def save_credentials(
        self,
        creds: SavedCredentials,
        *,
        backend: str = "auto",
    ) -> str:
        """Persist local SSO credentials in macOS Keychain or encrypted 0600 file."""
        use_keychain = backend == "keychain" or (
            backend == "auto" and self._keychain_available() and self.config_dir == default_config_dir()
        )
        if use_keychain:
            res = subprocess.run(
                [
                    "/usr/bin/security",
                    "add-generic-password",
                    "-U",
                    "-s",
                    KEYCHAIN_SERVICE,
                    "-a",
                    creds.username,
                    "-w",
                    creds.password,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode == 0:
                self.ensure_dir()
                _atomic_write_json(
                    self.credentials_file,
                    {"version": 1, "backend": "keychain", "username": creds.username},
                    mode=FILE_MODE,
                )
                return "keychain"
            if backend == "keychain":
                raise ConfigError(f"写入 macOS Keychain 失败：{res.stderr.strip() or res.returncode}")

        # Encrypted 0600 local fallback
        fernet = self._ensure_fernet()
        token = fernet.encrypt(creds.password.encode("utf-8")).decode("ascii")
        _atomic_write_json(
            self.credentials_file,
            {
                "version": 1,
                "backend": "file",
                "username": creds.username,
                "password_enc": base64.b64encode(token.encode("ascii")).decode("ascii"),
            },
            mode=FILE_MODE,
        )
        return "file"

    def load_credentials(self) -> SavedCredentials | None:
        if not self.credentials_file.exists():
            return None
        try:
            raw = json.loads(self.credentials_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigError(f"读取本地凭据元数据失败：{exc}") from exc
        if not isinstance(raw, dict):
            return None
        username = str(raw.get("username") or "").strip()
        backend = str(raw.get("backend") or "file")
        if not username:
            return None

        if backend == "keychain":
            if not self._keychain_available():
                return None
            res = subprocess.run(
                [
                    "/usr/bin/security",
                    "find-generic-password",
                    "-s",
                    KEYCHAIN_SERVICE,
                    "-a",
                    username,
                    "-w",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode != 0:
                return None
            return SavedCredentials(username=username, password=res.stdout.rstrip("\r\n"), backend="keychain")

        enc_b64 = raw.get("password_enc")
        if not isinstance(enc_b64, str) or not self.key_file.exists():
            return None
        try:
            token = base64.b64decode(enc_b64.encode("ascii"))
            password = self._ensure_fernet().decrypt(token).decode("utf-8")
        except (InvalidToken, ValueError, OSError) as exc:
            raise ConfigError(f"解密本地凭据失败：{exc}") from exc
        return SavedCredentials(username=username, password=password, backend="file")

    def clear_credentials(self) -> bool:
        removed = False
        if self.credentials_file.exists():
            try:
                raw = json.loads(self.credentials_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and raw.get("backend") == "keychain" and raw.get("username") and self._keychain_available():
                    subprocess.run(
                        [
                            "/usr/bin/security",
                            "delete-generic-password",
                            "-s",
                            KEYCHAIN_SERVICE,
                            "-a",
                            str(raw["username"]),
                        ],
                        capture_output=True,
                        check=False,
                    )
            except (OSError, json.JSONDecodeError):
                pass
            self.credentials_file.unlink()
            removed = True
        if self.key_file.exists():
            self.key_file.unlink()
            removed = True
        return removed

    def has_saved_credentials(self) -> dict[str, Any]:
        if not self.credentials_file.exists():
            return {"saved": False, "backend": None}
        try:
            raw = json.loads(self.credentials_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("username"):
                u = str(raw["username"])
                return {
                    "saved": True,
                    "backend": str(raw.get("backend") or "file"),
                    "username_masked": f"{u[:2]}***{u[-3:]}" if len(u) > 5 else "***",
                }
        except (OSError, json.JSONDecodeError):
            pass
        return {"saved": False, "backend": None}

    # --- permission diagnostics ---

    def _check_perm_warning(self, path: Path, expected: int, label: str) -> None:
        if path.exists() and not _is_mode_exact(path, expected):
            self.warnings.append(
                f"{label} {path} 权限为 {_mode_octal(path)}，建议为 {oct(expected)}。"
            )

    def check_permissions(self) -> list[dict[str, Any]]:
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
        for path in (self.config_file, self.session_file, self.credentials_file, self.key_file):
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
        return checks
