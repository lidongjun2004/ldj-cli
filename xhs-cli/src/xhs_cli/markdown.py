"""Markdown rendering, safe file names and incremental note_id de-duplication."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from xhs_cli.config import atomic_write_text
from xhs_cli.errors import InvalidArgumentError
from xhs_cli.formatting import now_iso, parse_count_text

FRONT_MATTER_KEYS = (
    "note_id",
    "title",
    "author",
    "author_id",
    "url",
    "date",
    "likes",
    "fetched_at",
)

NOTE_ID_RE = re.compile(r"^[0-9a-f]{24}$")
_UNSAFE_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_WHITESPACE = re.compile(r"\s+")
_DASHES = re.compile(r"-{2,}")
_NOTE_ID_IN_FRONTMATTER = re.compile(r'^note_id:\s*"?([0-9a-f]{24})"?\s*$', re.MULTILINE)
_FRONTMATTER_SCAN_BYTES = 4096


def yaml_value(value: Any) -> str:
    """Render one scalar as YAML: ints bare, everything else double-quoted."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    text = str(value if value is not None else "")
    escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
    return f'"{escaped}"'


def render_front_matter(note: dict[str, Any]) -> str:
    """YAML front matter with the fixed key order used by every exported note."""
    likes = parse_count_text(note.get("likes"))
    values: dict[str, Any] = {
        "note_id": note.get("note_id") or "",
        "title": note.get("title") or "",
        "author": note.get("author") or "",
        "author_id": note.get("author_id") or "",
        "url": note.get("url") or "",
        "date": note.get("date") or "",
        "likes": likes if likes is not None else (note.get("likes") or ""),
        "fetched_at": note.get("fetched_at") or now_iso(),
    }
    lines = ["---"]
    for key in FRONT_MATTER_KEYS:
        lines.append(f"{key}: {yaml_value(values[key])}")
    lines.append("---")
    return "\n".join(lines)


def render_note_markdown(note: dict[str, Any]) -> str:
    """Clean Markdown for one note: front matter, body, tags, images, top comments."""
    title = str(note.get("title") or "").strip() or str(note.get("note_id") or "未命名笔记")
    parts: list[str] = [render_front_matter(note), "", f"# {title}", ""]

    desc = str(note.get("desc") or "").strip()
    if desc:
        parts.extend([desc, ""])

    transcript = str(note.get("transcript") or "").strip()
    if transcript:
        parts.extend(["## 视频口播逐字稿", "", transcript, ""])

    tags = [str(tag).strip() for tag in (note.get("tags") or []) if str(tag).strip()]
    if tags:
        parts.append("## 标签")
        parts.extend(f"- #{tag.lstrip('#')}" for tag in tags)
        parts.append("")

    images = [str(url).strip() for url in (note.get("images") or []) if str(url).strip()]
    if images:
        parts.append("## 图片")
        parts.extend(f"{index}. {url}" for index, url in enumerate(images, 1))
        parts.append("")

    comments = [item for item in (note.get("comments") or []) if isinstance(item, dict)]
    if comments:
        parts.append("## 精选热评")
        for index, comment in enumerate(comments, 1):
            author = str(comment.get("author") or "").strip() or "匿名"
            likes = str(comment.get("likes") or "").strip()
            suffix = f"（赞 {likes}）" if likes else ""
            content = " ".join(str(comment.get("content") or "").split())
            parts.append(f"{index}. **{author}**{suffix}：{content}")
        parts.append("")

    return "\n".join(parts).rstrip() + "\n"


def safe_filename(text: str, *, max_length: int = 60, fallback: str = "untitled") -> str:
    """Filesystem-safe slug: no separators, control characters or leading dots."""
    cleaned = _UNSAFE_CHARS.sub(" ", str(text or ""))
    cleaned = _WHITESPACE.sub("-", cleaned)
    cleaned = _DASHES.sub("-", cleaned).strip(" .-_")
    if not cleaned:
        return fallback
    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length].rstrip(" .-_")
    return cleaned or fallback


def note_filename(note: dict[str, Any]) -> str:
    """<note_id>-<slug>.md (or <note_id>.md when the title yields no slug)."""
    note_id = str(note.get("note_id") or "").strip()
    slug = safe_filename(str(note.get("title") or ""), fallback="")
    return f"{note_id}-{slug}.md" if slug else f"{note_id}.md"


def existing_note_files(directory: Path) -> dict[str, Path]:
    """Map note_id -> existing Markdown file, read from file names and front matter."""
    found: dict[str, Path] = {}
    if not directory.is_dir():
        return found
    for path in sorted(directory.glob("*.md")):
        ids: set[str] = set()
        head = path.stem.split("-", 1)[0]
        if NOTE_ID_RE.match(head):
            ids.add(head)
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                chunk = handle.read(_FRONTMATTER_SCAN_BYTES)
        except OSError:
            chunk = ""
        ids.update(match.group(1) for match in _NOTE_ID_IN_FRONTMATTER.finditer(chunk))
        for note_id in ids:
            found.setdefault(note_id, path)
    return found


def existing_note_ids(directory: Path) -> set[str]:
    """Note ids already present in a directory."""
    return set(existing_note_files(directory))


@dataclass(frozen=True)
class WriteResult:
    """Outcome of one note export."""

    path: Path
    note_id: str
    skipped: bool


def write_note(directory: Path, note: dict[str, Any], *, subdir: str | None = None) -> WriteResult:
    """Write one note as Markdown, skipping a note_id that is already on disk."""
    note_id = str(note.get("note_id") or "").strip()
    if not note_id:
        raise InvalidArgumentError("笔记缺少 note_id，无法落盘。")
    target_dir = directory / safe_filename(subdir) if subdir else directory
    existing = existing_note_files(target_dir)
    if note_id in existing:
        return WriteResult(path=existing[note_id], note_id=note_id, skipped=True)
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / note_filename(note)
    atomic_write_text(path, render_note_markdown(note))
    return WriteResult(path=path, note_id=note_id, skipped=False)
