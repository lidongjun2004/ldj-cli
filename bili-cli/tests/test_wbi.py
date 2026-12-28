"""WBI signing tests: reorder table, filtering, signature vector and key cache."""

from __future__ import annotations

import hashlib
import urllib.parse

import pytest

from bili_cli import wbi

IMG_KEY = "abcdefghijklmnopqrstuvwxyzabcdef"
SUB_KEY = "ghijklmnopqrstuvwxyzabcdefghijkl"
MIXIN = "uvscbixgpykfgdtjbrfxhjqtdconmmpn"


def test_mixin_key_matches_expected_reordering():
    assert wbi.mixin_key(IMG_KEY, SUB_KEY) == MIXIN
    assert len(MIXIN) == 32


def test_mixin_key_rejects_short_material():
    with pytest.raises(ValueError):
        wbi.mixin_key("short", "keys")


def test_filter_value_drops_bilibili_stripped_characters():
    assert wbi.filter_value("a!b'c(d)e*f") == "abcdef"
    assert wbi.filter_value(12) == "12"


def test_sorted_query_sorts_keys_and_drops_none():
    assert wbi.sorted_query({"b": 2, "a": 1, "c": None}) == "a=1&b=2"


def test_sign_params_matches_known_vector():
    signed = wbi.sign_params(
        {"keyword": "Python", "page": 1, "page_size": 2}, MIXIN, wts=1700000000
    )
    assert signed["wts"] == 1700000000
    assert signed["w_rid"] == "63e9fdff49bef0446baa147a1d11f5c4"


def test_sign_params_is_reproducible_and_uses_sorted_query():
    params = {"keyword": "Python", "page": 1, "page_size": 2}
    first = wbi.sign_params(params, MIXIN, wts=1700000000)
    second = wbi.sign_params(params, MIXIN, wts=1700000000)
    assert first == second
    query = urllib.parse.urlencode(sorted({k: v for k, v in first.items() if k != "w_rid"}.items()))
    assert first["w_rid"] == hashlib.md5((query + MIXIN).encode()).hexdigest()


def test_sign_params_drops_none_and_filters_values():
    signed = wbi.sign_params({"a": "x!y", "b": None}, MIXIN, wts=1)
    assert "b" not in signed
    assert signed["a"] == "xy"


def test_extract_wbi_key():
    assert wbi.extract_wbi_key("https://i0.hdslb.com/bfs/wbi/abc123.png") == "abc123"
    assert wbi.extract_wbi_key("") == ""


def test_extract_buvid():
    assert wbi.extract_buvid({"data": {"b_3": "b3", "b_4": "b4"}}) == ("b3", "b4")
    assert wbi.extract_buvid({"data": None}) == ("", "")
    assert wbi.extract_buvid({}) == ("", "")


def test_extract_wbi_urls():
    payload = {"data": {"wbi_img": {"img_url": "a.png", "sub_url": "b.png"}}}
    assert wbi.extract_wbi_urls(payload) == ("a.png", "b.png")
    assert wbi.extract_wbi_urls({"data": {}}) == ("", "")


def _nav_payload() -> dict[str, object]:
    return {
        "data": {
            "wbi_img": {
                "img_url": f"https://i0.hdslb.com/bfs/wbi/{IMG_KEY}.png",
                "sub_url": f"https://i0.hdslb.com/bfs/wbi/{SUB_KEY}.png",
            }
        }
    }


def test_key_cache_fetches_once_within_ttl_and_refetches_afterwards():
    calls: list[int] = []
    clock = {"now": 0.0}

    def fetch() -> dict[str, object]:
        calls.append(1)
        return _nav_payload()

    cache = wbi.WbiKeyCache(fetch, ttl=100, clock=lambda: clock["now"])
    assert cache.mixin() == MIXIN
    assert cache.mixin() == MIXIN
    assert len(calls) == 1

    clock["now"] = 99.0
    assert cache.keys() == (IMG_KEY, SUB_KEY)
    assert len(calls) == 1

    clock["now"] = 100.0
    assert cache.mixin() == MIXIN
    assert len(calls) == 2

    cache.clear()
    assert cache.mixin() == MIXIN
    assert len(calls) == 3


def test_key_cache_force_refetches():
    calls: list[int] = []

    def fetch() -> dict[str, object]:
        calls.append(1)
        return _nav_payload()

    cache = wbi.WbiKeyCache(fetch)
    cache.mixin()
    cache.mixin(force=True)
    assert len(calls) == 2


def test_key_cache_requires_both_keys():
    cache = wbi.WbiKeyCache(lambda: {"data": {"wbi_img": {"img_url": "", "sub_url": ""}}})
    with pytest.raises(ValueError):
        cache.mixin()
