"""URL / id normalization, throttle bounds and read-only page-script guards."""

from __future__ import annotations

import pytest

from tests.conftest import NOTE_ID_1, NOTE_ID_2, OTHER_USER_ID, USER_ID
from xhs_cli.errors import BlockedDomainError, InvalidArgumentError
from xhs_cli.scraper import (
    JS_LOGIN_STATE,
    JS_NOTE_CARDS,
    JS_NOTE_DETAIL,
    JS_OPEN_FOLLOWING,
    JS_PROFILE,
    JS_RELATION_ITEMS,
    Throttle,
    absolute_url,
    extract_note_id,
    extract_user_id,
    js_scroll_by,
    js_scroll_probe,
    normalize_note_target,
    normalize_user_target,
    note_url,
    profile_url,
    search_url,
)


def test_extract_note_id_prefers_explore_and_discovery() -> None:
    assert extract_note_id(f"/explore/{NOTE_ID_1}") == NOTE_ID_1
    assert extract_note_id(f"/discovery/item/{NOTE_ID_2}") == NOTE_ID_2
    assert extract_note_id(f"/explore/{NOTE_ID_1}?xsec_token=synthetic") == NOTE_ID_1


def test_extract_note_id_never_returns_the_profile_user_id() -> None:
    # Regression: a profile href must not be mistaken for a note id.
    assert extract_note_id(f"/user/profile/{USER_ID}") == ""
    assert extract_note_id(f"https://www.xiaohongshu.com/user/profile/{USER_ID}") == ""
    assert extract_note_id(f"/user/profile/{USER_ID}?xsec_token=synthetic") == ""


def test_extract_note_id_reads_cover_href_last_segment() -> None:
    assert extract_note_id(f"/user/profile/{USER_ID}/{NOTE_ID_1}") == NOTE_ID_1
    assert extract_note_id(f"/user/profile/{USER_ID}/{NOTE_ID_2}?xsec_token=synthetic") == NOTE_ID_2
    assert extract_note_id("/user/profile/alice/notes") == ""
    assert extract_note_id("") == ""


def test_extract_user_id() -> None:
    assert extract_user_id(f"/user/profile/{USER_ID}?xsec_token=synthetic") == USER_ID
    assert extract_user_id(f"/user/profile/{USER_ID}/{NOTE_ID_1}") == USER_ID
    assert extract_user_id(f"/explore/{NOTE_ID_1}") == ""


def test_normalize_user_target() -> None:
    assert normalize_user_target(USER_ID) == (USER_ID, profile_url(USER_ID))
    assert normalize_user_target(USER_ID.upper()) == (USER_ID, profile_url(USER_ID))
    url = f"https://www.xiaohongshu.com/user/profile/{USER_ID}?xsec_token=synthetic"
    assert normalize_user_target(url) == (USER_ID, profile_url(USER_ID))
    assert normalize_user_target(f"/user/profile/{OTHER_USER_ID}")[0] == OTHER_USER_ID


def test_normalize_user_target_rejects_garbage() -> None:
    with pytest.raises(InvalidArgumentError):
        normalize_user_target("")
    with pytest.raises(InvalidArgumentError):
        normalize_user_target("not-an-id")
    with pytest.raises(BlockedDomainError):
        normalize_user_target(f"https://example.com/user/profile/{USER_ID}")


def test_normalize_note_target() -> None:
    assert normalize_note_target(NOTE_ID_1) == (NOTE_ID_1, note_url(NOTE_ID_1))
    explore = f"https://www.xiaohongshu.com/explore/{NOTE_ID_1}?xsec_token=synthetic"
    assert normalize_note_target(explore) == (NOTE_ID_1, explore)
    discovery = f"https://www.xiaohongshu.com/discovery/item/{NOTE_ID_2}"
    assert normalize_note_target(discovery) == (NOTE_ID_2, discovery)


def test_normalize_note_target_rejects_profile_url() -> None:
    # Regression: a bare profile URL carries a user id, never a note id.
    with pytest.raises(InvalidArgumentError):
        normalize_note_target(f"https://www.xiaohongshu.com/user/profile/{USER_ID}")
    with pytest.raises(InvalidArgumentError):
        normalize_note_target("nonsense")
    with pytest.raises(BlockedDomainError):
        normalize_note_target(f"https://example.com/explore/{NOTE_ID_1}")


