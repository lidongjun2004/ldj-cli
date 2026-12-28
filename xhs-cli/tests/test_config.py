"""Config store: 0700/0600 atomic writes, permission warnings, loopback validation."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from tests.conftest import OTHER_USER_ID, USER_ID
from xhs_cli.config import (
    DEFAULT_CDP_URL,
    DEFAULT_MAX_DELAY,
    DEFAULT_MIN_DELAY,
    DIR_MODE,
    FILE_MODE,
    MIN_DELAY_FLOOR,
    ConfigStore,
    atomic_write_json,
    atomic_write_text,
    cdp_port,
    coerce_delays,
    find_blogger,
    new_blogger_record,
    normalize_cdp_url,
    remove_blogger,
    upsert_blogger,
)
from xhs_cli.errors import ConfigError, InvalidArgumentError


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_atomic_write_text_creates_0600_file_without_temp_leftovers(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "note.md"
    atomic_write_text(path, "hello")
    assert path.read_text(encoding="utf-8") == "hello"
    assert mode(path) == FILE_MODE
    assert [item.name for item in path.parent.iterdir()] == ["note.md"]


def test_atomic_write_json_replaces_existing_file(tmp_path: Path) -> None:
    path = tmp_path / "data.json"
    atomic_write_json(path, {"a": 1})
    atomic_write_json(path, {"a": 2, "b": "值"})
    assert json.loads(path.read_text(encoding="utf-8")) == {"a": 2, "b": "值"}
    assert mode(path) == FILE_MODE


def test_save_config_creates_0700_dir_and_0600_file(isolated_config: Path) -> None:
    store = ConfigStore(isolated_config)
    cfg = store.save_config({"cdp_url": "http://127.0.0.1:9333"})
    assert cfg.cdp_url == "http://127.0.0.1:9333"
    assert mode(store.config_dir) == DIR_MODE
    assert mode(store.config_file) == FILE_MODE
    assert store.exists() is True


def test_config_file_never_contains_secret_fields(isolated_config: Path) -> None:
    store = ConfigStore(isolated_config)
    store.save_config({"cdp_url": "http://127.0.0.1:9222", "default_out_dir": "/tmp/out"})
    raw = json.loads(store.config_file.read_text(encoding="utf-8"))
    assert set(raw) == {
        "version",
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
    }
    text = store.config_file.read_text(encoding="utf-8").lower()
    for needle in ("cookie", "token", "session", "password"):
        assert needle not in text


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com:9222",
        "http://192.168.1.5:9222",
        "https://10.0.0.1:9222",
        "ftp://127.0.0.1:9222",
        "http://127.0.0.1:9222/devtools",
        "http://user:pass@127.0.0.1:9222",
        "http://127.0.0.1:99999",
    ],
)
def test_normalize_cdp_url_rejects_non_loopback(url: str) -> None:
    with pytest.raises(InvalidArgumentError):
        normalize_cdp_url(url)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("127.0.0.1:9222", "http://127.0.0.1:9222"),
        ("http://127.0.0.1:9222", "http://127.0.0.1:9222"),
        ("http://localhost:9333/", "http://localhost:9333"),
        ("http://[::1]:9222", "http://[::1]:9222"),
        ("https://127.0.0.1", "https://127.0.0.1:9222"),
    ],
)
def test_normalize_cdp_url_accepts_loopback(raw: str, expected: str) -> None:
    assert normalize_cdp_url(raw) == expected


def test_cdp_port_reads_normalized_url() -> None:
    assert cdp_port("127.0.0.1:9333") == 9333
    assert cdp_port("http://localhost") == 9222


def test_save_config_rejects_non_loopback_and_fast_delays(isolated_config: Path) -> None:
    store = ConfigStore(isolated_config)
    with pytest.raises(InvalidArgumentError):
        store.save_config({"cdp_url": "http://example.com:9222"})
    with pytest.raises(InvalidArgumentError):
        store.save_config({"min_delay": 0.1})
    with pytest.raises(InvalidArgumentError):
        store.save_config({"min_delay": 3.0, "max_delay": 1.0})
    assert store.exists() is False


def test_save_config_rejects_unknown_key(isolated_config: Path) -> None:
    store = ConfigStore(isolated_config)
    with pytest.raises(InvalidArgumentError):
        store.save_config({"cookie": "nope"})


def test_load_config_defaults_when_file_missing(isolated_config: Path) -> None:
    cfg = ConfigStore(isolated_config).load_config()
    assert cfg.cdp_url == DEFAULT_CDP_URL
    assert cfg.min_delay == DEFAULT_MIN_DELAY
    assert cfg.max_delay == DEFAULT_MAX_DELAY
    assert cfg.warnings == []


def test_load_config_falls_back_on_invalid_values(isolated_config: Path) -> None:
    store = ConfigStore(isolated_config)
    store.ensure_dir()
    store.config_file.write_text(
        json.dumps({"cdp_url": "http://example.com:9222", "min_delay": "abc", "max_delay": 5.0}),
        encoding="utf-8",
    )
    os.chmod(store.config_file, FILE_MODE)
    cfg = store.load_config()
    assert cfg.cdp_url == DEFAULT_CDP_URL
    assert cfg.min_delay == DEFAULT_MIN_DELAY
    assert cfg.max_delay == 5.0
    assert len(cfg.warnings) >= 2


def test_coerce_delays_clamps_and_swaps() -> None:
    low, high, warnings = coerce_delays(0.01, 0.02)
    assert (low, high) == (MIN_DELAY_FLOOR, MIN_DELAY_FLOOR)
    assert warnings
    low, high, warnings = coerce_delays(5.0, 1.0)
    assert (low, high) == (1.0, 5.0)
    assert any("交换" in item for item in warnings)


def test_permission_warnings_report_loose_modes(isolated_config: Path) -> None:
    store = ConfigStore(isolated_config)
    store.save_config({"cdp_url": "http://127.0.0.1:9222"})
    os.chmod(store.config_file, 0o644)
    os.chmod(store.config_dir, 0o755)
    warnings = store.permission_warnings()
    assert any("0o600" in item for item in warnings)
    assert any("0o700" in item for item in warnings)
    assert any(check["ok"] is False for check in store.check_permissions())


def test_check_permissions_reports_missing_directory(isolated_config: Path) -> None:
    checks = ConfigStore(isolated_config).check_permissions()
    assert len(checks) == 1
    assert checks[0]["ok"] is True
    assert checks[0]["actual"] is None


def test_broken_config_raises_config_error(isolated_config: Path) -> None:
    store = ConfigStore(isolated_config)
    store.ensure_dir()
    store.config_file.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError):
        store.load_config()


def test_bloggers_roundtrip_and_permissions(isolated_config: Path) -> None:
    store = ConfigStore(isolated_config)
    record = new_blogger_record(
        user_id=USER_ID,
        name="alice_demo",
        url=f"https://www.xiaohongshu.com/user/profile/{USER_ID}",
        tags=["思考", "合成"],
        note="合成备注",
    )
    path = store.save_bloggers([record])
    assert mode(path) == FILE_MODE
    assert mode(store.config_dir) == DIR_MODE
    loaded = store.load_bloggers()
    assert len(loaded) == 1
    assert loaded[0]["id"] == USER_ID
    assert loaded[0]["tags"] == ["思考", "合成"]
    assert loaded[0]["seen_note_ids"] == []
    assert loaded[0]["last_sync_at"] == ""


def test_bloggers_missing_file_is_empty(isolated_config: Path) -> None:
    store = ConfigStore(isolated_config)
    assert store.bloggers_exists() is False
    assert store.load_bloggers() == []


def test_upsert_find_and_remove_blogger() -> None:
    first = new_blogger_record(
        user_id=USER_ID, name="alice_demo", url="u1", tags=["a"], note="n1"
    )
    bloggers, stored, created = upsert_blogger([], first)
    assert created is True
    assert stored["id"] == USER_ID

    second = new_blogger_record(
        user_id=USER_ID, name="alice_renamed", url="u2", tags=["b"], note="n2"
    )
    bloggers, stored, created = upsert_blogger(bloggers, second)
    assert created is False
    assert len(bloggers) == 1
    assert stored["name"] == "alice_renamed"
    assert stored["tags"] == ["b"]

    other = new_blogger_record(
        user_id=OTHER_USER_ID, name="bob_demo", url="u3", tags=[], note=""
    )
    bloggers, _stored, created = upsert_blogger(bloggers, other)
    assert created is True
    assert len(bloggers) == 2

    assert find_blogger(bloggers, USER_ID)["name"] == "alice_renamed"
    assert find_blogger(bloggers, "ALICE_RENAMED")["id"] == USER_ID
    assert find_blogger(bloggers, "nobody") is None

    kept, removed = remove_blogger(bloggers, "bob_demo")
    assert removed is not None
    assert removed["id"] == OTHER_USER_ID
    assert len(kept) == 1

    kept, removed = remove_blogger(kept, "missing")
    assert removed is None
    assert len(kept) == 1


def test_profile_dir_default_and_configurable(isolated_config: Path, tmp_path: Path) -> None:
    store = ConfigStore(isolated_config)
    default_path = store.ensure_profile_dir()
    assert default_path == isolated_config / "chrome-profile"
    assert mode(default_path) == DIR_MODE

    custom = tmp_path / "custom-profile"
    store.save_config({"profile_dir": str(custom)})
    assert store.profile_path() == custom
    assert store.ensure_profile_dir() == custom
    assert mode(custom) == DIR_MODE
    checks = store.check_permissions()
    assert any(str(custom) == check["path"] for check in checks)
