"""End-to-end tests against a local mock CDP server (HTTP + WebSocket)."""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import (
    NOTE_ID_1,
    NOTE_ID_2,
    OTHER_USER_ID,
    SYNTHETIC_IMAGE,
    USER_ID,
    logged_in_state,
    logged_out_state,
    make_card,
    make_detail,
    make_profile,
)
from xhs_cli.cdp import CDPClient, ensure_allowed_url, is_allowed_url
from xhs_cli.errors import (
    AuthRequiredError,
    BlockedDomainError,
    CDPUnavailableError,
    NotFoundError,
    ReadOnlyViolationError,
)
from xhs_cli.scraper import EXPLORE_URL, JS_LOGIN_STATE, Throttle, XhsScraper, profile_url


def test_http_discovery_and_target_lifecycle(mock_cdp: Any, scripted: Any) -> None:
    server = mock_cdp(evaluate=scripted())
    client = CDPClient(server.url, timeout=5)
    version = client.version()
    assert version["Browser"] == "MockChrome/1.2.3"
    assert version["webSocketDebuggerUrl"].startswith("ws://127.0.0.1:")
    assert client.list_targets() == []

    target = client.new_target(EXPLORE_URL)
    assert target.id
    assert target.type == "page"
    assert len(client.list_targets()) == 1
    assert client.close_target(target.id) is True
    assert client.list_targets() == []
    assert ("PUT", "/json/new?https%3A%2F%2Fwww.xiaohongshu.com%2Fexplore") in server.http_requests


def test_open_page_evaluate_navigate_and_input(mock_cdp: Any, scripted: Any) -> None:
    server = mock_cdp(evaluate=scripted())
    client = CDPClient(server.url, timeout=5)
    with client.open_page(EXPLORE_URL) as page:
        state = page.evaluate_json(JS_LOGIN_STATE)
        assert state["logged_in"] is True
        page.navigate(profile_url(USER_ID))
        page.wheel(10, 20, 900)
        page.press_escape()

    methods = server.methods()
    assert "Page.navigate" in methods
    assert methods.count("Input.dispatchMouseEvent") == 1
    assert methods.count("Input.dispatchKeyEvent") == 2
    wheel = server.params_for("Input.dispatchMouseEvent")[0]
    assert wheel == {"type": "mouseWheel", "x": 10, "y": 20, "deltaX": 0, "deltaY": 900}
    assert server.params_for("Page.navigate")[0]["url"] == profile_url(USER_ID)
    assert client.list_targets() == []


def test_read_only_method_allow_list(mock_cdp: Any, scripted: Any) -> None:
    server = mock_cdp(evaluate=scripted())
    client = CDPClient(server.url, timeout=5)
    with client.open_page(EXPLORE_URL) as page:
        for method in ("Network.setCookie", "Page.captureScreenshot", "Runtime.terminateExecution"):
            with pytest.raises(ReadOnlyViolationError):
                page.send(method, {})
        assert page.send("Page.enable") == {}
    assert "Network.setCookie" not in server.methods()


def test_blocked_domains_are_refused(mock_cdp: Any, scripted: Any) -> None:
    server = mock_cdp(evaluate=scripted())
    client = CDPClient(server.url, timeout=5)
    with pytest.raises(BlockedDomainError):
        client.new_target("https://example.com/")
    with client.open_page(EXPLORE_URL) as page:
        with pytest.raises(BlockedDomainError):
            page.navigate("https://www.xiaohongshu.com.evil.example/explore")
        with pytest.raises(BlockedDomainError):
            page.navigate("http://www.xiaohongshu.com/explore")
        with pytest.raises(BlockedDomainError):
            page.navigate("https://user:pass@www.xiaohongshu.com/explore")


def test_ensure_allowed_url_and_predicate() -> None:
    assert ensure_allowed_url(EXPLORE_URL) == EXPLORE_URL
    assert is_allowed_url("https://www.xiaohongshu.com/explore") is True
    assert is_allowed_url("https://xiaohongshu.com/explore") is False
    assert is_allowed_url("https://www.xiaohongshu.com.evil.example/") is False


def test_fragmented_and_ping_responses_are_handled(mock_cdp: Any, scripted: Any) -> None:
    server = mock_cdp(evaluate=scripted(), fragment=True, send_ping=True)
    client = CDPClient(server.url, timeout=5)
    with client.open_page(EXPLORE_URL) as page:
        assert page.evaluate_json(JS_LOGIN_STATE)["logged_in"] is True
        assert page.evaluate("/*xhs-cli:ready*/(() => document.readyState)()") == "complete"


