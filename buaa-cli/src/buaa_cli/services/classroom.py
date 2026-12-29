"""BUAA Classroom livestream, replay, transcript and deduplicated PPT exporter.

Clean-room Python implementation aligned with the `classroom.msa.buaa.edu.cn`
and `yjapi.msa.buaa.edu.cn` 2026 protocol:
- CAS login via `yjapi.msa.buaa.edu.cn/casapi/index.php?...&tenant_code=21`
- JWT extracted from URL-decoded PHP-serialized `_token` cookie
- Corrected `sub_status` mapping (1=直播中, 2=未开始, 3/5=回放生成中, 4=已结束, 6/7=可看回放)
- Transcript export to clean Markdown
- PPT timeline download, adjacent near-duplicate slide filtering and `.pptx`
  export (optional `[ppt]` extra: Pillow + python-pptx; degrades gracefully when absent)
"""

from __future__ import annotations

import hashlib
import io
import re
import urllib.parse
from pathlib import Path
from typing import Any

from buaa_cli.errors import ApiError, InvalidArgumentError, OptionalDependencyError
from buaa_cli.transport import BuaaTransport

CLASSROOM_BASE = "https://classroom.msa.buaa.edu.cn"
YJAPI_BASE = "https://yjapi.msa.buaa.edu.cn"
CASAPI_LOGIN_URL = (
    f"{YJAPI_BASE}/casapi/index.php"
    "?forward=https%3A%2F%2Fclassroom.msa.buaa.edu.cn%2F"
    "&r=auth%2Flogin&tenant_code=21"
)
LIVE_SEARCH_URL = f"{CLASSROOM_BASE}/courseapi/v2/course-live/search-live-course-list"
YJAPI_SEARCH_URL = f"{YJAPI_BASE}/courseapi/v2/course-live/search-live-course-list"
SEARCHLIST_URL = f"{CLASSROOM_BASE}/pptnote/v1/searchlist"
PPT_TIMELINE_URL = f"{CLASSROOM_BASE}/pptnote/v1/schedule/search-ppt"
SUB_DETAIL_URL = f"{YJAPI_BASE}/courseapi/v2/course-live/get-live-detail"
TRANSCRIPT_URL = f"{CLASSROOM_BASE}/pptnote/v1/schedule/search-subtitle"

# Corrected BUAA classroom sub_status mapping (upstream labels are shifted)
SUB_STATUS_MAP: dict[int, str] = {
    1: "直播中",
    2: "未开始",
    3: "回放生成中",
    4: "已结束",
    5: "回放生成中",
    6: "可看回放",
    7: "可看回放",
}

_PHP_JWT_RE = re.compile(r'(eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+)')
_STREAM_URL_RE = re.compile(r'https?://[^\s"\'<>]+\.(?:m3u8|mp4)[^\s"\'<>]*', re.I)


def map_sub_status(raw_status: Any) -> str:
    """Translate raw classroom `sub_status` integer into its true playback state."""
    try:
        code = int(raw_status)
    except (TypeError, ValueError):
        return "未知"
    return SUB_STATUS_MAP.get(code, f"未知({code})")


def extract_jwt_from_token_cookie(raw_cookie_value: str) -> str:
    """Extract JWT token from URL-encoded PHP serialized `_token` cookie."""
    if not raw_cookie_value:
        return ""
    decoded = urllib.parse.unquote(raw_cookie_value)
    match = _PHP_JWT_RE.search(decoded)
    return match.group(1) if match else ""


def _activate_classroom(transport: BuaaTransport) -> str:
    """Establish classroom.msa/yjapi session via CAS and extract Bearer JWT."""
    token_raw = transport.get_cookie("_token", route="direct", domain_contains="msa.buaa.edu.cn")
    if not token_raw:
        token_raw = transport.get_cookie("_token", route="webvpn", domain_contains="msa.buaa.edu.cn")
    jwt = extract_jwt_from_token_cookie(token_raw or "")
    if jwt:
        return jwt

    transport.cas_activate(CASAPI_LOGIN_URL)
    token_raw = transport.get_cookie("_token", route="direct", domain_contains="msa.buaa.edu.cn")
    if not token_raw:
        token_raw = transport.get_cookie("_token", route="webvpn", domain_contains="msa.buaa.edu.cn")
    return extract_jwt_from_token_cookie(token_raw or "")


