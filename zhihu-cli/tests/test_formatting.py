"""HTML-to-text conversion, highlight cleaning, timestamps and tables."""

from __future__ import annotations

import pytest

from zhihu_cli.formatting import (
    clean_highlight,
    display_width,
    format_timestamp,
    html_to_text,
    pad_display,
    render_table,
    strip_tags,
    truncate_display,
)


def test_html_to_text_paragraphs_and_entities():
    assert html_to_text("<p>第一段</p><p>第二段</p>") == "第一段\n\n第二段"
    assert html_to_text("<p>a &amp; b &lt;c&gt;</p>") == "a & b <c>"


def test_html_to_text_headings_and_lists():
    html = "<h2>标题</h2><ul><li>甲</li><li>乙</li></ul><ol><li>一</li></ol>"
    assert html_to_text(html) == "## 标题\n\n- 甲\n- 乙\n\n1. 一"


def test_html_to_text_inline_markup():
    html = '<p>看 <strong>重点</strong> 和 <a href="https://example.com">链接</a></p>'
    assert html_to_text(html) == "看 **重点** 和 链接 (https://example.com)"


def test_html_to_text_code_block_and_image():
    assert html_to_text("<pre><code>print(1)</code></pre>") == "```\nprint(1)\n```"
    html = '<p>图<img src="https://pic.example/a.jpg" alt="示意图"></p>'
    assert html_to_text(html) == "图![示意图](https://pic.example/a.jpg)"


def test_html_to_text_skips_script_and_style():
    assert html_to_text("<div>正文<script>var x=1;</script><style>p{}</style></div>") == "正文"


def test_html_to_text_blockquote_keeps_marker():
    text = html_to_text("<blockquote><p>引用</p></blockquote>")
    assert text.startswith(">")
    assert "引用" in text


def test_html_to_text_empty_input():
    assert html_to_text(None) == ""
    assert html_to_text("") == ""


def test_clean_highlight_removes_em_tags():
    cleaned = clean_highlight('知乎<em class="Highlight">搜索</em>结果')
    assert "<em" not in cleaned
    assert "知乎" in cleaned
    assert "搜索" in cleaned
    assert "结果" in cleaned


def test_strip_tags_collapses_whitespace():
    assert strip_tags("<p>多  空格</p><p>换行</p>") == "多 空格 换行"
    assert strip_tags(None) == ""


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (1700000000, "2023-11-14T22:13:20+00:00"),
        ("1700000000", "2023-11-14T22:13:20+00:00"),
        (0, None),
        (None, None),
        (True, None),
        ("2026-01-01", "2026-01-01"),
        ("", None),
    ],
)
def test_format_timestamp(value, expected):
    assert format_timestamp(value) == expected


def test_display_width_counts_wide_characters():
    assert display_width("中文") == 4
    assert display_width("ab") == 2


def test_truncate_display_adds_ellipsis():
    assert truncate_display("中文测试abc", 7) == "中文测…"
    assert truncate_display("abc", 10) == "abc"


def test_pad_display_fills_to_width():
    assert pad_display("ab", 5) == "ab   "


def test_render_table_has_header_and_separator():
    table = render_table(["#", "标题"], [["1", "中文标题"], ["2", "abc"]], max_widths=[4, 10])
    lines = table.split("\n")
    assert len(lines) == 4
    assert lines[0].startswith("#")
    assert lines[1].startswith("-")
    assert "中文标题" in lines[2]
    assert "abc" in lines[3]