def test_new_target_falls_back_to_browser_websocket(mock_cdp: Any, scripted: Any) -> None:
    server = mock_cdp(evaluate=scripted(), reject_new_target=True)
    client = CDPClient(server.url, timeout=5)
    target = client.new_target(EXPLORE_URL)
    assert target.id
    assert "Target.createTarget" in server.methods()
    assert len(client.list_targets()) == 1
    assert client.close_target(target.id) is True


def test_cdp_unavailable_error_contract(closed_port: int) -> None:
    client = CDPClient(f"http://127.0.0.1:{closed_port}", timeout=2)
    with pytest.raises(CDPUnavailableError) as excinfo:
        client.version()
    error = excinfo.value
    assert error.code == "CDP_UNAVAILABLE"
    assert error.exit_code == 4
    assert "remote-debugging-port" in error.hint
    assert error.to_dict()["code"] == "CDP_UNAVAILABLE"


def test_wait_until_ready_times_out(closed_port: int) -> None:
    client = CDPClient(f"http://127.0.0.1:{closed_port}", timeout=1)
    with pytest.raises(CDPUnavailableError):
        client.wait_until_ready(timeout=0.2, interval=0.05)


def build_scraper(server: Any, throttle: Throttle) -> XhsScraper:
    return XhsScraper(CDPClient(server.url, timeout=5), throttle)


def test_scraper_fetch_blogger_with_details(
    mock_cdp: Any, scripted: Any, instant_throttle: Throttle
) -> None:
    script = scripted(
        {
            "profile": make_profile(),
            "note_cards": {
                "items": [make_card(NOTE_ID_1), make_card(NOTE_ID_2, title="合成标题二")]
            },
            "note_detail": [
                make_detail(NOTE_ID_1),
                make_detail(NOTE_ID_2, title="合成标题二"),
            ],
        }
    )
    server = mock_cdp(evaluate=script)
    payload = build_scraper(server, instant_throttle).fetch_blogger(
        USER_ID, limit=5, details=True, comments=1
    )

    assert payload["profile"]["name"] == "alice_demo"
    assert payload["profile"]["user_id"] == USER_ID
    assert len(payload["notes"]) == 2
    first = payload["notes"][0]
    assert first["note_id"] == NOTE_ID_1
    assert first["title"] == "合成标题一"
    assert first["desc"].startswith("第一段")
    assert first["date"] == "2026-01-01"
    assert first["images"] == [SYNTHETIC_IMAGE]
    assert len(first["comments"]) == 1
    assert first["url"] == f"https://www.xiaohongshu.com/explore/{NOTE_ID_1}"
    assert payload["notes"][1]["title"] == "合成标题二"
    assert "Page.navigate" in server.methods()
    assert instant_throttle.calls > 0


def test_scraper_cards_only_skips_detail(
    mock_cdp: Any, scripted: Any, instant_throttle: Throttle
) -> None:
    script = scripted({"note_cards": {"items": [make_card(NOTE_ID_1)]}})
    server = mock_cdp(evaluate=script)
    payload = build_scraper(server, instant_throttle).fetch_blogger(
        USER_ID, limit=1, details=False, comments=0
    )
    assert payload["notes"][0]["desc"] == ""
    assert payload["notes"][0]["comments"] == []
    assert "note_detail" not in script.calls


def test_scraper_blogger_detail_failure_becomes_warning(
    mock_cdp: Any, scripted: Any, instant_throttle: Throttle
) -> None:
    script = scripted(
        {
            "note_cards": {"items": [make_card(NOTE_ID_1)]},
            "note_detail": {"note_id": NOTE_ID_1, "title": "", "desc": ""},
            "login_state": logged_in_state(),
        }
    )
    server = mock_cdp(evaluate=script)
    payload = build_scraper(server, instant_throttle).fetch_blogger(
        USER_ID, limit=1, details=True, comments=5
    )
    assert payload["notes"][0]["note_id"] == NOTE_ID_1
    assert payload["warnings"]
    assert "NOT_FOUND" in payload["warnings"][0]


