"""Formatting helpers: masking, durations, counts, timestamps and tables."""

from __future__ import annotations

import re

from bili_cli.formatting import (
    display_width,
    format_count,
    format_duration,
    format_timestamp,
    mask_secret,
    pad_display,
    render_table,
    truncate_display,
)


def test_mask_secret_never_returns_the_full_value():
    assert mask_secret("") == ""
    assert mask_secret("abc") == "***"
    assert mask_secret("abcdefghij") == "abcd***ghij"
    assert "abcdefghij" not in mask_secret("abcdefghij")


def test_format_duration_handles_seconds_and_colon_strings():
    assert format_duration(2055) == "34:15"
    assert format_duration(3661) == "1:01:01"
    assert format_duration("2398:14") == "2398:14"
    assert format_duration("90") == "1:30"
    assert format_duration(None) == ""
    assert format_duration(-5) == "0:00"
    assert format_duration("abc") == "abc"


def test_format_count_uses_wan_and_yi():
    assert format_count(9999) == "9999"
    assert format_count(10000) == "1万"
    assert format_count(12345) == "1.2万"
    assert format_count(123456789) == "1.23亿"
    assert format_count(None) == ""


def test_format_timestamp():
    assert format_timestamp(0) == ""
    assert format_timestamp(None) == ""
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", format_timestamp(1700000000))


def test_display_width_counts_wide_characters():
    assert display_width("中文") == 4
    assert display_width("ab") == 2


def test_truncate_display_respects_width():
    assert truncate_display("中文中文", 5) == "中文…"
    assert truncate_display("abc", 10) == "abc"
    assert truncate_display("abc", 1) == "…"
    assert truncate_display("abc", 0) == ""


def test_pad_display_pads_to_exact_width():
    assert pad_display("中", 4) == "中  "
    assert display_width(pad_display("中", 4)) == 4


def test_render_table_has_header_separator_and_rows():
    table = render_table(["A", "BB"], [["1", "2"], ["3", "4"]])
    lines = table.splitlines()
    assert lines[0].startswith("A")
    assert set(lines[1]) <= {"-", " "}
    assert len(lines) == 4


def test_render_table_truncates_with_max_widths():
    table = render_table(["T"], [["中文中文中文"]], max_widths=[5])
    assert "…" in table
