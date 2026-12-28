"""Cautious write operations tests: guards, rate limits, Mock CDP E2E and CLI contracts."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import (
    NOTE_ID_1,
    USER_ID,
    logged_in_state,
    logged_out_state,
)
from xhs_cli import cli
from xhs_cli.cdp import CDPClient, ensure_allowed_url, is_allowed_url
from xhs_cli.config import FILE_MODE, ConfigStore
from xhs_cli.errors import (
    AuthRequiredError,
    BlockedDomainError,
    InvalidArgumentError,
    NotFoundError,
    RateLimitError,
    ReadOnlyViolationError,
)
from xhs_cli.scraper import EXPLORE_URL
from xhs_cli.writer import (
    CREATOR_PUBLISH_URL,
    JS_COLLECT_PROBE,
    JS_COMMENT_INPUT_PROBE,
    JS_COMMENT_SUBMIT_PROBE,
    JS_CREATOR_DRAFT_BUTTON_PROBE,
    JS_CREATOR_DRAFT_STATUS,
    JS_CREATOR_FOCUS_BODY,
    JS_CREATOR_FOCUS_TITLE,
    JS_CREATOR_FORM_PROBE,
    JS_CREATOR_LOGIN_STATE,
    JS_FOLLOW_CONFIRM_PROBE,
    JS_FOLLOW_PROBE,
    JS_LIKE_PROBE,
    WRITE_MIN_DELAY_FLOOR,
    WriteRateLimiter,
    WriteThrottle,
    XhsWriter,
    require_write_confirmation,
    validate_comment_text,
    validate_draft_inputs,
)


def _ok_data(out: str, command: str) -> dict[str, Any]:
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["command"] == command
    return payload["data"]


def _err_payload(out: str) -> dict[str, Any]:
    payload = json.loads(out)
    assert payload["ok"] is False
    return payload["error"]


def _fast_write_throttle() -> WriteThrottle:
    return WriteThrottle(
        WRITE_MIN_DELAY_FLOOR,
        WRITE_MIN_DELAY_FLOOR,
        sleep=lambda _seconds: None,
    )


def _make_sample_image(tmp_path: Path, name: str = "demo.png") -> Path:
    path = tmp_path / name
    # Minimal synthetic PNG header bytes for offline validation only.
    path.write_bytes(b"\x89PNG\r\n\x1a\nSYNTHETIC")
    return path


# --------------------------------------------------------- domain & CDP guards


def test_creator_domain_requires_explicit_opt_in() -> None:
    assert is_allowed_url(CREATOR_PUBLISH_URL) is False
    with pytest.raises(BlockedDomainError):
        ensure_allowed_url(CREATOR_PUBLISH_URL)

    assert is_allowed_url(CREATOR_PUBLISH_URL, allow_creator=True) is True
    assert ensure_allowed_url(CREATOR_PUBLISH_URL, allow_creator=True) == CREATOR_PUBLISH_URL
    assert is_allowed_url("https://evil.example.com/", allow_creator=True) is False
    assert is_allowed_url("http://creator.xiaohongshu.com/publish", allow_creator=True) is False


def test_cdp_write_session_allows_minimal_write_methods_and_still_blocks_unsafe(
    mock_cdp: Any, scripted: Any
) -> None:
    server = mock_cdp(evaluate=scripted())
    client = CDPClient(server.url, timeout=5)

    # Default read-only session rejects write-only CDP methods.
    with client.open_page(EXPLORE_URL) as ro_page:
        with pytest.raises(ReadOnlyViolationError):
            ro_page.insert_text("nope")
        with pytest.raises(ReadOnlyViolationError):
            ro_page.send("DOM.setFileInputFiles", {})

    # Write session allows Input.insertText / DOM.setFileInputFiles, but still blocks Network.setCookie etc.
    with client.open_page(CREATOR_PUBLISH_URL, allow_write=True, allow_creator=True) as rw_page:
        rw_page.insert_text("合成输入")
        rw_page.set_file_input_files("input[type='file']", ["/tmp/synthetic.png"])
        for forbidden in ("Network.setCookie", "Page.captureScreenshot", "Runtime.terminateExecution"):
            with pytest.raises(ReadOnlyViolationError):
                rw_page.send(forbidden, {})

    methods = server.methods()
    assert "Input.insertText" in methods
    assert "DOM.setFileInputFiles" in methods
    assert "Network.setCookie" not in methods


def test_write_page_scripts_never_touch_cookies_or_raw_http_and_never_publish() -> None:
    scripts = {
        "like_probe": JS_LIKE_PROBE,
        "collect_probe": JS_COLLECT_PROBE,
        "follow_probe": JS_FOLLOW_PROBE,
        "follow_confirm_probe": JS_FOLLOW_CONFIRM_PROBE,
        "comment_input_probe": JS_COMMENT_INPUT_PROBE,
        "comment_submit_probe": JS_COMMENT_SUBMIT_PROBE,
        "creator_login_state": JS_CREATOR_LOGIN_STATE,
        "creator_form_probe": JS_CREATOR_FORM_PROBE,
        "creator_focus_title": JS_CREATOR_FOCUS_TITLE,
        "creator_focus_body": JS_CREATOR_FOCUS_BODY,
        "creator_draft_button_probe": JS_CREATOR_DRAFT_BUTTON_PROBE,
        "creator_draft_status": JS_CREATOR_DRAFT_STATUS,
    }
    forbidden = (
        "document.cookie",
        "fetch(",
        "XMLHttpRequest",
        "sendBeacon",
        "localStorage",
        "sessionStorage",
        "indexedDB",
        ".click()",
    )
    for name, script in scripts.items():
        assert f"/*xhs-cli:{name}*/" in script
        for needle in forbidden:
            assert needle not in script

    # Draft button probe explicitly skips any button containing "发布".
    assert 'text.indexOf("发布") !== -1' in JS_CREATOR_DRAFT_BUTTON_PROBE
    assert 'text.indexOf("发布") !== -1' in JS_CREATOR_DRAFT_STATUS


# ----------------------------------------------------------- validation & guard


def test_validate_comment_and_draft_inputs(tmp_path: Path) -> None:
    assert validate_comment_text("  写得真清楚  ") == "写得真清楚"
    with pytest.raises(InvalidArgumentError):
        validate_comment_text("   ")
    with pytest.raises(InvalidArgumentError):
        validate_comment_text("字" * 1001)

    img = _make_sample_image(tmp_path, "pic.jpg")
    title, body, images, warnings = validate_draft_inputs("合成标题", "合成正文内容", [str(img)])
    assert title == "合成标题"
    assert body == "合成正文内容"
    assert images == [str(img.resolve())]
    assert warnings == []

    # Title > 20 chars + no images produces gentle warnings without failing.
    _, _, _, soft_warnings = validate_draft_inputs("超" * 25, "正文", [])
    assert any("20" in item for item in soft_warnings)
    assert any("--image" in item for item in soft_warnings)

    with pytest.raises(InvalidArgumentError):
        validate_draft_inputs("", "正文")
    with pytest.raises(InvalidArgumentError):
        validate_draft_inputs("标题", "   ")
    with pytest.raises(InvalidArgumentError):
        validate_draft_inputs("标题", "正文", [str(tmp_path / "missing.png")])

    bad_ext = tmp_path / "doc.txt"
    bad_ext.write_text("hi", encoding="utf-8")
    with pytest.raises(InvalidArgumentError):
        validate_draft_inputs("标题", "正文", [str(bad_ext)])

    many = [str(_make_sample_image(tmp_path, f"i{i}.png")) for i in range(19)]
    with pytest.raises(InvalidArgumentError):
        validate_draft_inputs("标题", "正文", many)


def test_require_write_confirmation_matrix() -> None:
    assert require_write_confirmation(dry_run=True, yes=False, action="点赞") == []
    assert require_write_confirmation(dry_run=False, yes=True, action="点赞") == []
    both = require_write_confirmation(dry_run=True, yes=True, action="点赞")
    assert both and "--dry-run" in both[0]
    with pytest.raises(InvalidArgumentError):
        require_write_confirmation(dry_run=False, yes=False, action="点赞")


def test_write_throttle_and_rate_limiter(isolated_config: Path) -> None:
    with pytest.raises(InvalidArgumentError):
        WriteThrottle(0.5, 2.0)
    with pytest.raises(InvalidArgumentError):
        WriteThrottle(4.0, 2.0)

    slept: list[float] = []
    wt = WriteThrottle(2.5, 4.5, sleep=slept.append, uniform=lambda a, b: (a + b) / 2)
    assert wt.wait() == pytest.approx(3.5)
    assert slept == [pytest.approx(3.5)]

    clock = [1_700_000_000.0]
    store = ConfigStore(isolated_config)
    limiter = WriteRateLimiter(
        store,
        cooldown_sec=10.0,
        max_per_hour=2,
        max_per_day=3,
        now=lambda: clock[0],
    )
    assert limiter.status()["allowed"] is True
    limiter.check()
    limiter.record("like")
    assert stat.S_IMODE(store.write_log_file.stat().st_mode) == FILE_MODE

    # Immediate second write is blocked by cooldown.
    with pytest.raises(RateLimitError, match="冷却"):
        limiter.check()

    # After cooldown passes, second write succeeds.
    clock[0] += 11.0
    limiter.check()
    limiter.record("collect")

    # Third write inside 1 hour hits hourly cap (2/2).
    clock[0] += 20.0
    with pytest.raises(RateLimitError, match="1 小时"):
        limiter.check()

    # After 1 hour passes, third write succeeds; fourth inside 24h hits daily cap (3/3).
    clock[0] += 3605.0
    limiter.check()
    limiter.record("follow")

    clock[0] += 3605.0
    with pytest.raises(RateLimitError, match="24 小时"):
        limiter.check()

    # After 24 hours, all old entries expire.
    clock[0] += 86405.0
    assert limiter.status()["used_last_day"] == 0
    assert limiter.status()["allowed"] is True


# -------------------------------------------------------------- Mock CDP E2E


def test_writer_like_and_unlike_with_idempotency(
    mock_cdp: Any, scripted: Any, isolated_config: Path
) -> None:
    clock = [1_700_000_000.0]
    limiter = WriteRateLimiter(ConfigStore(isolated_config), cooldown_sec=5.0, now=lambda: clock[0])

    # 1) Like from inactive -> active
    script = scripted(
        {
            "login_state": logged_in_state(),
            "like_probe": [
                {"found": True, "active": False, "count": "10", "x": 120, "y": 240},
                {"found": True, "active": True, "count": "11", "x": 120, "y": 240},
            ],
        }
    )
    server = mock_cdp(evaluate=script)
    writer = XhsWriter(CDPClient(server.url, timeout=5), _fast_write_throttle(), limiter)
    res = writer.like(NOTE_ID_1)
    assert res["executed"] is True
    assert res["changed"] is True
    assert res["active"] is True
    mouse_events = server.params_for("Input.dispatchMouseEvent")
    assert [e["type"] for e in mouse_events] == ["mouseMoved", "mousePressed", "mouseReleased"]
    assert mouse_events[1]["x"] == 120 and mouse_events[1]["y"] == 240

    # 2) Already active -> idempotent no-op (no mouse click, no rate-limit hit)
    clock[0] += 10.0
    script2 = scripted(
        {
            "login_state": logged_in_state(),
            "like_probe": {"found": True, "active": True, "count": "11", "x": 120, "y": 240},
        }
    )
    server2 = mock_cdp(evaluate=script2)
    writer2 = XhsWriter(CDPClient(server2.url, timeout=5), _fast_write_throttle(), limiter)
    res2 = writer2.like(NOTE_ID_1)
    assert res2["executed"] is False
    assert res2["already_in_state"] is True
    assert server2.params_for("Input.dispatchMouseEvent") == []

    # 3) Undo like -> active becomes False
    script3 = scripted(
        {
            "login_state": logged_in_state(),
            "like_probe": [
                {"found": True, "active": True, "count": "11", "x": 120, "y": 240},
                {"found": True, "active": False, "count": "10", "x": 120, "y": 240},
            ],
        }
    )
    server3 = mock_cdp(evaluate=script3)
    writer3 = XhsWriter(CDPClient(server3.url, timeout=5), _fast_write_throttle(), limiter)
    res3 = writer3.like(NOTE_ID_1, undo=True)
    assert res3["action"] == "unlike"
    assert res3["executed"] is True
    assert res3["active"] is False


def test_writer_collect_and_follow_with_confirm_modal(
    mock_cdp: Any, scripted: Any, isolated_config: Path
) -> None:
    clock = [1_700_000_000.0]
    limiter = WriteRateLimiter(ConfigStore(isolated_config), cooldown_sec=5.0, now=lambda: clock[0])

    collect_server = mock_cdp(
        evaluate=scripted(
            {
                "login_state": logged_in_state(),
                "collect_probe": [
                    {"found": True, "active": False, "x": 200, "y": 300},
                    {"found": True, "active": True, "x": 200, "y": 300},
                ],
            }
        )
    )
    writer = XhsWriter(CDPClient(collect_server.url, timeout=5), _fast_write_throttle(), limiter)
    c_res = writer.collect(NOTE_ID_1)
    assert c_res["executed"] is True
    assert c_res["active"] is True

    # Unfollow triggers a confirm dialog click as well.
    clock[0] += 20.0
    follow_server = mock_cdp(
        evaluate=scripted(
            {
                "login_state": logged_in_state(),
                "follow_probe": [
                    {"found": True, "following": True, "label": "已关注", "x": 310, "y": 140},
                    {"found": True, "following": False, "label": "关注", "x": 310, "y": 140},
                ],
                "follow_confirm_probe": {"found": True, "label": "确定", "x": 450, "y": 380},
            }
        )
    )
    f_writer = XhsWriter(CDPClient(follow_server.url, timeout=5), _fast_write_throttle(), limiter)
    f_res = f_writer.follow(USER_ID, undo=True)
    assert f_res["action"] == "unfollow"
    assert f_res["executed"] is True
    assert f_res["following"] is False
    pressed = [
        e for e in follow_server.params_for("Input.dispatchMouseEvent") if e["type"] == "mousePressed"
    ]
    assert [(e["x"], e["y"]) for e in pressed] == [(310, 140), (450, 380)]


def test_writer_comment_e2e_and_login_required(
    mock_cdp: Any, scripted: Any, isolated_config: Path
) -> None:
    limiter = WriteRateLimiter(ConfigStore(isolated_config), cooldown_sec=5.0)
    server = mock_cdp(
        evaluate=scripted(
            {
                "login_state": logged_in_state(),
                "comment_input_probe": [
                    {"found": True, "ready": False, "x": 100, "y": 500},
                    {"found": True, "ready": True, "x": 150, "y": 520},
                ],
                "comment_submit_probe": {
                    "found": True,
                    "disabled": False,
                    "label": "发送",
                    "x": 280,
                    "y": 520,
                },
            }
        )
    )
    writer = XhsWriter(CDPClient(server.url, timeout=5), _fast_write_throttle(), limiter)
    res = writer.comment(NOTE_ID_1, "很有启发，感谢分享。")
    assert res["executed"] is True
    assert res["text"] == "很有启发，感谢分享。"
    assert server.params_for("Input.insertText") == [{"text": "很有启发，感谢分享。"}]

    # Logged-out page raises AuthRequiredError before any write.
    out_server = mock_cdp(evaluate=scripted({"login_state": logged_out_state()}))
    out_writer = XhsWriter(CDPClient(out_server.url, timeout=5), _fast_write_throttle())
    with pytest.raises(AuthRequiredError):
        out_writer.comment(NOTE_ID_1, "测试")
    assert out_server.params_for("Input.insertText") == []


def test_writer_draft_create_saves_draft_only_and_never_publishes(
    mock_cdp: Any, scripted: Any, tmp_path: Path, isolated_config: Path
) -> None:
    img = _make_sample_image(tmp_path, "cover.png")
    limiter = WriteRateLimiter(ConfigStore(isolated_config), cooldown_sec=5.0)
    server = mock_cdp(
        evaluate=scripted(
            {
                "creator_login_state": {"url": CREATOR_PUBLISH_URL, "logged_in": True},
                "creator_form_probe": {
                    "has_file_input": True,
                    "file_selector": "input[type='file']",
                    "has_title": True,
                    "has_body": True,
                },
                "creator_focus_title": {"found": True, "x": 220, "y": 180},
                "creator_focus_body": {"found": True, "x": 220, "y": 320},
                "creator_draft_button_probe": {
                    "found": True,
                    "label": "暂存离开",
                    "disabled": False,
                    "x": 160,
                    "y": 640,
                },
                "creator_draft_status": {"saved": True, "needs_confirm": False},
            }
        )
    )
    writer = XhsWriter(CDPClient(server.url, timeout=5), _fast_write_throttle(), limiter)
    res = writer.create_draft(title="合成草稿标题", body="合成草稿正文内容", images=[str(img)])
    assert res["draft_only"] is True
    assert res["published"] is False
    assert res["executed"] is True
    assert res["saved_confirmed"] is True
    assert res["image_count"] == 1
    assert server.params_for("DOM.setFileInputFiles") == [
        {"nodeId": 42, "files": [str(img.resolve())]}
    ]
    assert server.params_for("Input.insertText") == [
        {"text": "合成草稿标题"},
        {"text": "合成草稿正文内容"},
    ]

    # Safety refusal if a page script ever returns a label containing "发布".
    bad_server = mock_cdp(
        evaluate=scripted(
            {
                "creator_login_state": {"url": CREATOR_PUBLISH_URL, "logged_in": True},
                "creator_form_probe": {"has_file_input": False, "has_title": True, "has_body": True},
                "creator_focus_title": {"found": True, "x": 220, "y": 180},
                "creator_focus_body": {"found": True, "x": 220, "y": 320},
                "creator_draft_button_probe": {
                    "found": True,
                    "label": "立即发布",
                    "disabled": False,
                    "x": 160,
                    "y": 640,
                },
            }
        )
    )
    bad_writer = XhsWriter(CDPClient(bad_server.url, timeout=5), _fast_write_throttle())
    with pytest.raises(NotFoundError, match="误公开发布"):
        bad_writer.create_draft(title="标题", body="正文")


# --------------------------------------------------------------- CLI contracts


@pytest.mark.parametrize(
    ("argv", "command", "expected_action"),
    [
        (["like", NOTE_ID_1, "--dry-run"], "like", "like"),
        (["like", NOTE_ID_1, "--undo", "--dry-run"], "like", "unlike"),
        (["collect", NOTE_ID_1, "--dry-run"], "collect", "collect"),
        (["collect", NOTE_ID_1, "--undo", "--dry-run"], "collect", "uncollect"),
        (["follow", USER_ID, "--dry-run"], "follow", "follow"),
        (["follow", USER_ID, "--undo", "--dry-run"], "follow", "unfollow"),
        (["comment", NOTE_ID_1, "--text", "合成评论", "--dry-run"], "comment", "comment"),
        (
            ["draft", "create", "--title", "合成标题", "--body", "合成正文", "--dry-run"],
            "draft create",
            "draft_create",
        ),
    ],
)
def test_write_commands_dry_run_json_without_cdp(
    run_cli: Any,
    closed_port: int,
    isolated_config: Path,
    argv: list[str],
    command: str,
    expected_action: str,
) -> None:
    # Even pointing at a closed CDP port, --dry-run succeeds offline and touches no write log.
    code, out, _err = run_cli(["--cdp-url", f"http://127.0.0.1:{closed_port}", *argv, "--json"])
    assert code == 0
    data = _ok_data(out, command)
    assert data["dry_run"] is True
    assert data["executed"] is False
    assert data["action"] == expected_action
    assert "write_guard" in data
    assert not ConfigStore(isolated_config).write_log_file.exists()


@pytest.mark.parametrize(
    "argv",
    [
        ["like", NOTE_ID_1],
        ["collect", NOTE_ID_1],
        ["follow", USER_ID],
        ["comment", NOTE_ID_1, "--text", "合成评论"],
        ["draft", "create", "--title", "合成标题", "--body", "合成正文"],
    ],
)
def test_write_commands_require_yes_without_dry_run(run_cli: Any, argv: list[str]) -> None:
    code, out, _err = run_cli([*argv, "--json"])
    assert code == 2
    err = _err_payload(out)
    assert err["code"] == "INVALID_ARGUMENT"
    assert "--yes" in err["message"]


def test_write_commands_reject_fast_global_delay(run_cli: Any) -> None:
    code, out, _err = run_cli(["--delay", "0.5", "like", NOTE_ID_1, "--dry-run", "--json"])
    assert code == 2
    assert _err_payload(out)["code"] == "INVALID_ARGUMENT"


def test_cli_write_end_to_end_via_mock_cdp(
    run_cli: Any, mock_cdp: Any, scripted: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "build_write_throttle", lambda args, cfg: _fast_write_throttle())
    server = mock_cdp(
        evaluate=scripted(
            {
                "login_state": logged_in_state(),
                "like_probe": [
                    {"found": True, "active": False, "x": 100, "y": 200},
                    {"found": True, "active": True, "x": 100, "y": 200},
                ],
            }
        )
    )
    code, out, err = run_cli(["--cdp-url", server.url, "like", NOTE_ID_1, "--yes", "--json"])
    assert code == 0
    assert err == ""
    data = _ok_data(out, "like")
    assert data["executed"] is True
    assert data["active"] is True
    assert data["rate_limit"]["used_last_hour"] == 1

    # Immediate second CLI write is blocked by cooldown and returns RATE_LIMITED.
    code2, out2, _err2 = run_cli(["--cdp-url", server.url, "like", NOTE_ID_1, "--yes", "--json"])
    assert code2 == 1
    assert _err_payload(out2)["code"] == "RATE_LIMITED"


def test_doctor_reports_write_guard(run_cli: Any) -> None:
    code, out, _err = run_cli(["doctor", "--offline", "--json"])
    assert code == 0
    data = _ok_data(out, "doctor")
    assert data["version"] == "0.3.0"
    assert data["write_guard"]["requires_yes"] is True
    assert data["write_guard"]["supports_dry_run"] is True
    assert data["write_guard"]["draft_only_never_publish"] is True
    assert data["write_guard"]["rate_limit"]["max_per_hour"] == 10


@pytest.mark.parametrize(
    "argv",
    [
        ["like", NOTE_ID_1, "--dry-run"],
        ["collect", NOTE_ID_1, "--undo", "--dry-run"],
        ["follow", USER_ID, "--dry-run"],
        ["comment", NOTE_ID_1, "--text", "合成评论", "--dry-run"],
        ["draft", "create", "--title", "合成标题", "--body", "合成正文", "--dry-run"],
    ],
)
def test_write_commands_json_before_and_after_equivalent(
    run_cli: Any, argv: list[str]
) -> None:
    before = run_cli(["--json", *argv])
    after = run_cli([*argv, "--json"])
    assert before[0] == after[0] == 0
    assert json.loads(before[1]) == json.loads(after[1])


def test_draft_create_cli_requires_creator_login(
    run_cli: Any, mock_cdp: Any, scripted: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "build_write_throttle", lambda args, cfg: _fast_write_throttle())
    server = mock_cdp(
        evaluate=scripted(
            {"creator_login_state": {"url": "https://creator.xiaohongshu.com/login", "logged_in": False}}
        )
    )
    code, out, _err = run_cli(
        [
            "--cdp-url",
            server.url,
            "draft",
            "create",
            "--title",
            "合成标题",
            "--body",
            "合成正文",
            "--yes",
            "--json",
        ]
    )
    assert code == 3
    assert _err_payload(out)["code"] == "AUTH_REQUIRED"