def test_scraper_following_panel(mock_cdp: Any, scripted: Any, instant_throttle: Throttle) -> None:
    script = scripted(
        {
            "relation_items": {
                "open": True,
                "items": [
                    {
                        "name": "alice_demo",
                        "desc": "合成简介",
                        "starred": True,
                        "user_id": USER_ID,
                        "url": profile_url(USER_ID),
                    },
                    {
                        "name": "bob_demo",
                        "desc": "",
                        "starred": False,
                        "user_id": OTHER_USER_ID,
                        "url": profile_url(OTHER_USER_ID),
                    },
                ],
            }
        }
    )
    server = mock_cdp(evaluate=script)
    payload = build_scraper(server, instant_throttle).fetch_following(limit=10)

    assert payload["user_id"] == USER_ID
    assert [item["name"] for item in payload["items"]] == ["alice_demo", "bob_demo"]
    assert payload["items"][0]["starred"] is True
    assert payload["items"][1]["starred"] is False
    assert "open_following" in script.calls
    assert "scroll_probe" in script.calls
    assert server.params_for("Input.dispatchMouseEvent")


def test_scraper_requires_login(mock_cdp: Any, scripted: Any, instant_throttle: Throttle) -> None:
    server = mock_cdp(evaluate=scripted({"login_state": logged_out_state()}))
    scraper = build_scraper(server, instant_throttle)
    with pytest.raises(AuthRequiredError):
        scraper.fetch_following(limit=5)
    with pytest.raises(AuthRequiredError):
        scraper.fetch_tab("fav", limit=5)


def test_scraper_fetch_tab_and_search(
    mock_cdp: Any, scripted: Any, instant_throttle: Throttle
) -> None:
    script = scripted({"note_cards": {"items": [make_card(NOTE_ID_1)]}})
    server = mock_cdp(evaluate=script)
    scraper = build_scraper(server, instant_throttle)

    tab_payload = scraper.fetch_tab("history", limit=3)
    assert tab_payload["tab"] == "history"
    assert tab_payload["user_id"] == USER_ID
    assert tab_payload["items"][0]["note_id"] == NOTE_ID_1
    navigations = [item["url"] for item in server.params_for("Page.navigate")]
    assert any("tab=browseHistory" in url for url in navigations)

    search_payload = scraper.search("合成关键词", limit=3)
    assert search_payload["keyword"] == "合成关键词"
    assert search_payload["items"][0]["note_id"] == NOTE_ID_1
    assert any("search_result" in path for _method, path in server.http_requests)


def test_scraper_fetch_note_and_missing_note(
    mock_cdp: Any, scripted: Any, instant_throttle: Throttle
) -> None:
    server = mock_cdp(evaluate=scripted({"note_detail": make_detail(NOTE_ID_1)}))
    note = build_scraper(server, instant_throttle).fetch_note(NOTE_ID_1, comments=2)
    assert note["note_id"] == NOTE_ID_1
    assert note["title"] == "合成标题一"
    assert len(note["comments"]) == 2
    assert note["tags"] == ["合成标签", "演示"]

    empty = mock_cdp(
        evaluate=scripted(
            {
                "note_detail": {"note_id": "", "title": "", "desc": ""},
                "login_state": logged_in_state(),
            }
        )
    )
    with pytest.raises(NotFoundError):
        build_scraper(empty, instant_throttle).fetch_note(NOTE_ID_2, comments=1)


def test_scraper_uses_wheel_without_fallback_when_page_moves(
    mock_cdp: Any, scripted: Any, instant_throttle: Throttle
) -> None:
    script = scripted(
        {
            "note_cards": {"items": []},
            "scroll_probe": [
                {"found": True, "x": 10, "y": 20, "top": 0, "height": 2000, "client": 800},
                {"found": True, "x": 10, "y": 20, "top": 900, "height": 2000, "client": 800},
            ],
        }
    )
    server = mock_cdp(evaluate=script)
    build_scraper(server, instant_throttle).search("合成", limit=1)

    assert server.params_for("Input.dispatchMouseEvent") == [
        {"type": "mouseWheel", "x": 10, "y": 20, "deltaX": 0, "deltaY": 900}
    ]
    assert "scroll_by" not in script.calls


def test_scraper_falls_back_to_scripted_scroll(
    mock_cdp: Any, scripted: Any, instant_throttle: Throttle
) -> None:
    script = scripted({"note_cards": {"items": []}})
    server = mock_cdp(evaluate=script)
    build_scraper(server, instant_throttle).search("合成", limit=1)
    assert "scroll_by" in script.calls
    assert server.params_for("Input.dispatchMouseEvent")