def _msa_headers(jwt: str) -> dict[str, str]:
    hdrs = {
        "Accept": "application/json, text/plain, */*",
        "Referer": f"{CLASSROOM_BASE}/",
        "Origin": CLASSROOM_BASE,
    }
    if jwt:
        hdrs["Authorization"] = f"Bearer {jwt}"
    return hdrs


def _normalize_session_row(row: dict[str, Any]) -> dict[str, Any]:
    raw_status = row.get("sub_status") if "sub_status" in row else row.get("status")
    return {
        "course_id": str(row.get("course_id") or row.get("id") or ""),
        "sub_id": str(row.get("sub_id") or row.get("schedule_id") or ""),
        "title": str(row.get("title") or row.get("course_title") or row.get("sub_title") or ""),
        "teacher": str(row.get("realname") or row.get("teacher_name") or ""),
        "room": str(row.get("room_name") or row.get("classroom") or ""),
        "start_time": str(row.get("start_time") or row.get("create_at") or ""),
        "sub_status_raw": raw_status,
        "status": map_sub_status(raw_status),
    }


def search_classroom(
    transport: BuaaTransport,
    *,
    title: str = "",
    teacher: str = "",
    course_code: str = "",
    date_str: str = "",
    page: int = 1,
    per_page: int = 20,
) -> dict[str, Any]:
    """Search classroom live/replay sessions and deduplicate across endpoints."""
    jwt = _activate_classroom(transport)
    headers = _msa_headers(jwt)

    merged: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _collect(url: str, params: dict[str, Any], *, timeout: float | None = None) -> None:
        resp = transport.request("GET", url, params=params, headers=headers, timeout=timeout)
        if resp.status != 200:
            return
        payload = resp.json()
        if not isinstance(payload, dict) or payload.get("code") not in (0, 200, None):
            return
        raw_list = payload.get("list") or payload.get("data") or []
        if isinstance(raw_list, dict):
            raw_list = raw_list.get("list") or []
        for entry in raw_list or []:
            if not isinstance(entry, dict):
                continue
            subs = entry.get("sub_data") or entry.get("sub_list")
            if isinstance(subs, list) and subs:
                for sub in subs:
                    if not isinstance(sub, dict):
                        continue
                    combined = {**entry, **sub}
                    norm = _normalize_session_row(combined)
                    key = f"{norm['course_id']}|{norm['sub_id']}"
                    if key not in seen:
                        seen.add(key)
                        merged.append(norm)
            else:
                norm = _normalize_session_row(entry)
                key = f"{norm['course_id']}|{norm['sub_id']}"
                if key not in seen:
                    seen.add(key)
                    merged.append(norm)

    base_params: dict[str, Any] = {
        "all": "1",
        "show_all": "1",
        "with_sub_data": "1",
        "with_room_data": "1",
        "page": page,
        "per_page": per_page,
    }
    if title:
        base_params["title"] = title
        base_params["like_title"] = "1"
    if teacher:
        base_params["realname"] = teacher
    if course_code:
        base_params["course_code"] = course_code
    if date_str:
        base_params["search_time"] = date_str

    first_err: Exception | None = None
    try:
        _collect(YJAPI_SEARCH_URL, base_params, timeout=min(transport.timeout, 8.0))
    except Exception as exc:
        first_err = exc
    if not merged:
        try:
            _collect(LIVE_SEARCH_URL, base_params, timeout=min(transport.timeout, 10.0))
        except Exception:
            if first_err is not None:
                raise first_err from None
            raise
    if not merged and (title or teacher or course_code):
        _collect(SEARCHLIST_URL, {"title": title, "realname": teacher, "course_code": course_code, "page": page, "per_page": per_page})

    return {
        "query": {"title": title, "teacher": teacher, "course_code": course_code, "date": date_str},
        "count": len(merged),
        "items": merged,
        "verification": "live-verified",
    }


