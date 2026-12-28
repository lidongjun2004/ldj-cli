"""Markdown rendering, safe file names and incremental note_id de-duplication."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.conftest import NOTE_ID_1, NOTE_ID_2, SYNTHETIC_IMAGE, USER_ID, make_detail
from xhs_cli.errors import InvalidArgumentError
from xhs_cli.markdown import (
    FRONT_MATTER_KEYS,
    existing_note_files,
    existing_note_ids,
    note_filename,
    render_front_matter,
    render_note_markdown,
    safe_filename,
    write_note,
    yaml_value,
)

BACKSLASH = chr(92)


def sample_note(**overrides: Any) -> dict[str, Any]:
    note = {
        "note_id": NOTE_ID_1,
        "title": "合成标题",
        "author": "alice_demo",
        "author_id": USER_ID,
        "url": f"https://www.xiaohongshu.com/explore/{NOTE_ID_1}",
        "date": "2026-01-01",
        "likes": "1.2万",
        "fetched_at": "2026-01-01T00:00:00+00:00",
        "desc": "第一段合成正文。",
        "tags": ["合成标签"],
        "images": [SYNTHETIC_IMAGE],
        "comments": [{"author": "bob_demo", "content": "合成评论", "likes": "12"}],
    }
    note.update(overrides)
    return note


def test_yaml_value_quotes_and_escapes() -> None:
    assert yaml_value(12) == "12"
    assert yaml_value(True) == "true"
    assert yaml_value(None) == '""'
    assert yaml_value('a"b') == '"a' + BACKSLASH + '"b"'
    assert yaml_value("a" + BACKSLASH + "b") == '"a' + BACKSLASH + BACKSLASH + 'b"'
    assert yaml_value("line1" + chr(10) + "line2") == '"line1 line2"'


def test_front_matter_key_order_and_values() -> None:
    text = render_front_matter(sample_note(title='合成"标题'))
    lines = text.splitlines()
    assert lines[0] == "---"
    assert lines[-1] == "---"
    keys = [line.split(":", 1)[0] for line in lines[1:-1]]
    assert keys == list(FRONT_MATTER_KEYS)
    assert f'note_id: "{NOTE_ID_1}"' in text
    assert 'title: "合成' + BACKSLASH + '"标题"' in text
    assert "likes: 12000" in text
    assert 'fetched_at: "2026-01-01T00:00:00+00:00"' in text


def test_front_matter_keeps_unparsable_likes_as_text() -> None:
    text = render_front_matter(sample_note(likes="赞"))
    assert 'likes: "赞"' in text


def test_front_matter_fills_fetched_at() -> None:
    note = sample_note()
    note.pop("fetched_at")
    text = render_front_matter(note)
    assert "fetched_at: " in text
    assert 'fetched_at: ""' not in text


def test_render_note_markdown_sections() -> None:
    text = render_note_markdown(sample_note())
    assert text.startswith("---")
    assert "# 合成标题" in text
    assert "第一段合成正文。" in text
    assert "## 标签" in text
    assert "- #合成标签" in text
    assert "## 图片" in text
    assert f"1. {SYNTHETIC_IMAGE}" in text
    assert "## 精选热评" in text
    assert "1. **bob_demo**（赞 12）：合成评论" in text
    assert text.endswith("\n")


def test_render_note_markdown_skips_empty_sections() -> None:
    text = render_note_markdown(
        sample_note(desc="", tags=[], images=[], comments=[], title="")
    )
    assert "## 标签" not in text
    assert "## 图片" not in text
    assert "## 精选热评" not in text
    assert f"# {NOTE_ID_1}" in text


def test_render_note_markdown_uses_detail_payload() -> None:
    text = render_note_markdown(make_detail(NOTE_ID_2, title="合成标题二"))
    assert "# 合成标题二" in text
    assert "合成评论二" in text


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("a/b", "a-b"),
        ("a" + BACKSLASH + "b", "a-b"),
        ("a:b*c?d", "a-b-c-d"),
        ("  spaced  name  ", "spaced-name"),
        ("..hidden..", "hidden"),
        ("-leading-", "leading"),
        ("", "untitled"),
        ("///", "untitled"),
        ("a" + chr(10) + "b", "a-b"),
    ],
)
def test_safe_filename(raw: str, expected: str) -> None:
    assert safe_filename(raw) == expected


def test_safe_filename_truncates() -> None:
    assert len(safe_filename("x" * 200, max_length=20)) == 20
    assert safe_filename("x" * 200, max_length=20) == "x" * 20


def test_note_filename() -> None:
    assert note_filename(sample_note()) == f"{NOTE_ID_1}-合成标题.md"
    assert note_filename(sample_note(title="")) == f"{NOTE_ID_1}.md"


def test_write_note_creates_file_and_dedupes_by_note_id(tmp_path: Path) -> None:
    out = tmp_path / "notes"
    first = write_note(out, sample_note())
    assert first.skipped is False
    assert first.path.exists()
    assert first.path.parent == out

    again = write_note(out, sample_note(title="改过的标题"))
    assert again.skipped is True
    assert again.path == first.path
    assert len(list(out.glob("*.md"))) == 1


def test_write_note_dedupes_via_front_matter_of_renamed_file(tmp_path: Path) -> None:
    out = tmp_path / "notes"
    out.mkdir()
    renamed = out / "manually-renamed.md"
    renamed.write_text(render_note_markdown(sample_note()), encoding="utf-8")
    assert existing_note_ids(out) == {NOTE_ID_1}
    result = write_note(out, sample_note(title="另一个标题"))
    assert result.skipped is True
    assert result.path == renamed
    assert len(list(out.glob("*.md"))) == 1


def test_existing_note_files_reads_filename_prefix(tmp_path: Path) -> None:
    out = tmp_path / "notes"
    out.mkdir()
    (out / f"{NOTE_ID_2}-slug.md").write_text("no front matter", encoding="utf-8")
    assert existing_note_files(out) == {NOTE_ID_2: out / f"{NOTE_ID_2}-slug.md"}
    assert existing_note_ids(tmp_path / "missing") == set()


def test_write_note_supports_author_subdir(tmp_path: Path) -> None:
    out = tmp_path / "notes"
    result = write_note(out, sample_note(), subdir="alice/demo")
    assert result.skipped is False
    assert result.path.parent == out / "alice-demo"
    again = write_note(out, sample_note(), subdir="alice/demo")
    assert again.skipped is True


def test_write_note_requires_note_id(tmp_path: Path) -> None:
    with pytest.raises(InvalidArgumentError):
        write_note(tmp_path, sample_note(note_id=""))
