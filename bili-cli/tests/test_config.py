"""Cookie store tests: parsing, 0700/0600 permissions, warnings and env overrides."""

from __future__ import annotations

import json
import os
import stat

import pytest

from bili_cli.config import (
    DIR_MODE,
    FILE_MODE,
    ConfigStore,
    Credentials,
    parse_cookie_string,
)
from bili_cli.errors import ConfigError


def _stored(store: ConfigStore) -> dict[str, str]:
    """Only the fields that actually hold a value; read() normalises the rest to ""."""
    return {name: value for name, value in store.read().items() if value}


def test_parse_cookie_string_extracts_known_fields():
    raw = "SESSDATA=test-sessdata; bili_jct=test-jct; DedeUserID=123456; other=ignored"
    assert parse_cookie_string(raw) == {
        "sessdata": "test-sessdata",
        "bili_jct": "test-jct",
        "dedeuserid": "123456",
    }


def test_parse_cookie_string_handles_quotes_spaces_and_empty_values():
    raw = ' SESSDATA="test-sessdata" ; buvid3= ; nonsense ; =orphan '
    assert parse_cookie_string(raw) == {"sessdata": "test-sessdata"}
    assert parse_cookie_string("") == {}


def test_save_creates_private_dir_and_file(tmp_path):
    store = ConfigStore(config_dir=tmp_path / "cfg")
    path = store.save({"sessdata": "test-sessdata", "bili_jct": "test-jct"})
    assert stat.S_IMODE(store.config_dir.stat().st_mode) == DIR_MODE
    assert stat.S_IMODE(path.stat().st_mode) == FILE_MODE
    assert _stored(store) == {"sessdata": "test-sessdata", "bili_jct": "test-jct"}


def test_save_merge_keeps_existing_values_for_empty_fields(tmp_path):
    store = ConfigStore(config_dir=tmp_path / "cfg")
    store.save({"sessdata": "test-sessdata", "bili_jct": "test-jct"})
    store.save({"bili_jct": "", "dedeuserid": "123456"})
    assert _stored(store) == {
        "sessdata": "test-sessdata",
        "bili_jct": "test-jct",
        "dedeuserid": "123456",
    }


def test_save_without_merge_replaces_the_file(tmp_path):
    store = ConfigStore(config_dir=tmp_path / "cfg")
    store.save({"sessdata": "test-sessdata", "bili_jct": "test-jct"})
    store.save({"dedeuserid": "123456"}, merge=False)
    assert _stored(store) == {"dedeuserid": "123456"}


def test_read_missing_file_returns_empty(tmp_path):
    assert ConfigStore(config_dir=tmp_path / "cfg").read() == {}


def test_read_rejects_broken_json(tmp_path):
    store = ConfigStore(config_dir=tmp_path / "cfg")
    store.config_dir.mkdir(parents=True)
    store.config_file.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError):
        store.read()


def test_read_rejects_non_object_payload(tmp_path):
    store = ConfigStore(config_dir=tmp_path / "cfg")
    store.config_dir.mkdir(parents=True)
    store.config_file.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
    with pytest.raises(ConfigError):
        store.read()


def test_permission_warnings_flag_loose_modes(tmp_path):
    store = ConfigStore(config_dir=tmp_path / "cfg")
    store.save({"sessdata": "test-sessdata"})
    assert store.permission_warnings() == []

    os.chmod(store.config_file, 0o644)
    os.chmod(store.config_dir, 0o755)
    warnings = store.permission_warnings()
    assert len(warnings) == 2
    assert any("0o600" in w for w in warnings)
    assert any("0o700" in w for w in warnings)
    assert all("test-sessdata" not in w for w in warnings)


def test_check_permissions_reports_missing_dir_as_ok(tmp_path):
    checks = ConfigStore(config_dir=tmp_path / "missing").check_permissions()
    assert len(checks) == 1
    assert checks[0]["ok"] is True
    assert checks[0]["actual"] is None


def test_clear_removes_the_file_once(tmp_path):
    store = ConfigStore(config_dir=tmp_path / "cfg")
    store.save({"sessdata": "test-sessdata"})
    assert store.clear() is True
    assert store.clear() is False


def test_load_reads_config_and_env_overrides(tmp_path, monkeypatch):
    store = ConfigStore(config_dir=tmp_path / "cfg")
    store.save({"sessdata": "config-sessdata", "bili_jct": "config-jct"})
    creds = store.load()
    assert creds.has_login is True
    assert creds.sessdata == "config-sessdata"
    assert creds.sources["sessdata"] == "config"

    monkeypatch.setenv("BILI_CLI_SESSDATA", "env-sessdata")
    monkeypatch.setenv("BILI_CLI_COOKIE", "SESSDATA=cookie-sessdata; DedeUserID=123456")
    creds = store.load()
    assert creds.sessdata == "cookie-sessdata"
    assert creds.sources["sessdata"] == "env"
    assert creds.dedeuserid == "123456"
    assert creds.sources["dedeuserid"] == "env"


def test_cookie_header_and_masked_never_leak_secrets():
    creds = Credentials(sessdata="test-sessdata", buvid3="test-buvid3")
    header = creds.cookie_header()
    assert "SESSDATA=test-sessdata" in header
    assert "buvid3=test-buvid3" in header
    masked = creds.masked()
    assert masked["configured"] is True
    dumped = json.dumps(masked, ensure_ascii=False)
    assert "test-sessdata" not in dumped
    assert "test-buvid3" not in dumped
