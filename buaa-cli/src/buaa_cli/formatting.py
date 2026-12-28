"""Terminal tables, HTML-to-text cleanup, byte/time formatting and JSON envelopes."""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any

CST = timezone(timedelta(hours=8))

SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "svg", "iframe"})
BLOCK_TAGS = frozenset(
    {"p", "div", "section", "article", "tr", "li", "br", "h1", "h2", "h3", "h4", "h5", "h6"}
)
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")
_SPACE_RUN_RE = re.compile(r"[ \t\r\f\v]+")
_MULTI_NL_RE = re.compile(r"\n{3,}")


class _StripParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in SKIP_TAGS:
            self._skip += 1
        elif not self._skip and t in BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
        elif not self._skip and t in BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self._parts.append(data)

    def text(self) -> str:
        raw = "".join(self._parts)
        raw = _ZERO_WIDTH_RE.sub("", raw)
        lines = [_SPACE_RUN_RE.sub(" ", line).strip() for line in raw.splitlines()]
        joined = "\n".join(lines)
        return _MULTI_NL_RE.sub("\n\n", joined).strip()


def strip_html(html: str | None) -> str:
    """Convert HTML snippet to clean plain text."""
    if not html:
        return ""
    parser = _StripParser()
    try:
        parser.feed(html)
        parser.close()
    except (AssertionError, ValueError):
        return _SPACE_RUN_RE.sub(" ", _ZERO_WIDTH_RE.sub("", html)).strip()
    return parser.text()


def format_bytes(size: int | float | None) -> str:
    """Render byte count in binary human-readable units."""
    if size is None:
        return "-"
    val = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(val) < 1024.0 or unit == "TiB":
            return f"{int(val)} {unit}" if unit == "B" else f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{size} B"


def format_timestamp(value: Any, *, tz: timezone = CST) -> str | None:
    """Normalize epoch seconds/millis or string timestamps to ISO-8601."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        if value <= 0:
            return None
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, UTC).astimezone(tz).isoformat(timespec="seconds")
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return format_timestamp(int(text), tz=tz)
    return text


def display_width(text: str) -> int:
    width = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def truncate_display(text: str, max_width: int) -> str:
    clean = " ".join(text.split())
    if max_width <= 0:
        return ""
    if display_width(clean) <= max_width:
        return clean
    if max_width == 1:
        return "…"
    out: list[str] = []
    used = 0
    limit = max_width - 1
    for ch in clean:
        w = 0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1)
        if used + w > limit:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


def pad_display(text: str, width: int) -> str:
    return text + (" " * max(0, width - display_width(text)))


def render_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    max_widths: Sequence[int | None] | None = None,
) -> str:
    col_count = len(headers)
    limits = list(max_widths) if max_widths is not None else [None] * col_count
    widths = [display_width(h) for h in headers]
    processed: list[list[str]] = []

    for row in rows:
        cells: list[str] = []
        for idx in range(col_count):
            raw = "" if idx >= len(row) or row[idx] is None else str(row[idx])
            limit = limits[idx]
            cell = truncate_display(raw, limit) if limit is not None else " ".join(raw.split())
            widths[idx] = max(widths[idx], display_width(cell))
            cells.append(cell)
        processed.append(cells)

    header_line = "  ".join(pad_display(headers[i], widths[i]) for i in range(col_count))
    sep_line = "  ".join("-" * widths[i] for i in range(col_count))
    body_lines = [
        "  ".join(pad_display(row[i], widths[i]) for i in range(col_count))
        for row in processed
    ]
    return "\n".join([header_line, sep_line, *body_lines])


def json_ok(command: str, data: dict[str, Any], *, warnings: Sequence[str] = ()) -> str:
    payload = {
        "ok": True,
        "command": command,
        "data": data,
        "warnings": list(warnings),
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def json_error(command: str | None, error_dict: dict[str, Any]) -> str:
    payload = {
        "ok": False,
        "command": command,
        "error": error_dict,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)
