"""track list / add / remove / sync: the full local watch-list state machine."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any

from tests.conftest import (
    NOTE_ID_1,
    NOTE_ID_2,
    OTHER_USER_ID,
    USER_ID,
    make_card,
    make_profile,
)
from xhs_cli.config import DIR_MODE, FILE_MODE, ConfigStore
from xhs_cli.errors import AuthRequiredError


def data_of(out: str) -> dict[str, Any]:
    payload = json.loads(out)
    assert payload["ok"] is True
    return payload["data"]


def blogger_payload(notes: list[dict[str, Any]]) -> dict[str, Any]:
    return {"profile": make_profile(), "notes": notes, "warnings": []}


def test_track_add_list_update_and_remove(run_cli: Any, isolated_config: Path) -> None:
    code, out, _err = run_cli(
        [
            "track",
            "add",
            USER_ID,
            "--name",
            "alice_demo",
            "--tags",
            "思考,合成",
            "--note",
            "合成备注",
            "--json",
        ]
    )
    assert code == 0
    added = data_of(out)
    assert added["created"] is True
    assert added["blogger"]["tags"] == ["思考", "合成"]
    assert added["blogger"]["note"] == "合成备注"
    assert added["blogger"]["added_at"]

    _code, out, _err = run_cli(["track", "list", "--json"])
    listed = data_of(out)
    assert listed["count"] == 1
    assert listed["bloggers"][0]["name"] == "alice_demo"

    _code, out, _err = run_cli(
        ["track", "add", USER_ID, "--name", "alice_renamed", "--tags", "新标签", "--json"]
    )
    updated = data_of(out)
    assert updated["created"] is False
    assert updated["count"] == 1
    assert updated["blogger"]["name"] == "alice_renamed"
    assert updated["blogger"]["tags"] == ["新标签"]

    run_cli(["track", "add", OTHER_USER_ID, "--name", "bob_demo", "--json"])
    _code, out, _err = run_cli(["track", "list", "--json"])
    assert data_of(out)["count"] == 2

    _code, out, _err = run_cli(["track", "remove", "ALICE_RENAMED", "--json"])
    removed = data_of(out)
    assert removed["removed"]["id"] == USER_ID
    assert removed["count"] == 1

    code, out, err = run_cli(["track", "remove", "nobody", "--json"])
    assert code == 1
    assert json.loads(out)["error"]["code"] == "NOT_FOUND"
    assert err == ""


def test_track_files_stay_private(run_cli: Any, isolated_config: Path) -> None:
    run_cli(["track", "add", USER_ID, "--name", "alice_demo", "--json"])
    store = ConfigStore(isolated_config)
    assert stat.S_IMODE(store.bloggers_file.stat().st_mode) == FILE_MODE
    assert stat.S_IMODE(store.config_dir.stat().st_mode) == DIR_MODE


def test_track_add_requires_name(run_cli: Any) -> None:
    code, out, _err = run_cli(["track", "add", USER_ID, "--json"])
    assert code == 2
    assert json.loads(out)["error"]["code"] == "INVALID_ARGUMENT"


def test_track_sync_dry_run_writes_nothing(
    run_cli: Any, patch_scraper: Any, tmp_path: Path, isolated_config: Path
) -> None:
    run_cli(["track", "add", USER_ID, "--name", "alice_demo", "--json"])
    patch_scraper(
        {"fetch_blogger": blogger_payload([make_card(NOTE_ID_1), make_card(NOTE_ID_2, title="二")])}
    )
    out_dir = tmp_path / "notes"
    code, out, _err = run_cli(
        ["track", "sync", "--dry-run", "--out-dir", str(out_dir), "--json"]
    )
    assert code == 0
    payload = data_of(out)
    assert payload["dry_run"] is True
    assert payload["written"] == 2
    assert out_dir.exists() is False
    record = ConfigStore(isolated_config).load_bloggers()[0]
    assert record["seen_note_ids"] == []
    assert record["last_sync_at"] == ""


def test_track_sync_writes_files_and_updates_state(
    run_cli: Any, patch_scraper: Any, tmp_path: Path, isolated_config: Path
) -> None:
    run_cli(["track", "add", USER_ID, "--name", "alice_demo", "--json"])
    patch_scraper(
        {
            "fetch_blogger": blogger_payload(
                [make_card(NOTE_ID_1), make_card(NOTE_ID_2, title="合成标题二")]
            )
        }
    )
    out_dir = tmp_path / "notes"
    code, out, _err = run_cli(["track", "sync", "--out-dir", str(out_dir), "--limit", "5", "--json"])
    assert code == 0
    payload = data_of(out)
    assert payload["written"] == 2
    assert payload["skipped"] == 0

    author_dir = out_dir / "alice_demo"
    assert author_dir.is_dir()
    assert len(list(author_dir.glob("*.md"))) == 2

    record = ConfigStore(isolated_config).load_bloggers()[0]
    assert set(record["seen_note_ids"]) == {NOTE_ID_1, NOTE_ID_2}
    assert record["last_sync_at"]

    code, out, _err = run_cli(["track", "sync", "--out-dir", str(out_dir), "--json"])
    assert code == 0
    payload = data_of(out)
    assert payload["written"] == 0
    assert payload["skipped"] == 2
    assert len(list(author_dir.glob("*.md"))) == 2


def test_track_sync_dedupes_against_files_when_state_was_cleared(
    run_cli: Any, patch_scraper: Any, tmp_path: Path, isolated_config: Path
) -> None:
    run_cli(["track", "add", USER_ID, "--name", "alice_demo", "--json"])
    patch_scraper({"fetch_blogger": blogger_payload([make_card(NOTE_ID_1)])})
    out_dir = tmp_path / "notes"
    run_cli(["track", "sync", "--out-dir", str(out_dir), "--json"])

    store = ConfigStore(isolated_config)
    bloggers = store.load_bloggers()
    bloggers[0]["seen_note_ids"] = []
    bloggers[0]["last_sync_at"] = ""
    store.save_bloggers(bloggers)

    code, out, _err = run_cli(["track", "sync", "--out-dir", str(out_dir), "--json"])
    assert code == 0
    payload = data_of(out)
    assert payload["written"] == 0
    assert payload["skipped"] == 1
    assert len(list((out_dir / "alice_demo").glob("*.md"))) == 1
    assert ConfigStore(isolated_config).load_bloggers()[0]["seen_note_ids"] == [NOTE_ID_1]


def test_track_sync_requires_out_dir_unless_dry_run(run_cli: Any, patch_scraper: Any) -> None:
    run_cli(["track", "add", USER_ID, "--name", "alice_demo", "--json"])
    patch_scraper()
    code, out, _err = run_cli(["track", "sync", "--json"])
    assert code == 2
    assert json.loads(out)["error"]["code"] == "INVALID_ARGUMENT"


def test_track_sync_uses_configured_out_dir(
    run_cli: Any, patch_scraper: Any, tmp_path: Path
) -> None:
    out_dir = tmp_path / "configured"
    run_cli(["config", "set", "--out-dir", str(out_dir), "--json"])
    run_cli(["track", "add", USER_ID, "--name", "alice_demo", "--json"])
    patch_scraper({"fetch_blogger": blogger_payload([make_card(NOTE_ID_1)])})
    code, _out, _err = run_cli(["track", "sync", "--json"])
    assert code == 0
    assert (out_dir / "alice_demo").is_dir()


def test_track_sync_only_and_empty_list(
    run_cli: Any, patch_scraper: Any, tmp_path: Path
) -> None:
    patch_scraper()
    code, out, _err = run_cli(["track", "sync", "--dry-run", "--json"])
    assert code == 2
    assert json.loads(out)["error"]["code"] == "INVALID_ARGUMENT"

    run_cli(["track", "add", USER_ID, "--name", "alice_demo", "--json"])
    run_cli(["track", "add", OTHER_USER_ID, "--name", "bob_demo", "--json"])
    scraper = patch_scraper({"fetch_blogger": blogger_payload([make_card(NOTE_ID_1)])})
    code, out, _err = run_cli(
        ["track", "sync", "--only", "bob_demo", "--dry-run", "--out-dir", str(tmp_path / "n"), "--json"]
    )
    assert code == 0
    payload = data_of(out)
    assert payload["count"] == 1
    assert payload["results"][0]["name"] == "bob_demo"
    assert scraper.calls[0][1]["user_id"] == OTHER_USER_ID

    code, out, _err = run_cli(["track", "sync", "--only", "nobody", "--dry-run", "--json"])
    assert code == 1
    assert json.loads(out)["error"]["code"] == "NOT_FOUND"


def test_track_sync_records_per_blogger_error(
    run_cli: Any, patch_scraper: Any, tmp_path: Path, isolated_config: Path
) -> None:
    run_cli(["track", "add", USER_ID, "--name", "alice_demo", "--json"])
    patch_scraper({"fetch_blogger": AuthRequiredError("需要登录态。")})
    code, out, err = run_cli(["track", "sync", "--out-dir", str(tmp_path / "n"), "--json"])
    assert code == 0
    payload = data_of(out)
    assert payload["results"][0]["error"]["code"] == "AUTH_REQUIRED"
    assert payload["written"] == 0
    assert "警告" in err
    assert ConfigStore(isolated_config).load_bloggers()[0]["last_sync_at"] == ""