def test_profile_url_tabs_and_search_url() -> None:
    assert profile_url(USER_ID) == f"https://www.xiaohongshu.com/user/profile/{USER_ID}"
    assert profile_url(USER_ID, tab="fav").endswith("?tab=fav")
    assert profile_url(USER_ID, tab="liked").endswith("?tab=liked")
    assert profile_url(USER_ID, tab="history").endswith("?tab=browseHistory")
    url = search_url("合成 关键词")
    assert url.startswith("https://www.xiaohongshu.com/search_result?keyword=")
    assert "source=web_search_result_notes" in url
    assert " " not in url


def test_absolute_url_resolves_and_guards() -> None:
    assert absolute_url("/explore/x") == "https://www.xiaohongshu.com/explore/x"
    assert absolute_url("//www.xiaohongshu.com/explore/x") == "https://www.xiaohongshu.com/explore/x"
    with pytest.raises(BlockedDomainError):
        absolute_url("https://example.com/explore/x")
    with pytest.raises(InvalidArgumentError):
        absolute_url("  ")


def test_throttle_waits_inside_bounds() -> None:
    slept: list[float] = []
    throttle = Throttle(1.2, 2.2, sleep=slept.append, uniform=lambda low, high: (low + high) / 2)
    assert throttle.wait() == pytest.approx(1.7)
    assert slept == [pytest.approx(1.7)]
    assert throttle.calls == 1


def test_throttle_refuses_high_frequency_settings() -> None:
    with pytest.raises(InvalidArgumentError):
        Throttle(0.1, 2.0)
    with pytest.raises(InvalidArgumentError):
        Throttle(2.0, 1.0)


def test_page_scripts_are_marked_and_read_only() -> None:
    scripts = {
        "login_state": JS_LOGIN_STATE,
        "profile": JS_PROFILE,
        "note_cards": JS_NOTE_CARDS,
        "open_following": JS_OPEN_FOLLOWING,
        "relation_items": JS_RELATION_ITEMS,
        "note_detail": JS_NOTE_DETAIL,
        "scroll_probe": js_scroll_probe(None),
        "scroll_by": js_scroll_by(None, 600),
    }
    forbidden = (
        "document.cookie",
        "fetch(",
        "XMLHttpRequest",
        "sendBeacon",
        "localStorage",
        "sessionStorage",
        "indexedDB",
    )
    for name, script in scripts.items():
        assert f"/*xhs-cli:{name}*/" in script
        for needle in forbidden:
            assert needle not in script
        if name != "open_following":
            assert ".click()" not in script
    assert ".click()" in JS_OPEN_FOLLOWING


def test_page_scripts_use_confirmed_selectors() -> None:
    assert "a[href*='/user/profile/']" in JS_LOGIN_STATE
    assert ".login-container, .login-modal" in JS_LOGIN_STATE
    assert "section.note-item" in JS_NOTE_CARDS
    assert "a.title" in JS_NOTE_CARDS
    assert "a.author" in JS_NOTE_CARDS
    assert ".like-wrapper .count" in JS_NOTE_CARDS
    assert ".user-name" in JS_PROFILE
    assert ".user-redId" in JS_PROFILE
    assert ".user-IP" in JS_PROFILE
    assert ".user-desc" in JS_PROFILE
    assert ".user-tags span" in JS_PROFILE
    assert ".user-interactions > div" in JS_PROFILE
    assert ".user-interactions > div" in JS_OPEN_FOLLOWING
    assert ".xhs-relation-panel" in JS_RELATION_ITEMS
    assert ".xhs-relation-item" in JS_RELATION_ITEMS
    assert ".xhs-relation-name" in JS_RELATION_ITEMS
    assert ".xhs-relation-desc" in JS_RELATION_ITEMS
    assert ".xhs-relation-star" in JS_RELATION_ITEMS
    assert "#detail-title" in JS_NOTE_DETAIL
    assert "#detail-desc" in JS_NOTE_DETAIL
    assert ".bottom-container .date" in JS_NOTE_DETAIL
    assert ".parent-comment > .comment-item" in JS_NOTE_DETAIL
    assert ".swiper-slide img, .note-slider img" in JS_NOTE_DETAIL


def test_scroll_scripts_embed_selector_and_delta() -> None:
    probe = js_scroll_probe(".xhs-following-scroll")
    assert '".xhs-following-scroll"' in probe
    assert "/*xhs-cli:scroll_probe*/" in probe
    scroll = js_scroll_by(None, 900)
    assert "const delta = 900;" in scroll
    assert "const selector = null;" in scroll
