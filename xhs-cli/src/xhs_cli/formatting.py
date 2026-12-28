"""Display helpers: counts, timestamps and plain-text terminal tables."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from datetime import UTC, datetime

_COUNT_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*([万亿])?$")


def now_iso() -> str:
    """Current UTC time as an ISO-8601 string (used for `fetched_at` and sync stamps)."""
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def format_count(value: object) -> str:
    """Format a large integer for terminal display (万 / 亿)."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return "" if value is None else str(value)
    if number < 10000:
        return str(number)
    if number < 100_000_000:
        return f"{number / 10000:.1f}万".replace(".0万", "万")
    return f"{number / 100_000_000:.2f}亿".replace(".00亿", "亿")


def parse_count_text(value: object) -> int | None:
    """Parse a Xiaohongshu counter string such as `1234`, `1.2万` or `3.5亿`."""
    text = str(value or "").strip().replace(",", "")
    if not text:
        return None
    match = _COUNT_RE.match(text)
    if not match:
        return None
    number = float(match.group(1))
    unit = match.group(2)
    if unit == "万":
        number *= 10_000
    elif unit == "亿":
        number *= 100_000_000
    return int(number)


def display_width(text: str) -> int:
    """Approximate terminal display width considering East Asian wide characters."""
    width = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def truncate_display(text: str, max_width: int) -> str:
    """Truncate text to fit within `max_width` terminal cells."""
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
        ch_width = (
            0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1)
        )
        if used + ch_width > limit:
            break
        out.append(ch)
        used += ch_width
    return "".join(out) + "…"


def pad_display(text: str, width: int) -> str:
    """Right-pad text to an exact terminal display width."""
    pad = max(0, width - display_width(text))
    return text + (" " * pad)


def render_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
    *,
    max_widths: Sequence[int | None] | None = None,
) -> str:
    """Render a plain-text table suitable for terminals."""
    col_count = len(headers)
    limits = list(max_widths) if max_widths is not None else [None] * col_count

    processed_rows: list[list[str]] = []
    widths = [display_width(h) for h in headers]

    for row in rows:
        cells: list[str] = []
        for idx in range(col_count):
            raw = str(row[idx]) if idx < len(row) else ""
            limit = limits[idx]
            cell = truncate_display(raw, limit) if limit is not None else " ".join(raw.split())
            widths[idx] = max(widths[idx], display_width(cell))
            cells.append(cell)
        processed_rows.append(cells)

    header_line = "  ".join(pad_display(headers[i], widths[i]) for i in range(col_count))
    sep_line = "  ".join("-" * widths[i] for i in range(col_count))
    body_lines = [
        "  ".join(pad_display(row[i], widths[i]) for i in range(col_count)) for row in processed_rows
    ]
    return "\n".join([header_line, sep_line, *body_lines])
