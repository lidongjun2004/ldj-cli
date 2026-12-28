"""Display helpers: masking, duration/count/time formatting, terminal tables."""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from datetime import datetime


def mask_secret(value: str, *, head: int = 4, tail: int = 4) -> str:
    """Return a masked preview of a secret; never returns the full value."""
    text = value or ""
    if not text:
        return ""
    if len(text) <= head + tail:
        return "*" * len(text)
    return f"{text[:head]}***{text[-tail:]}"


def format_duration(value: object) -> str:
    """Format seconds (int or numeric string) or an already formatted `mm:ss` string."""
    if value is None:
        return ""
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return ""
        if ":" in text:
            return text
        if not text.isdigit():
            return text
        seconds = int(text)
    else:
        try:
            seconds = int(value)
        except (TypeError, ValueError):
            return str(value)
    if seconds < 0:
        return "0:00"
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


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


def format_timestamp(value: object) -> str:
    """Format a Unix timestamp (seconds) as local `YYYY-MM-DD HH:MM`."""
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return "" if value is None else str(value)
    if seconds <= 0:
        return ""
    return datetime.fromtimestamp(seconds).strftime("%Y-%m-%d %H:%M")


def display_width(text: str) -> int:
    """Approximate terminal display width considering East Asian wide characters."""
    width = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def truncate_display(text: str, max_width: int) -> str:
    """Truncate text to fit within max_width terminal cells."""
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
        ch_w = 0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1)
        if used + ch_w > limit:
            break
        out.append(ch)
        used += ch_w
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
