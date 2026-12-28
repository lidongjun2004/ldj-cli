"""Offline video-to-text transcription using local ffmpeg and whisper.cpp.

Standard library only. All downloaded media and extracted WAV tracks live inside
a temporary directory that is always removed on exit. Missing binaries or models
degrade cleanly with installation hints instead of crashing the command.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from xhs_cli.config import (
    DEFAULT_WHISPER_LANG,
    ENV_FFMPEG_BIN,
    ENV_WHISPER_BIN,
    ENV_WHISPER_LANG,
    ENV_WHISPER_MODEL,
)

FFMPEG_BIN_CANDIDATES: tuple[str, ...] = (
    "ffmpeg",
    "/opt/homebrew/bin/ffmpeg",
    "/usr/local/bin/ffmpeg",
    "/usr/bin/ffmpeg",
)

WHISPER_BIN_CANDIDATES: tuple[str, ...] = (
    "whisper-cli",
    "whisper-cpp",
    "whisper",
    "/opt/homebrew/bin/whisper-cli",
    "/usr/local/bin/whisper-cli",
    "/opt/homebrew/bin/whisper-cpp",
    "/usr/local/bin/whisper-cpp",
)

MODEL_SEARCH_DIRS: tuple[Path, ...] = (
    Path("~/.config/xhs-cli/models"),
    Path("~/.local/share/xhs-cli/models"),
    Path("~/.local/share/whisper.cpp/models"),
    Path("~/.local/share/wechat-cli/models"),
    Path("~/.local/share/wechat-mcp/models"),
    Path("~/.cache/whisper"),
    Path("/opt/homebrew/share/whisper.cpp"),
    Path("/usr/local/share/whisper.cpp"),
)

PREFERRED_MODEL_NAMES: tuple[str, ...] = (
    "ggml-base.bin",
    "ggml-small.bin",
    "ggml-medium.bin",
    "ggml-large-v3-turbo.bin",
    "ggml-large-v3.bin",
    "ggml-tiny.bin",
)

STREAM_CODEC_ORDER: tuple[str, ...] = ("h264", "h265", "av1", "h266")

DOWNLOAD_CHUNK_BYTES = 64 * 1024
DEFAULT_DOWNLOAD_TIMEOUT = 60.0
DEFAULT_MAX_VIDEO_BYTES = 512 * 1024 * 1024
DEFAULT_FFMPEG_TIMEOUT = 120.0
DEFAULT_WHISPER_TIMEOUT = 300.0

MEDIA_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class TranscribeError(RuntimeError):
    """Raised when downloading, audio extraction or offline transcription fails."""


@dataclass(frozen=True)
class TranscribeEnvironment:
    """Detected local offline transcription dependencies."""

    ffmpeg_bin: Path | None
    whisper_bin: Path | None
    whisper_model: Path | None
    language: str = DEFAULT_WHISPER_LANG

    @property
    def ready(self) -> bool:
        return bool(self.ffmpeg_bin and self.whisper_bin and self.whisper_model)

    def missing_components(self) -> list[str]:
        missing: list[str] = []
        if not self.ffmpeg_bin:
            missing.append("ffmpeg")
        if not self.whisper_bin:
            missing.append("whisper.cpp")
        if not self.whisper_model:
            missing.append("whisper_model")
        return missing

    def install_hint(self) -> str:
        missing = self.missing_components()
        if not missing:
            return ""
        parts: list[str] = []
        if "ffmpeg" in missing:
            parts.append(
                "安装 ffmpeg（如 `brew install ffmpeg`），或设置 XHS_CLI_FFMPEG_BIN / "
                "`xhs-cli config set --ffmpeg-bin PATH`"
            )
        if "whisper.cpp" in missing:
            parts.append(
                "安装 whisper.cpp（如 `brew install whisper-cpp`），或设置 XHS_CLI_WHISPER_BIN / "
                "`xhs-cli config set --whisper-bin PATH`"
            )
        if "whisper_model" in missing:
            parts.append(
                "下载 ggml 模型（如 ggml-base.bin）到 ~/.local/share/xhs-cli/models/，"
                "或设置 XHS_CLI_WHISPER_MODEL / `xhs-cli config set --whisper-model PATH`"
            )
        return "；".join(parts) + "。"

    def to_dict(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "ffmpeg": str(self.ffmpeg_bin) if self.ffmpeg_bin else None,
            "whisper": str(self.whisper_bin) if self.whisper_bin else None,
            "model": str(self.whisper_model) if self.whisper_model else None,
            "language": self.language,
            "missing": self.missing_components(),
            "hint": self.install_hint(),
        }


# ------------------------------------------------------------------ discovery


def _find_executable(candidates: list[str]) -> Path | None:
    for raw in candidates:
        candidate = (raw or "").strip()
        if not candidate:
            continue
        expanded = Path(candidate).expanduser()
        if expanded.is_file() and os.access(expanded, os.X_OK):
            return expanded
        found = shutil.which(candidate)
        if found:
            resolved = Path(found)
            if resolved.is_file() and os.access(resolved, os.X_OK):
                return resolved
    return None


def discover_ffmpeg_bin(
    explicit: str | None = None, *, configured: str = ""
) -> Path | None:
    """Locate ffmpeg: explicit -> XHS_CLI_FFMPEG_BIN -> config.json -> PATH/standard dirs."""
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    env_val = os.environ.get(ENV_FFMPEG_BIN, "").strip()
    if env_val:
        candidates.append(env_val)
    if configured:
        candidates.append(configured)
    candidates.extend(FFMPEG_BIN_CANDIDATES)
    return _find_executable(candidates)


def discover_whisper_bin(
    explicit: str | None = None, *, configured: str = ""
) -> Path | None:
    """Locate whisper.cpp CLI: explicit -> XHS_CLI_WHISPER_BIN -> config.json -> PATH/dirs."""
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    env_val = os.environ.get(ENV_WHISPER_BIN, "").strip()
    if env_val:
        candidates.append(env_val)
    if configured:
        candidates.append(configured)
    candidates.extend(WHISPER_BIN_CANDIDATES)
    return _find_executable(candidates)


def _is_usable_model(path: Path) -> bool:
    if not path.is_file():
        return False
    lowered = path.name.lower()
    if "for-tests" in lowered:
        return False
    return True


def discover_whisper_model(
    explicit: str | None = None,
    *,
    configured: str = "",
    search_dirs: tuple[Path, ...] = MODEL_SEARCH_DIRS,
) -> Path | None:
    """Locate a local ggml whisper model: explicit -> env -> config -> standard dirs."""
    for raw in (explicit, os.environ.get(ENV_WHISPER_MODEL, ""), configured):
        text = (raw or "").strip()
        if not text:
            continue
        path = Path(text).expanduser()
        if path.is_file():
            return path

    for base_dir in search_dirs:
        expanded = base_dir.expanduser()
        if not expanded.is_dir():
            continue
        for name in PREFERRED_MODEL_NAMES:
            candidate = expanded / name
            if _is_usable_model(candidate):
                return candidate
        for candidate in sorted(expanded.glob("ggml-*.bin")):
            if _is_usable_model(candidate):
                return candidate
    return None


def resolve_whisper_lang(explicit: str | None = None, configured: str = "") -> str:
    """Resolve whisper language: CLI flag, XHS_CLI_WHISPER_LANG, config, then 'zh'."""
    for raw in (explicit, os.environ.get(ENV_WHISPER_LANG, ""), configured):
        text = (raw or "").strip()
        if text:
            return text
    return DEFAULT_WHISPER_LANG


def detect_transcribe_env(
    *,
    ffmpeg_bin: str | None = None,
    whisper_bin: str | None = None,
    whisper_model: str | None = None,
    configured_ffmpeg: str = "",
    configured_whisper: str = "",
    configured_model: str = "",
    language: str | None = None,
    configured_lang: str = "",
) -> TranscribeEnvironment:
    """Probe local ffmpeg, whisper.cpp executable and ggml model without network I/O."""
    return TranscribeEnvironment(
        ffmpeg_bin=discover_ffmpeg_bin(ffmpeg_bin, configured=configured_ffmpeg),
        whisper_bin=discover_whisper_bin(whisper_bin, configured=configured_whisper),
        whisper_model=discover_whisper_model(whisper_model, configured=configured_model),
        language=resolve_whisper_lang(language, configured_lang),
    )


# -------------------------------------------------------------- video metadata


def normalize_media_url(url: str) -> str:
    """Normalize a downloadable HTTP(S) media URL; reject blob:/data:/empty strings."""
    raw = (url or "").strip()
    if not raw:
        return ""
    if raw.startswith("//"):
        raw = f"https:{raw}"
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    return raw


def extract_stream_urls(stream: Any) -> list[str]:
    """Extract ordered, deduplicated HTTP(S) stream URLs from video.media.stream."""
    if not isinstance(stream, dict):
        return []
    urls: list[str] = []
    seen: set[str] = set()

    def add(candidate: Any) -> None:
        if not isinstance(candidate, str):
            return
        normalized = normalize_media_url(candidate)
        if normalized and normalized not in seen:
            seen.add(normalized)
            urls.append(normalized)

    codec_keys = list(STREAM_CODEC_ORDER) + [
        key for key in stream if key not in STREAM_CODEC_ORDER
    ]
    for codec in codec_keys:
        entries = stream.get(codec)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            add(entry.get("masterUrl") or entry.get("master_url") or entry.get("url"))
            backups = entry.get("backupUrls") or entry.get("backup_urls")
            if isinstance(backups, list):
                for item in backups:
                    add(item)
    return urls


def normalize_video_meta(raw: dict[str, Any]) -> dict[str, Any]:
    """Derive canonical note_type ('video' / 'normal') and downloadable video_url."""
    urls: list[str] = []
    seen: set[str] = set()

    def add(candidate: Any) -> None:
        if not isinstance(candidate, str):
            return
        normalized = normalize_media_url(candidate)
        if normalized and normalized not in seen:
            seen.add(normalized)
            urls.append(normalized)

    video_obj = raw.get("video")
    if isinstance(video_obj, dict):
        media = video_obj.get("media")
        if isinstance(media, dict):
            for item in extract_stream_urls(media.get("stream")):
                add(item)
        for item in extract_stream_urls(video_obj.get("stream")):
            add(item)

    add(raw.get("video_url"))
    raw_urls = raw.get("video_urls")
    if isinstance(raw_urls, list):
        for item in raw_urls:
            add(item)

    raw_type = str(raw.get("note_type") or raw.get("type") or "").strip().lower()
    has_video_hint = (
        raw_type == "video"
        or bool(urls)
        or bool(raw.get("has_video"))
        or isinstance(video_obj, dict)
    )
    note_type = "video" if has_video_hint else ("normal" if raw_type else "")

    duration: int | None = None
    raw_duration = raw.get("video_duration")
    if raw_duration is None and isinstance(video_obj, dict):
        capa = video_obj.get("capa")
        if isinstance(capa, dict):
            raw_duration = capa.get("duration")
        if raw_duration is None:
            media = video_obj.get("media")
            if isinstance(media, dict) and isinstance(media.get("video"), dict):
                raw_duration = media["video"].get("duration")
    if raw_duration not in (None, ""):
        try:
            parsed_duration = int(float(raw_duration))
            if parsed_duration >= 0:
                duration = parsed_duration
        except (TypeError, ValueError):
            duration = None

    return {
        "note_type": note_type,
        "video_url": urls[0] if urls else "",
        "video_urls": urls,
        "video_duration": duration,
    }


# --------------------------------------------------------------- transcription


def download_video_to_file(
    url: str,
    dest: Path,
    *,
    timeout: float = DEFAULT_DOWNLOAD_TIMEOUT,
    max_bytes: int = DEFAULT_MAX_VIDEO_BYTES,
) -> Path:
    """Stream-download an HTTP(S) video into dest with a strict size cap."""
    clean_url = normalize_media_url(url)
    if not clean_url:
        raise TranscribeError(f"视频直链无效或不受支持：{url!r}")

    request = urllib.request.Request(
        clean_url,
        headers={
            "User-Agent": MEDIA_USER_AGENT,
            "Referer": "https://www.xiaohongshu.com/",
        },
        method="GET",
    )
    total = 0
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            with dest.open("wb") as handle:
                while True:
                    chunk = response.read(DOWNLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise TranscribeError(
                            f"视频体积超过安全上限（{max_bytes // (1024 * 1024)} MiB），已中止下载。"
                        )
                    handle.write(chunk)
    except TranscribeError:
        dest.unlink(missing_ok=True)
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        dest.unlink(missing_ok=True)
        raise TranscribeError(f"视频下载失败：{exc}") from exc

    if total == 0:
        dest.unlink(missing_ok=True)
        raise TranscribeError("下载到的视频文件为空。")
    return dest


def extract_audio_to_wav(
    input_path: Path,
    wav_path: Path,
    *,
    ffmpeg_bin: Path,
    timeout: float = DEFAULT_FFMPEG_TIMEOUT,
) -> Path:
    """Extract a 16kHz mono 16-bit PCM WAV track from a video/audio file via ffmpeg."""
    cmd = [
        str(ffmpeg_bin),
        "-y",
        "-i",
        str(input_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        str(wav_path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except OSError as exc:
        raise TranscribeError(f"无法执行 ffmpeg（{ffmpeg_bin}）：{exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise TranscribeError(f"ffmpeg 抽取音轨超时（>{int(timeout)}s）。") from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise TranscribeError(f"ffmpeg 抽取音轨失败（退出码 {proc.returncode}）：{detail[:300]}")
    if not wav_path.is_file() or wav_path.stat().st_size == 0:
        raise TranscribeError("ffmpeg 未生成有效的 WAV 音频文件。")
    return wav_path


def clean_transcript_text(raw: str) -> str:
    """Normalize whisper.cpp stdout into clean readable transcript text."""
    lines: list[str] = []
    for line in (raw or "").splitlines():
        stripped = " ".join(line.split())
        if stripped:
            lines.append(stripped)
    return "\n".join(lines).strip()


def transcribe_wav(
    wav_path: Path,
    *,
    whisper_bin: Path,
    model_path: Path,
    language: str = DEFAULT_WHISPER_LANG,
    timeout: float = DEFAULT_WHISPER_TIMEOUT,
) -> str:
    """Run local whisper.cpp against a 16kHz mono WAV file and return clean transcript."""
    cmd = [
        str(whisper_bin),
        "-m",
        str(model_path),
        "-f",
        str(wav_path),
        "-l",
        language,
        "-nt",
        "-np",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except OSError as exc:
        raise TranscribeError(f"无法执行 whisper.cpp（{whisper_bin}）：{exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise TranscribeError(f"whisper.cpp 离线转写超时（>{int(timeout)}s）。") from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise TranscribeError(f"whisper.cpp 转写失败（退出码 {proc.returncode}）：{detail[:300]}")
    return clean_transcript_text(proc.stdout)


def transcribe_media_file(
    media_path: Path,
    env: TranscribeEnvironment,
    *,
    ffmpeg_timeout: float = DEFAULT_FFMPEG_TIMEOUT,
    whisper_timeout: float = DEFAULT_WHISPER_TIMEOUT,
) -> str:
    """Extract 16kHz mono WAV from a local video/audio file and transcribe offline."""
    if not env.ready or env.ffmpeg_bin is None or env.whisper_bin is None or env.whisper_model is None:
        raise TranscribeError(f"离线转写环境未就绪：{env.install_hint()}")

    with tempfile.TemporaryDirectory(prefix="xhs-cli-transcribe-") as tmpdir:
        wav_path = Path(tmpdir) / "audio.wav"
        extract_audio_to_wav(
            media_path,
            wav_path,
            ffmpeg_bin=env.ffmpeg_bin,
            timeout=ffmpeg_timeout,
        )
        return transcribe_wav(
            wav_path,
            whisper_bin=env.whisper_bin,
            model_path=env.whisper_model,
            language=env.language,
            timeout=whisper_timeout,
        )


def transcribe_video_url(
    video_url: str,
    env: TranscribeEnvironment,
    *,
    download_timeout: float = DEFAULT_DOWNLOAD_TIMEOUT,
    ffmpeg_timeout: float = DEFAULT_FFMPEG_TIMEOUT,
    whisper_timeout: float = DEFAULT_WHISPER_TIMEOUT,
) -> str:
    """Download video to a temporary directory, extract 16kHz mono WAV, transcribe and clean up."""
    if not env.ready or env.ffmpeg_bin is None or env.whisper_bin is None or env.whisper_model is None:
        raise TranscribeError(f"离线转写环境未就绪：{env.install_hint()}")

    with tempfile.TemporaryDirectory(prefix="xhs-cli-transcribe-") as tmpdir:
        tmp = Path(tmpdir)
        video_path = tmp / "video.mp4"
        wav_path = tmp / "audio.wav"
        download_video_to_file(video_url, video_path, timeout=download_timeout)
        extract_audio_to_wav(
            video_path,
            wav_path,
            ffmpeg_bin=env.ffmpeg_bin,
            timeout=ffmpeg_timeout,
        )
        return transcribe_wav(
            wav_path,
            whisper_bin=env.whisper_bin,
            model_path=env.whisper_model,
            language=env.language,
            timeout=whisper_timeout,
        )


def is_video_note(note: dict[str, Any]) -> bool:
    """True when a note record represents a video post."""
    return str(note.get("note_type") or "").strip().lower() == "video" or bool(
        normalize_media_url(str(note.get("video_url") or ""))
    )


def transcribe_note(
    note: dict[str, Any],
    env: TranscribeEnvironment,
) -> tuple[dict[str, Any], str | None]:
    """Attach offline transcript to a video note, degrading gracefully with a warning.

    Non-video notes are returned unchanged with no warning.
    """
    if not is_video_note(note):
        return note, None

    note_id = str(note.get("note_id") or "").strip() or "未知笔记"
    if not env.ready:
        return note, f"跳过视频笔记 {note_id} 转写（环境未就绪）：{env.install_hint()}"

    candidates: list[str] = []
    primary = normalize_media_url(str(note.get("video_url") or ""))
    if primary:
        candidates.append(primary)
    for raw in note.get("video_urls") or []:
        normalized = normalize_media_url(str(raw or ""))
        if normalized and normalized not in candidates:
            candidates.append(normalized)

    if not candidates:
        return (
            note,
            f"跳过视频笔记 {note_id} 转写：未能从页面提取可下载的 HTTP(S) 视频直链。",
        )

    last_error: TranscribeError | None = None
    for candidate in candidates:
        try:
            transcript = transcribe_video_url(candidate, env)
        except TranscribeError as exc:
            last_error = exc
            continue
        updated = dict(note)
        updated["transcript"] = transcript
        return updated, None

    return note, f"视频笔记 {note_id} 离线转写失败（已降级保留其余内容）：{last_error}"
