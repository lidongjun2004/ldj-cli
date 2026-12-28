"""WBI request signing and anonymous fingerprint helpers for Bilibili web APIs."""

from __future__ import annotations

import hashlib
import time
import urllib.parse
from collections.abc import Callable, Mapping
from typing import Any

NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
SPI_URL = "https://api.bilibili.com/x/frontend/finger/spi"

# Reorder table applied to (img_key + sub_key); the first 32 characters form the mixin key.
MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61,
    26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36,
    20, 34, 44, 52,
]  # fmt: skip

FILTERED_CHARS = "!'()*"
DEFAULT_TTL_SECONDS = 3600


def extract_wbi_key(url: str) -> str:
    """Extract the 32-character key from a wbi_img URL (…/<key>.png)."""
    if not url:
        return ""
    name = url.rsplit("/", 1)[-1]
    return name.split(".", 1)[0]


def mixin_key(img_key: str, sub_key: str) -> str:
    """Build the 32-character mixin key from the two WBI image keys."""
    raw = f"{img_key}{sub_key}"
    if len(raw) < len(MIXIN_KEY_ENC_TAB):
        raise ValueError("WBI key material is shorter than the 64-character reorder table")
    return "".join(raw[index] for index in MIXIN_KEY_ENC_TAB)[:32]


def filter_value(value: Any) -> str:
    """Stringify a parameter value and drop the characters Bilibili strips."""
    text = value if isinstance(value, str) else str(value)
    return "".join(ch for ch in text if ch not in FILTERED_CHARS)


def sorted_query(params: Mapping[str, Any]) -> str:
    """Build the canonical, key-sorted, urlencoded query used for signing."""
    cleaned = {key: filter_value(value) for key, value in params.items() if value is not None}
    return urllib.parse.urlencode(sorted(cleaned.items()))


def sign_params(
    params: Mapping[str, Any],
    mixin: str,
    *,
    wts: int | None = None,
) -> dict[str, Any]:
    """Return params plus `wts` and `w_rid` (md5 of sorted query + mixin key)."""
    payload = {key: filter_value(value) for key, value in params.items() if value is not None}
    payload["wts"] = int(time.time()) if wts is None else int(wts)
    query = urllib.parse.urlencode(sorted(payload.items()))
    payload["w_rid"] = hashlib.md5((query + mixin).encode("utf-8")).hexdigest()
    return payload


def extract_buvid(payload: Mapping[str, Any]) -> tuple[str, str]:
    """Extract (buvid3, buvid4) from an /x/frontend/finger/spi response."""
    data = payload.get("data")
    if not isinstance(data, Mapping):
        return "", ""
    return str(data.get("b_3") or ""), str(data.get("b_4") or "")


def extract_wbi_urls(payload: Mapping[str, Any]) -> tuple[str, str]:
    """Extract (img_url, sub_url) from an /x/web-interface/nav response."""
    data = payload.get("data")
    if not isinstance(data, Mapping):
        return "", ""
    wbi_img = data.get("wbi_img")
    if not isinstance(wbi_img, Mapping):
        return "", ""
    return str(wbi_img.get("img_url") or ""), str(wbi_img.get("sub_url") or "")


class WbiKeyCache:
    """In-memory cache of the WBI mixin key, refreshed from /x/web-interface/nav."""

    def __init__(
        self,
        fetch_nav: Callable[[], Mapping[str, Any]],
        *,
        ttl: int = DEFAULT_TTL_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._fetch_nav = fetch_nav
        self._ttl = ttl
        self._clock = clock
        self._mixin: str = ""
        self._img_key: str = ""
        self._sub_key: str = ""
        self._fetched_at: float = 0.0

    def _refresh(self) -> None:
        payload = self._fetch_nav()
        img_url, sub_url = extract_wbi_urls(payload)
        img_key = extract_wbi_key(img_url)
        sub_key = extract_wbi_key(sub_url)
        if not img_key or not sub_key:
            raise ValueError("nav 响应缺少 wbi_img 密钥")
        self._img_key = img_key
        self._sub_key = sub_key
        self._mixin = mixin_key(img_key, sub_key)
        self._fetched_at = self._clock()

    def keys(self, *, force: bool = False) -> tuple[str, str]:
        """Return (img_key, sub_key), refreshing when stale or when forced."""
        stale = (self._clock() - self._fetched_at) >= self._ttl
        if force or not self._mixin or stale:
            self._refresh()
        return self._img_key, self._sub_key

    def mixin(self, *, force: bool = False) -> str:
        """Return the cached 32-character mixin key."""
        self.keys(force=force)
        return self._mixin

    def clear(self) -> None:
        """Drop cached keys so the next call refetches them."""
        self._mixin = ""
        self._img_key = ""
        self._sub_key = ""
        self._fetched_at = 0.0