def fetch_classroom_detail(
    transport: BuaaTransport,
    *,
    course_id: str,
    sub_id: str | None = None,
) -> dict[str, Any]:
    """Fetch all sessions (or one specific session) for a classroom course_id."""
    if not course_id.strip():
        raise InvalidArgumentError("course_id 不能为空。")
    jwt = _activate_classroom(transport)
    params: dict[str, Any] = {
        "all": "1",
        "show_all": "1",
        "show_delete": "2",
        "with_sub_data": "1",
        "with_room_data": "1",
        "course_id": course_id.strip(),
        "page": 1,
        "per_page": 100,
    }
    if sub_id:
        params["sub_id"] = sub_id.strip()
    resp = transport.request("GET", YJAPI_SEARCH_URL, params=params, headers=_msa_headers(jwt))
    payload = resp.json()
    raw_list = payload.get("list") if isinstance(payload, dict) else []
    sessions: list[dict[str, Any]] = []
    for entry in raw_list or []:
        if not isinstance(entry, dict):
            continue
        subs = entry.get("sub_data") or entry.get("sub_list") or [entry]
        for sub in subs:
            if not isinstance(sub, dict):
                continue
            item = _normalize_session_row({**entry, **sub})
            if sub_id and item["sub_id"] != sub_id.strip():
                continue
            sessions.append(item)
    return {
        "course_id": course_id.strip(),
        "count": len(sessions),
        "sessions": sessions,
        "verification": "live-verified",
    }


def fetch_classroom_stream(
    transport: BuaaTransport,
    *,
    course_id: str,
    sub_id: str,
) -> dict[str, Any]:
    """Extract live m3u8 and replay MP4 stream URLs for one classroom session."""
    jwt = _activate_classroom(transport)
    resp = transport.request(
        "GET",
        SUB_DETAIL_URL,
        params={"course_id": course_id, "sub_id": sub_id},
        headers=_msa_headers(jwt),
    )
    streams: list[str] = []
    if resp.status == 200:
        for match in _STREAM_URL_RE.findall(resp.text):
            if match not in streams:
                streams.append(match)
    return {
        "course_id": course_id,
        "sub_id": sub_id,
        "stream_count": len(streams),
        "m3u8_urls": [u for u in streams if ".m3u8" in u.lower()],
        "mp4_urls": [u for u in streams if ".mp4" in u.lower()],
        "all_streams": streams,
        "verification": "live-verified",
    }


def format_transcript_markdown(
    segments: list[dict[str, Any]],
    *,
    title: str = "课堂转写逐字稿",
    course_id: str = "",
    sub_id: str = "",
) -> str:
    """Format classroom subtitle/ASR segments into clean timestamped Markdown."""
    lines = [f"# {title}", ""]
    if course_id or sub_id:
        lines.append(f"- course_id: `{course_id}` | sub_id: `{sub_id}`")
        lines.append("")

    for seg in segments:
        ts = str(seg.get("time") or seg.get("start_time") or seg.get("bg") or "").strip()
        text = str(seg.get("text") or seg.get("content") or seg.get("onebest") or "").strip()
        if not text:
            continue
        if ts:
            lines.append(f"- **[{ts}]** {text}")
        else:
            lines.append(f"- {text}")
    return "\n".join(lines).strip() + "\n"


