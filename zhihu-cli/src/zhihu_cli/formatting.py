"""HTML-to-text conversion, timestamp formatting and terminal table helpers.

Everything here is standard library only. `html_to_text` turns Zhihu answer /
article bodies into readable lightweight Markdown; `strip_tags` /
`clean_highlight` remove markup such as search `<em>` highlights.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any

SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "svg", "iframe"})
BLOCK_TAGS = frozenset(
    {
        "p",
        "div",
        "section",
        "article",
        "header",
        "footer",
        "main",
        "aside",
        "figure",
        "figcaption",
        "form",
        "table",
        "tbody",
        "thead",
        "tfoot",
        "tr",
        "dl",
        "dt",
        "dd",
        "address",
    }
)
HEADING_TAGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}

_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")
_SPACE_RUN_RE = re.compile(r"\s+")
_BLANK_LINES_RE = re.compile(r"\n{3,}")


class _HTMLToText(HTMLParser):
    """Convert Zhihu HTML into lightweight Markdown."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0
        self._pre_depth = 0
        self._quote_depth = 0
        self._list_stack: list[str] = []
        self._ol_counters: list[int] = []
        self._link_stack: list[str] = []

    def _emit(self, text: str) -> None:
        if not text:
            return
        if self._quote_depth and self._pre_depth == 0:
            text = text.replace("\n", "\n" + "> " * self._quote_depth)
        self._parts.append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return

        attr_map = {key.lower(): (value or "") for key, value in attrs}

        if tag == "br":
            self._emit("\n")
        elif tag in HEADING_TAGS:
            self._emit("\n\n" + "#" * HEADING_TAGS[tag] + " ")
        elif tag in ("ul", "ol"):
            self._list_stack.append(tag)
            self._ol_counters.append(0)
            self._emit("\n")
        elif tag == "li":
            depth = max(0, len(self._list_stack) - 1)
            indent = "  " * depth
            if self._list_stack and self._list_stack[-1] == "ol":
                self._ol_counters[-1] += 1
                marker = f"{self._ol_counters[-1]}. "
            else:
                marker = "- "
            self._emit("\n" + indent + marker)
        elif tag == "pre":
            self._pre_depth += 1
            self._emit("\n\n```\n")
        elif tag == "code" and self._pre_depth == 0:
            self._emit("`")
        elif tag in ("strong", "b"):
            self._emit("**")
        elif tag in ("em", "i"):
            self._emit("*")
        elif tag == "blockquote":
            self._quote_depth += 1
            self._emit("\n\n> ")
        elif tag == "a":
            self._link_stack.append(attr_map.get("href", "").strip())
        elif tag == "img":
            src = (
                attr_map.get("data-actualsrc")
                or attr_map.get("data-original")
                or attr_map.get("src")
                or ""
            ).strip()
            alt = attr_map.get("alt", "").strip() or "图片"
            self._emit(f"![{alt}]({src})" if src else f"[{alt}]")
        elif tag in ("td", "th"):
            self._emit(" | ")
        elif tag == "hr":
            self._emit("\n\n---\n\n")
        elif tag in BLOCK_TAGS:
            self._emit("\n\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth:
            return

        if tag in HEADING_TAGS:
            self._emit("\n\n")
        elif tag in ("ul", "ol"):
            if self._list_stack:
                self._list_stack.pop()
            if self._ol_counters:
                self._ol_counters.pop()
            self._emit("\n")
        elif tag == "pre":
            self._pre_depth = max(0, self._pre_depth - 1)
            self._emit("\n```\n\n")
        elif tag == "code" and self._pre_depth == 0:
            self._emit("`")
        elif tag in ("strong", "b"):
            self._emit("**")
        elif tag in ("em", "i"):
            self._emit("*")
        elif tag == "blockquote":
            self._quote_depth = max(0, self._quote_depth - 1)
            self._emit("\n\n")
        elif tag == "a":
            href = self._link_stack.pop() if self._link_stack else ""
            if href and not href.lower().startswith("javascript:"):
                self._emit(f" ({href})")
        elif tag in BLOCK_TAGS:
            self._emit("\n\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._pre_depth:
            self._emit(data)
            return
        if not data.strip():
            self._emit("\n" if "\n" in data else " ")
            return
        self._emit(_SPACE_RUN_RE.sub(" ", data))

    def get_text(self) -> str:
        text = "".join(self._parts)
        text = "\n".join(line.rstrip() for line in text.split("\n"))
        text = _BLANK_LINES_RE.sub("\n\n", text)
        return text.strip()


class _TagStripper(HTMLParser):
    """Collect text nodes only, dropping every tag."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in SKIP_TAGS:
            self._skip_depth += 1
        else:
            self._parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
        else:
            self._parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self._parts.append(data)

    def get_text(self) -> str:
        return "".join(self._parts)


def html_to_text(html: str | None) -> str:
    """Convert Zhihu HTML content into clean lightweight Markdown."""
    if not html:
        return ""
    parser = _HTMLToText()
    try:
        parser.feed(html)
        parser.close()
    except (AssertionError, ValueError):
        return strip_tags(html)
    return parser.get_text()


def strip_tags(html: str | None) -> str:
    """Remove all tags and collapse whitespace into a single line."""
    if not html:
        return ""
    parser = _TagStripper()
    try:
        parser.feed(html)
        parser.close()
    except (AssertionError, ValueError):
        return _SPACE_RUN_RE.sub(" ", _ZERO_WIDTH_RE.sub("", html)).strip()
    text = _ZERO_WIDTH_RE.sub("", parser.get_text())
    return _SPACE_RUN_RE.sub(" ", text).strip()


def clean_highlight(text: str | None) -> str:
    """Clean search highlight markup such as `<em class="Highlight">`."""
    return strip_tags(text)


def format_timestamp(value: Any) -> str | None:
    """Convert a Unix timestamp (or already-formatted string) to ISO-8601 UTC."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        if value <= 0:
            return None
        try:
            return datetime.fromtimestamp(float(value), UTC).isoformat(timespec="seconds")
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return format_timestamp(int(text))
    return text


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
    """Right-pad text to exact terminal display width."""
    pad = max(0, width - display_width(text))
    return text + (" " * pad)


def render_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
    *,
    max_widths: Sequence[int | None] | None = None,
) -> str:
    """Render a clean plain-text table suitable for terminals."""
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
        "  ".join(pad_display(row[i], widths[i]) for i in range(col_count))
        for row in processed_rows
    ]
    return "\n".join([header_line, sep_line, *body_lines])
