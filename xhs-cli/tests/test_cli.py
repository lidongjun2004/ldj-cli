"""CLI contracts: --json shape, placement equivalence, error codes and exit codes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import NOTE_ID_1, NOTE_ID_2, USER_ID, make_card, make_detail, make_profile


def ok_data(out: str, command: str) -> dict[str, Any]:
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["command"] == command
    assert isinstance(payload["data"], dict)
    assert isinstance(payload["warnings"], list)
    return payload["data"]


def error_payload(out: str) -> dict[str, Any]:
    payload = json.loads(out)
    assert payload["ok"] is False
    assert set(payload["error"]) == {"code", "message", "hint"}
    return payload["error"]


def test_doctor_offline_json(run_cli: Any) -> None:
    code, out, _err = run_cli(["doctor", "--offline", "--json"])
    assert code == 0
    data = ok_data(out, "doctor")
    assert data["read_only"] is True
    assert data["cdp"]["connected"] is False
    assert data["cdp"]["skipped"] is True
    assert data["config"]["cdp_url"] == "http://127.0.0.1:9222"
    assert isinstance(data["permissions"], list)


def test_doctor_reports_unreachable_cdp_without_failing(run_cli: Any, closed_port: int) -> None:
    code, out, err = run_cli(
        ["--cdp-url", f"http://127.0.0.1:{closed_port}", "doctor", "--json"]
    )
    assert code == 0
    data = ok_data(out, "doctor")
    assert data["cdp"]["connected"] is False
    assert data["cdp"]["error"]["code"] == "CDP_UNAVAILABLE"
    assert "remote-debugging-port" in data["cdp"]["hint"]
    assert any("CDP" in item for item in err.splitlines())


def test_doctor_text_mode_shows_next_step(run_cli: Any, closed_port: int) -> None:
    code, out, _err = run_cli(["--cdp-url", f"http://127.0.0.1:{closed_port}", "doctor"])
    assert code == 0
    assert "CDP: 不可达" in out
    assert "auth login" in out


def test_config_show_and_set_json(run_cli: Any, tmp_path: Path) -> None:
    code, out, _err = run_cli(["config", "show", "--json"])
    assert code == 0
    shown = ok_data(out, "config show")
    assert shown["stores_secrets"] is False
    assert shown["config_exists"] is False

    code, out, _err = run_cli(
        [
            "config",
            "set",
            "--cdp-url",
            "127.0.0.1:9333",
            "--min-delay",
            "1.5",
            "--max-delay",
            "2.5",
            "--out-dir",
            str(tmp_path / "notes"),
            "--json",
        ]
    )
    assert code == 0
    updated = ok_data(out, "config set")
    assert updated["config"]["cdp_url"] == "http://127.0.0.1:9333"
    assert updated["config"]["min_delay"] == 1.5
    assert updated["config"]["max_delay"] == 2.5
    assert updated["updated"] == ["cdp_url", "default_out_dir", "max_delay", "min_delay"]

    _code, out, _err = run_cli(["config", "show", "--json"])
    assert ok_data(out, "config show")["config_exists"] is True


def test_config_set_rejects_non_loopback_and_fast_delay(run_cli: Any) -> None:
    code, out, _err = run_cli(["config", "set", "--cdp-url", "http://example.com:9222", "--json"])
    assert code == 2
    assert error_payload(out)["code"] == "INVALID_ARGUMENT"

    code, out, _err = run_cli(["config", "set", "--min-delay", "0.1", "--json"])
    assert code == 2
    assert error_payload(out)["code"] == "INVALID_ARGUMENT"

    code, out, _err = run_cli(["config", "set", "--json"])
    assert code == 2
    assert error_payload(out)["code"] == "INVALID_ARGUMENT"


@pytest.mark.parametrize(
    ("argv", "command"),
    [
        (["following"], "following"),
        (["blogger", USER_ID], "blogger"),
        (["note", NOTE_ID_1], "note"),
        (["fav"], "fav"),
        (["fav", "--tab", "history"], "fav"),
        (["search", "合成关键词"], "search"),
        (["track", "list"], "track list"),
    ],
)
def test_success_json_contract(run_cli: Any, patch_scraper: Any, argv: list[str], command: str) -> None:
    patch_scraper()
    code, out, _err = run_cli([*argv, "--json"])
    assert code == 0
    ok_data(out, command)


@pytest.mark.parametrize(
    "argv",
    [
        ["doctor", "--offline"],
        ["config", "show"],
        ["track", "list"],
        ["config", "set", "--min-delay", "1.5"],
    ],
)
def test_json_before_and_after_subcommand_are_equivalent(run_cli: Any, argv: list[str]) -> None:
    before = run_cli(["--json", *argv])
    after = run_cli([*argv, "--json"])
    assert before[0] == after[0] == 0
    assert json.loads(before[1]) == json.loads(after[1])


def test_json_placement_equivalence_for_scraper_command(
    run_cli: Any, patch_scraper: Any
) -> None:
    patch_scraper()
    before = run_cli(["--json", "blogger", USER_ID, "--limit", "3"])
    after = run_cli(["blogger", USER_ID, "--limit", "3", "--json"])
    assert before[0] == after[0] == 0
    assert json.loads(before[1]) == json.loads(after[1])


@pytest.mark.parametrize(
    "argv",
    [
        ["note", NOTE_ID_1],
        ["blogger", USER_ID],
        ["following"],
        ["fav"],
        ["search", "合成关键词"],
    ],
)
def test_cdp_unavailable_error_contract(run_cli: Any, closed_port: int, argv: list[str]) -> None:
    code, out, err = run_cli(
        ["--cdp-url", f"http://127.0.0.1:{closed_port}", *argv, "--json"]
    )
    assert code == 4
    error = error_payload(out)
    assert error["code"] == "CDP_UNAVAILABLE"
    assert "remote-debugging-port" in error["hint"]
    assert err == ""


@pytest.mark.parametrize(
    "argv",
    [
        ["blogger", USER_ID, "--limit", "0"],
        ["blogger", "not-an-id"],
        ["note", "not-an-id"],
        ["note", f"https://www.xiaohongshu.com/user/profile/{USER_ID}"],
        ["search", "   "],
        ["--delay", "0.1", "note", NOTE_ID_1],
        ["--cdp-url", "http://example.com:9222", "note", NOTE_ID_1],
    ],
)
def test_invalid_arguments_exit_2(run_cli: Any, argv: list[str]) -> None:
    code, out, _err = run_cli([*argv, "--json"])
    assert code == 2
    assert error_payload(out)["code"] == "INVALID_ARGUMENT"


def test_no_command_prints_help(run_cli: Any) -> None:
    code, out, err = run_cli([])
    assert code == 2
    assert out == ""
    assert "xhs-cli" in err


def test_text_mode_success_and_error_streams(run_cli: Any, patch_scraper: Any) -> None:
    patch_scraper()
    code, out, err = run_cli(["search", "合成关键词"])
    assert code == 0
    assert not out.lstrip().startswith("{")
    assert "合成关键词" in out
    assert err == ""

    code, out, err = run_cli(["note", "not-an-id"])
    assert code == 2
    assert out == ""
    assert "INVALID_ARGUMENT" in err


def test_blogger_out_dir_writes_then_skips(
    run_cli: Any, patch_scraper: Any, tmp_path: Path
) -> None:
    scraper = patch_scraper(
        {
            "fetch_blogger": {
                "profile": make_profile(),
                "notes": [make_card(NOTE_ID_1), make_card(NOTE_ID_2, title="合成标题二")],
                "warnings": [],
            }
        }
    )
    out_dir = tmp_path / "notes"
    code, out, _err = run_cli(["blogger", USER_ID, "--out-dir", str(out_dir), "--json"])
    assert code == 0
    data = ok_data(out, "blogger")
    assert len(data["written"]) == 2
    assert data["written_count"] == 2
    assert data["skipped"] == 0
    assert len(list(out_dir.glob("*.md"))) == 2
    assert scraper.calls[0][1]["details"] is True

    code, out, _err = run_cli(["blogger", USER_ID, "--out-dir", str(out_dir), "--json"])
    data = ok_data(out, "blogger")
    assert data["written"] == []
    assert data["written_count"] == 0
    assert data["skipped"] == 2


def test_blogger_no_details_and_comments_options(run_cli: Any, patch_scraper: Any) -> None:
    scraper = patch_scraper()
    code, _out, _err = run_cli(["blogger", USER_ID, "--no-details", "--comments", "2", "--json"])
    assert code == 0
    assert scraper.calls[-1][1]["details"] is False
    assert scraper.calls[-1][1]["comments"] == 2


def test_note_out_writes_markdown(run_cli: Any, patch_scraper: Any, tmp_path: Path) -> None:
    patch_scraper({"fetch_note": make_detail(NOTE_ID_1)})
    target = tmp_path / "note.md"
    code, out, _err = run_cli(["note", NOTE_ID_1, "--out", str(target), "--json"])
    assert code == 0
    data = ok_data(out, "note")
    assert data["out"] == str(target)
    text = target.read_text(encoding="utf-8")
    assert text.startswith("---")
    assert NOTE_ID_1 in text
    assert "## 精选热评" in text


def test_following_out_writes_markdown_and_json(
    run_cli: Any, patch_scraper: Any, tmp_path: Path
) -> None:
    patch_scraper()
    markdown = tmp_path / "following.md"
    code, _out, _err = run_cli(["following", "--out", str(markdown), "--json"])
    assert code == 0
    assert "# 关注列表" in markdown.read_text(encoding="utf-8")

    as_json = tmp_path / "following.json"
    run_cli(["following", "--out", str(as_json), "--json"])
    payload = json.loads(as_json.read_text(encoding="utf-8"))
    assert payload["count"] == 1
    assert payload["items"][0]["name"] == "alice_demo"


def test_fav_tabs_are_passed_through(run_cli: Any, patch_scraper: Any) -> None:
    scraper = patch_scraper()
    for tab in ("fav", "liked", "history"):
        code, out, _err = run_cli(["fav", "--tab", tab, "--json"])
        assert code == 0
        assert ok_data(out, "fav")["tab"] == tab
    assert [call[1]["tab"] for call in scraper.calls] == ["fav", "liked", "history"]


def test_unknown_tab_is_rejected_by_argparse(run_cli: Any, patch_scraper: Any) -> None:
    patch_scraper()
    code, _out, err = run_cli(["fav", "--tab", "nope", "--json"])
    assert code == 2
    assert "invalid choice" in err