def fetch_classroom_transcript(
    transport: BuaaTransport,
    *,
    course_id: str,
    sub_id: str,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """Fetch classroom ASR transcript and optionally write Markdown file."""
    jwt = _activate_classroom(transport)
    resp = transport.request(
        "GET",
        TRANSCRIPT_URL,
        params={"course_id": course_id, "sub_id": sub_id},
        headers=_msa_headers(jwt),
    )
    if resp.status in (403, 404) or not resp.body.strip():
        return {
            "course_id": course_id,
            "sub_id": sub_id,
            "segment_count": 0,
            "markdown": "",
            "saved_to": None,
            "note": f"该课次暂无官方转写或当前无权访问（HTTP {resp.status}）。",
            "verification": "live-verified",
        }
    payload = resp.json()
    raw_list = payload.get("list") or payload.get("data") or [] if isinstance(payload, dict) else []
    segments = [s for s in raw_list if isinstance(s, dict)]
    md = format_transcript_markdown(segments, course_id=course_id, sub_id=sub_id)
    saved_to: str | None = None
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(md, encoding="utf-8")
        saved_to = str(output_path)
    return {
        "course_id": course_id,
        "sub_id": sub_id,
        "segment_count": len(segments),
        "markdown": md,
        "saved_to": saved_to,
        "verification": "live-verified",
    }


def deduplicate_slide_images(
    images: list[tuple[int, bytes]],
    *,
    max_changed_ratio: float = 0.004,
    pixel_delta: int = 24,
    max_mean_delta: float = 2.5,
) -> tuple[list[tuple[int, bytes]], list[int], str]:
    """Remove near-identical consecutive slide images.

    Uses Pillow pixel-difference comparison when Pillow is installed, and falls
    back cleanly to SHA-256 exact-duplicate removal when Pillow is absent.
    """
    if not images:
        return [], [], "empty"

    try:
        from PIL import Image, ImageChops, ImageOps, ImageStat  # type: ignore[import-not-found]

        use_pil = True
    except ImportError:
        use_pil = False

    if not use_pil:
        kept: list[tuple[int, bytes]] = []
        removed: list[int] = []
        prev_hash: str | None = None
        for idx, raw in images:
            h = hashlib.sha256(raw).hexdigest()
            if prev_hash is not None and h == prev_hash:
                removed.append(idx)
                continue
            kept.append((idx, raw))
            prev_hash = h
        return kept, removed, "sha256_fallback"

    resample = getattr(Image, "Resampling", Image).BILINEAR
    thumb_size = (480, 270)

    def _prep(raw: bytes) -> tuple[tuple[int, int], Any]:
        with Image.open(io.BytesIO(raw)) as im:
            im = ImageOps.exif_transpose(im)
            return im.size, im.convert("RGB").resize(thumb_size, resample)

    kept_pil: list[tuple[int, bytes]] = []
    removed_pil: list[int] = []
    prev_thumb: tuple[tuple[int, int], Any] | None = None
    for idx, raw in images:
        cur = _prep(raw)
        if prev_thumb is not None and prev_thumb[0] == cur[0]:
            diff = ImageChops.difference(prev_thumb[1], cur[1])
            ch = diff.split()
            strongest = ImageChops.lighter(ch[0], ImageChops.lighter(ch[1], ch[2]))
            changed = strongest.point(lambda v: 255 if v > pixel_delta else 0)
            changed_ratio = ImageStat.Stat(changed).mean[0] / 255.0
            mean_delta = sum(ImageStat.Stat(diff).mean) / 3.0
            if changed_ratio <= max_changed_ratio and mean_delta <= max_mean_delta:
                removed_pil.append(idx)
                continue
        kept_pil.append((idx, raw))
        prev_thumb = cur
    return kept_pil, removed_pil, "pillow_visual"


def export_slides_pptx(images: list[tuple[int, bytes]], output_path: Path) -> Path:
    """Pack slide images into a widescreen 16:9 `.pptx` deck (requires `[ppt]` extra)."""
    try:
        from pptx import Presentation  # type: ignore[import-not-found]
        from pptx.util import Inches  # type: ignore[import-not-found]
    except ImportError as exc:
        raise OptionalDependencyError(
            "导出 .pptx 需要可选依赖 python-pptx 与 Pillow。",
            hint='请安装扩展组：uv pip install "buaa-cli[ppt]"（或 uv sync --extra ppt）。',
        ) from exc

    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    blank_layout = prs.slide_layouts[6]

    for _idx, raw in images:
        slide = prs.slides.add_slide(blank_layout)
        slide.shapes.add_picture(io.BytesIO(raw), Inches(0), Inches(0), width=prs.slide_width, height=prs.slide_height)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(output_path))
    return output_path


