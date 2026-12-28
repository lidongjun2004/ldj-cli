"""Config store: cookie parsing, file permissions, masking and env overrides."""

from __future__ import annotations

import json
import os
import stat

import pytest

from zhihu_cli.config import (
    DIR_MODE,
    FILE_MODE,
    ConfigStore,
    Credentials,
    format_cookie_extra,
    parse_cookie_string,
)
from zhihu_cli.errors import ConfigError


def _mode(path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_save_creates_private_dir_and_file(tmp_path):
    store = ConfigStore(tmp_path / "cfg")
    path = store.save(z_c0="fake-z-c0", d_c0="fake-d-c0")

    assert _mode(store.config_dir) == DIR_MODE
    assert _mode(path) == FILE_MODE
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["version"] == 1
    assert payload["z_c0"] == "fake-z-c0"
    assert payload["d_c0"] == "fake-d-c0"


def test_status_never_exposes_plaintext(tmp_path):
    store = ConfigStore(tmp_path / "cfg")
    store.save(z_c0="fake-z-c0", d_c0="fake-d-c0", cookie_extra="x-xsrftoken=fake-xsrf")

    status = store.status()
    dumped = json.dumps(status, ensure_ascii=False)
    assert "fake-z-c0" not in dumped
    assert "fake-d-c0" not in dumped
    assert "fake-xsrf" not in dumped

    credentials = status["credentials"]
    assert credentials["configured"] is True
    assert credentials["source"] == "config"
    assert credentials["z_c0"] == {"present": True, "length": len("fake-z-c0")}


def test_permission_warnings_when_too_open(tmp_path):
    store = ConfigStore(tmp_path / "cfg")
    store.save(z_c0="fake-z-c0")
    os.chmod(store.config_dir, 0o755)
    os.chmod(store.config_file, 0o644)

    status = store.status()
    assert len(status["warnings"]) == 2
    assert any("0o700" in warning for warning in status["warnings"])
    assert any("0o600" in warning for warning in status["warnings"])

    checks = {item["kind"]: item for item in status["permissions"]}
    assert checks["directory"]["ok"] is False
    assert checks["file"]["ok"] is False


def test_check_permissions_without_directory(tmp_path):
    checks = ConfigStore(tmp_path / "missing").check_permissions()
    assert len(checks) == 1
    assert checks[0]["ok"] is True
    assert checks[0]["actual"] is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("z_c0=abc; d_c0=def", {"z_c0": "abc", "d_c0": "def"}),
        ("Cookie: z_c0=abc", {"z_c0": "abc"}),
        ("z_c0=abc\nd_c0=def", {"z_c0": "abc", "d_c0": "def"}),
        ('z_c0="quoted"', {"z_c0": "quoted"}),
        ("z_c0=a=b=c", {"z_c0": "a=b=c"}),
        ("junk-without-equals; z_c0=abc", {"z_c0": "abc"}),
        ("", {}),
    ],
)
def test_parse_cookie_string(raw, expected):
    assert parse_cookie_string(raw) == expected


def test_parse_cookie_string_first_duplicate_wins():
    assert parse_cookie_string("z_c0=first; z_c0=second")["z_c0"] == "first"


def test_format_cookie_extra_drops_known_keys():
    assert format_cookie_extra({"z_c0": "a", "d_c0": "b", "x-xsrftoken": "c"}) == "x-xsrftoken=c"


def test_save_rejects_invalid_values(tmp_path):
    store = ConfigStore(tmp_path / "cfg")
    with pytest.raises(ConfigError):
        store.save(z_c0="   ")
    with pytest.raises(ConfigError):
        store.save(z_c0="has space")
    with pytest.raises(ConfigError):
        store.save(z_c0="abc", cookie_extra="bad=value with space")


def test_env_overrides_file(tmp_path, monkeypatch):
    store = ConfigStore(tmp_path / "cfg")
    store.save(z_c0="from-file", d_c0="from-file")
    monkeypatch.setenv("ZHIHU_CLI_Z_C0", "from-env")

    credentials = store.load()
    assert credentials.z_c0 == "from-env"
    assert credentials.d_c0 == "from-file"
    assert credentials.source == "env"
    assert credentials.cookie_header() == "z_c0=from-env; d_c0=from-file"


def test_env_cookie_string_fills_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHIHU_CLI_COOKIE", "z_c0=env-z; x-xsrftoken=env-x")
    credentials = ConfigStore(tmp_path / "cfg").load()
    assert credentials.z_c0 == "env-z"
    assert credentials.cookie_extra == "x-xsrftoken=env-x"
    assert credentials.configured is True


def test_load_without_config_is_unconfigured(tmp_path):
    credentials = ConfigStore(tmp_path / "cfg").load()
    assert credentials.configured is False
    assert credentials.source == "none"
    assert credentials.cookie_header() == ""


def test_clear_reports_whether_file_existed(tmp_path):
    store = ConfigStore(tmp_path / "cfg")
    assert store.clear() is False
    store.save(z_c0="fake-z-c0")
    assert store.clear() is True
    assert store.clear() is False


@pytest.mark.parametrize("content", ["{not json", "[1, 2]"])
def test_broken_config_raises(tmp_path, content):
    store = ConfigStore(tmp_path / "cfg")
    store.config_dir.mkdir(parents=True)
    store.config_file.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError):
        store.load()


def test_cookie_header_orders_known_then_extra():
    credentials = Credentials(z_c0="a", d_c0="b", cookie_extra="x=1")
    assert credentials.cookie_header() == "z_c0=a; d_c0=b; x=1"