def fetch_classroom_ppt(
    transport: BuaaTransport,
    *,
    course_id: str,
    sub_id: str,
    dedup: bool = False,
    output_dir: Path | None = None,
    export_pptx_path: Path | None = None,
) -> dict[str, Any]:
    """Fetch PPT timeline, optionally download slides, deduplicate and export `.pptx`."""
    jwt = _activate_classroom(transport)
    resp = transport.request(
        "GET",
        PPT_TIMELINE_URL,
        params={"course_id": course_id, "sub_id": sub_id},
        headers=_msa_headers(jwt),
    )
    if resp.status in (403, 404) or not resp.body.strip():
        return {
            "course_id": course_id,
            "sub_id": sub_id,
            "timeline_count": 0,
            "kept_count": 0,
            "removed_indices": [],
            "dedup_mode": "none",
            "saved_files": [],
            "pptx_path": None,
            "timeline": [],
            "warnings": [f"该课次暂无课堂 PPT 或当前无权访问（HTTP {resp.status}）。"],
            "verification": "live-verified",
        }
    payload = resp.json()
    raw_slides = payload.get("list") or payload.get("data") or [] if isinstance(payload, dict) else []
    timeline: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_slides or []):
        if not isinstance(entry, dict):
            continue
        content = entry.get("content")
        img_url = ""
        if isinstance(content, dict):
            img_url = str(content.get("pptimgurl") or content.get("url") or "")
        elif isinstance(content, str):
            m = re.search(r'https?://[^\s"\'<>]+', content)
            img_url = m.group(0) if m else ""
        if not img_url:
            img_url = str(entry.get("pptimgurl") or entry.get("img_url") or "")
        timeline.append(
            {
                "index": idx,
                "time": str(entry.get("create_time") or entry.get("time") or ""),
                "url": img_url,
            }
        )

    downloaded: list[tuple[int, bytes]] = []
    warnings: list[str] = []
    if output_dir is not None or export_pptx_path is not None or dedup:
        for item in timeline:
            if not item["url"]:
                continue
            img_resp = transport.request("GET", item["url"], route="direct")
            if img_resp.status == 200 and img_resp.body:
                downloaded.append((item["index"], img_resp.body))

    dedup_mode = "none"
    removed_indices: list[int] = []
    final_images = downloaded
    if dedup and downloaded:
        final_images, removed_indices, dedup_mode = deduplicate_slide_images(downloaded)
        if dedup_mode == "sha256_fallback":
            warnings.append('未安装 Pillow，已降级为精确哈希去重；安装 `uv pip install "buaa-cli[ppt]"` 可启用视觉相似度去重。')

    saved_files: list[str] = []
    if output_dir is not None and final_images:
        output_dir.mkdir(parents=True, exist_ok=True)
        for order, (orig_idx, raw) in enumerate(final_images, start=1):
            p = output_dir / f"slide_{order:03d}_idx{orig_idx:03d}.jpg"
            p.write_bytes(raw)
            saved_files.append(str(p))

    pptx_saved: str | None = None
    if export_pptx_path is not None:
        if not final_images:
            raise ApiError("没有可导出的 PPT 图片。")
        pptx_saved = str(export_slides_pptx(final_images, export_pptx_path))

    return {
        "course_id": course_id,
        "sub_id": sub_id,
        "timeline_count": len(timeline),
        "downloaded_count": len(downloaded),
        "kept_count": len(final_images) if downloaded else len(timeline),
        "removed_indices": removed_indices,
        "dedup_mode": dedup_mode,
        "saved_files": saved_files,
        "pptx_path": pptx_saved,
        "warnings": warnings,
        "timeline": timeline,
        "verification": "live-verified",
    }
