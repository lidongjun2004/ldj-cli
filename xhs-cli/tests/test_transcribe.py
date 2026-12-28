"""Offline video transcription tests: metadata parsing, discovery, mocks, cleanup and CLI."""

from __future__ import annotations

import http.server
import json
import os
import socketserver
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import NOTE_ID_1, NOTE_ID_2, USER_ID, make_card, make_detail, make_profile
from xhs_cli import cli, transcribe
from xhs_cli.markdown import render_note_markdown
from xhs_cli.scraper import JS_NOTE_DETAIL, merge_detail, normalize_card
from xhs_cli.transcribe import (
    TranscribeEnvironment,
    TranscribeError,
    clean_transcript_text,
    detect_transcribe_env,
    discover_ffmpeg_bin,
    discover_whisper_bin,
    discover_whisper_model,
    download_video_to_file,
    extract_audio_to_wav,
    extract_stream_urls,
    is_video_note,
    normalize_media_url,
    normalize_video_meta,
    resolve_whisper_lang,
    transcribe_note,
    transcribe_video_url,
    transcribe_wav,
)


def _make_executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(path, 0o755)
    return path


def _make_model(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"GGML_SYNTHETIC_MODEL")
    return path


def _video_detail(
    note_id: str = NOTE_ID_1,
    *,
    title: str = "合成口播视频",
    video_url: str = "https://example.invalid/video/demo.mp4",
    backup_url: str = "",
) -> dict[str, Any]:
    detail = make_detail(note_id, title=title)
    detail["note_type"] = "video"
    detail["video_url"] = video_url
    urls = [video_url] if video_url else []
    if backup_url:
        urls.append(backup_url)
    detail["video_urls"] = urls
    detail["video_duration"] = 42
    return detail


def _ok_data(out: str, command: str) -> dict[str, Any]:
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["command"] == command
    return payload["data"]


class _MediaHTTPServer:
    """Loopback HTTP server serving synthetic media bytes for download tests."""

    def __init__(self, routes: dict[str, tuple[int, bytes]]) -> None:
        self.routes = routes
        self._server: socketserver.TCPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> _MediaHTTPServer:
        routes = self.routes

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                status, body = routes.get(self.path, (404, b"not found"))
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        class Server(socketserver.TCPServer):
            allow_reuse_address = True

        self._server = Server(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)


# --------------------------------------------------------------- metadata parsing


def test_normalize_media_url_filters_non_http() -> None:
    assert normalize_media_url("//cdn.example.invalid/v.mp4") == "https://cdn.example.invalid/v.mp4"
    assert normalize_media_url("https://cdn.example.invalid/v.mp4") == "https://cdn.example.invalid/v.mp4"
    assert normalize_media_url("http://cdn.example.invalid/v.mp4") == "http://cdn.example.invalid/v.mp4"
    assert normalize_media_url("blob:https://www.xiaohongshu.com/abc") == ""
    assert normalize_media_url("data:video/mp4;base64,AAAA") == ""
    assert normalize_media_url("file:///tmp/a.mp4") == ""
    assert normalize_media_url("") == ""


def test_extract_stream_urls_orders_codecs_and_deduplicates() -> None:
    stream = {
        "h265": [
            {
                "masterUrl": "https://example.invalid/h265.mp4",
                "backupUrls": ["//example.invalid/h265-bak.mp4"],
            }
        ],
        "h264": [
            {
                "masterUrl": "https://example.invalid/h264-main.mp4",
                "backupUrls": [
                    "https://example.invalid/h264-main.mp4",
                    "https://example.invalid/h264-bak.mp4",
                    "blob:https://example.invalid/ignored",
                ],
            }
        ],
    }
    assert extract_stream_urls(stream) == [
        "https://example.invalid/h264-main.mp4",
        "https://example.invalid/h264-bak.mp4",
        "https://example.invalid/h265.mp4",
        "https://example.invalid/h265-bak.mp4",
    ]


def test_normalize_video_meta_and_merge_detail() -> None:
    raw = {
        "note_id": NOTE_ID_1,
        "title": "合成视频",
        "type": "video",
        "video": {
            "capa": {"duration": 95},
            "media": {
                "stream": {
                    "h264": [{"masterUrl": "https://example.invalid/stream.mp4"}]
                }
            },
        },
    }
    meta = normalize_video_meta(raw)
    assert meta["note_type"] == "video"
    assert meta["video_url"] == "https://example.invalid/stream.mp4"
    assert meta["video_duration"] == 95

    merged = merge_detail(normalize_card(make_card(NOTE_ID_1)), raw)
    assert merged["note_type"] == "video"
    assert merged["video_url"] == "https://example.invalid/stream.mp4"
    assert merged["video_duration"] == 95
    assert merged["transcript"] == ""
    assert is_video_note(merged) is True

    normal = merge_detail(normalize_card(make_card(NOTE_ID_2)), make_detail(NOTE_ID_2))
    assert normal["note_type"] == "normal"
    assert normal["video_url"] == ""
    assert is_video_note(normal) is False


def test_js_note_detail_reads_stream_and_video_dom_readonly() -> None:
    assert "__INITIAL_STATE__" in JS_NOTE_DETAIL
    assert "querySelectorAll(\"video\")" in JS_NOTE_DETAIL
    assert "video_url" in JS_NOTE_DETAIL
    assert "note_type" in JS_NOTE_DETAIL


# --------------------------------------------------------------- env discovery


def test_discovery_precedence_env_over_config_over_auto(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_ffmpeg = _make_executable(tmp_path / "env" / "ffmpeg")
    cfg_ffmpeg = _make_executable(tmp_path / "cfg" / "ffmpeg")
    env_whisper = _make_executable(tmp_path / "env" / "whisper-cli")
    cfg_whisper = _make_executable(tmp_path / "cfg" / "whisper-cli")
    env_model = _make_model(tmp_path / "env" / "ggml-small.bin")
    cfg_model = _make_model(tmp_path / "cfg" / "ggml-base.bin")

    assert discover_ffmpeg_bin(configured=str(cfg_ffmpeg)) == cfg_ffmpeg
    assert discover_whisper_bin(configured=str(cfg_whisper)) == cfg_whisper
    assert discover_whisper_model(configured=str(cfg_model), search_dirs=()) == cfg_model

    monkeypatch.setenv("XHS_CLI_FFMPEG_BIN", str(env_ffmpeg))
    monkeypatch.setenv("XHS_CLI_WHISPER_BIN", str(env_whisper))
    monkeypatch.setenv("XHS_CLI_WHISPER_MODEL", str(env_model))
    monkeypatch.setenv("XHS_CLI_WHISPER_LANG", "en")

    env = detect_transcribe_env(
        configured_ffmpeg=str(cfg_ffmpeg),
        configured_whisper=str(cfg_whisper),
        configured_model=str(cfg_model),
        configured_lang="zh",
    )
    assert env.ready is True
    assert env.ffmpeg_bin == env_ffmpeg
    assert env.whisper_bin == env_whisper
    assert env.whisper_model == env_model
    assert env.language == "en"
    assert resolve_whisper_lang("ja", "zh") == "ja"


def test_discover_whisper_model_skips_for_tests_fixture(tmp_path: Path) -> None:
    test_dir = tmp_path / "models_test"
    real_dir = tmp_path / "models_real"
    _make_model(test_dir / "for-tests-ggml-tiny.bin")
    real_model = _make_model(real_dir / "ggml-base.bin")

    assert discover_whisper_model(search_dirs=(test_dir,)) is None
    assert discover_whisper_model(search_dirs=(test_dir, real_dir)) == real_model


def test_transcribe_environment_missing_hints(tmp_path: Path) -> None:
    empty = TranscribeEnvironment(ffmpeg_bin=None, whisper_bin=None, whisper_model=None)
    assert empty.ready is False
    assert empty.missing_components() == ["ffmpeg", "whisper.cpp", "whisper_model"]
    hint = empty.install_hint()
    assert "brew install ffmpeg" in hint
    assert "brew install whisper-cpp" in hint
    assert "ggml-base.bin" in hint

    ready_env = TranscribeEnvironment(
        ffmpeg_bin=tmp_path / "ffmpeg",
        whisper_bin=tmp_path / "whisper-cli",
        whisper_model=tmp_path / "ggml-base.bin",
    )
    assert ready_env.ready is True
    assert ready_env.missing_components() == []
    assert ready_env.install_hint() == ""


# ------------------------------------------------------- download & subprocess


def test_download_video_success_size_cap_and_errors(tmp_path: Path) -> None:
    routes = {
        "/ok.mp4": (200, b"FAKE_MP4_PAYLOAD" * 16),
        "/empty.mp4": (200, b""),
        "/big.mp4": (200, b"X" * 2048),
    }
    with _MediaHTTPServer(routes) as server:
        dest = tmp_path / "ok.mp4"
        download_video_to_file(f"{server.base_url}/ok.mp4", dest)
        assert dest.read_bytes() == routes["/ok.mp4"][1]

        empty_dest = tmp_path / "empty.mp4"
        with pytest.raises(TranscribeError, match="为空"):
            download_video_to_file(f"{server.base_url}/empty.mp4", empty_dest)
        assert not empty_dest.exists()

        big_dest = tmp_path / "big.mp4"
        with pytest.raises(TranscribeError, match="安全上限"):
            download_video_to_file(f"{server.base_url}/big.mp4", big_dest, max_bytes=1024)
        assert not big_dest.exists()

        with pytest.raises(TranscribeError, match="下载失败"):
            download_video_to_file(f"{server.base_url}/missing.mp4", tmp_path / "missing.mp4")

    with pytest.raises(TranscribeError, match="无效"):
        download_video_to_file("blob:https://example.invalid/1", tmp_path / "blob.mp4")


def test_extract_audio_and_transcribe_wav_mocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_cmds.append(cmd)
        if "ffmpeg" in cmd[0]:
            Path(cmd[-1]).write_bytes(b"RIFF....WAVE")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="\n  今天我们来聊一聊  \n\n  小红书口播转写。 \n",
            stderr="read_audio_data: trying to decode",
        )

    monkeypatch.setattr(transcribe.subprocess, "run", fake_run)

    video = tmp_path / "in.mp4"
    video.write_bytes(b"VIDEO")
    wav = tmp_path / "out.wav"
    ffmpeg_bin = tmp_path / "ffmpeg"
    whisper_bin = tmp_path / "whisper-cli"
    model = tmp_path / "ggml-base.bin"

    extract_audio_to_wav(video, wav, ffmpeg_bin=ffmpeg_bin)
    assert wav.is_file()
    assert captured_cmds[0] == [
        str(ffmpeg_bin),
        "-y",
        "-i",
        str(video),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        str(wav),
    ]

    text = transcribe_wav(wav, whisper_bin=whisper_bin, model_path=model, language="zh")
    assert text == "今天我们来聊一聊\n小红书口播转写。"
    assert captured_cmds[1] == [
        str(whisper_bin),
        "-m",
        str(model),
        "-f",
        str(wav),
        "-l",
        "zh",
        "-nt",
        "-np",
    ]
    assert clean_transcript_text("  a   b \n\n c ") == "a b\nc"


def test_extract_audio_and_whisper_error_handling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="broken media")

    monkeypatch.setattr(transcribe.subprocess, "run", fail_run)
    with pytest.raises(TranscribeError, match="退出码 1"):
        extract_audio_to_wav(tmp_path / "a.mp4", tmp_path / "a.wav", ffmpeg_bin=tmp_path / "ffmpeg")
    with pytest.raises(TranscribeError, match="退出码 1"):
        transcribe_wav(
            tmp_path / "a.wav",
            whisper_bin=tmp_path / "whisper-cli",
            model_path=tmp_path / "ggml-base.bin",
        )

    def timeout_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=1)

    monkeypatch.setattr(transcribe.subprocess, "run", timeout_run)
    with pytest.raises(TranscribeError, match="超时"):
        extract_audio_to_wav(tmp_path / "a.mp4", tmp_path / "a.wav", ffmpeg_bin=tmp_path / "ffmpeg")
    with pytest.raises(TranscribeError, match="超时"):
        transcribe_wav(
            tmp_path / "a.wav",
            whisper_bin=tmp_path / "whisper-cli",
            model_path=tmp_path / "ggml-base.bin",
        )


def test_transcribe_video_url_always_cleans_temp_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created_dirs: list[Path] = []
    real_tempdir = tempfile.TemporaryDirectory

    class TrackedTempDir(real_tempdir):  # type: ignore[misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            created_dirs.append(Path(self.name))

    monkeypatch.setattr(transcribe.tempfile, "TemporaryDirectory", TrackedTempDir)

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "ffmpeg" in cmd[0]:
            Path(cmd[-1]).write_bytes(b"RIFF....WAVE")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "FAIL" in str(cmd):
            return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="boom")
        return subprocess.CompletedProcess(cmd, 0, stdout="合成逐字稿内容\n", stderr="")

    monkeypatch.setattr(transcribe.subprocess, "run", fake_run)

    env = TranscribeEnvironment(
        ffmpeg_bin=tmp_path / "ffmpeg",
        whisper_bin=tmp_path / "whisper-cli",
        whisper_model=tmp_path / "ggml-base.bin",
    )
    with _MediaHTTPServer({"/v.mp4": (200, b"MP4_BYTES")}) as server:
        transcript = transcribe_video_url(f"{server.base_url}/v.mp4", env)
        assert transcript == "合成逐字稿内容"
        assert len(created_dirs) == 1
        assert not created_dirs[0].exists()

        bad_env = TranscribeEnvironment(
            ffmpeg_bin=tmp_path / "ffmpeg",
            whisper_bin=tmp_path / "FAIL-whisper",
            whisper_model=tmp_path / "ggml-base.bin",
        )
        with pytest.raises(TranscribeError):
            transcribe_video_url(f"{server.base_url}/v.mp4", bad_env)
        assert len(created_dirs) == 2
        assert not created_dirs[1].exists()


# ------------------------------------------------------- graceful degradation


def test_transcribe_note_skips_image_and_degrades_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing_env = TranscribeEnvironment(ffmpeg_bin=None, whisper_bin=None, whisper_model=None)
    image_note = make_detail(NOTE_ID_1)
    out_note, warning = transcribe_note(image_note, missing_env)
    assert out_note == image_note
    assert warning is None

    video_note = _video_detail(NOTE_ID_1)
    out_note, warning = transcribe_note(video_note, missing_env)
    assert out_note.get("transcript", "") == ""
    assert warning is not None and "brew install ffmpeg" in warning

    ready_env = TranscribeEnvironment(
        ffmpeg_bin=tmp_path / "ffmpeg",
        whisper_bin=tmp_path / "whisper-cli",
        whisper_model=tmp_path / "ggml-base.bin",
    )
    blob_only = _video_detail(NOTE_ID_1, video_url="")
    out_note, warning = transcribe_note(blob_only, ready_env)
    assert warning is not None and "视频直链" in warning

    tried: list[str] = []

    def fake_transcribe_url(url: str, env: TranscribeEnvironment) -> str:
        tried.append(url)
        if "primary" in url:
            raise TranscribeError("primary failed")
        return "来自备用直链的逐字稿"

    monkeypatch.setattr(transcribe, "transcribe_video_url", fake_transcribe_url)
    multi = _video_detail(
        NOTE_ID_1,
        video_url="https://example.invalid/primary.mp4",
        backup_url="https://example.invalid/backup.mp4",
    )
    out_note, warning = transcribe_note(multi, ready_env)
    assert warning is None
    assert out_note["transcript"] == "来自备用直链的逐字稿"
    assert tried == [
        "https://example.invalid/primary.mp4",
        "https://example.invalid/backup.mp4",
    ]


# ----------------------------------------------------------- markdown rendering


def test_render_note_markdown_includes_transcript_section_only_when_present() -> None:
    with_transcript = _video_detail(NOTE_ID_1)
    with_transcript["transcript"] = "第一句口播内容。\n第二句口播内容。"
    md = render_note_markdown(with_transcript)
    assert "## 视频口播逐字稿\n\n第一句口播内容。\n第二句口播内容。" in md
    assert md.index("第一段合成正文。") < md.index("## 视频口播逐字稿") < md.index("## 精选热评")

    without_transcript = make_detail(NOTE_ID_1)
    md_plain = render_note_markdown(without_transcript)
    assert "## 视频口播逐字稿" not in md_plain


# --------------------------------------------------------- CLI & doctor wiring


def test_doctor_reports_transcribe_ready_and_missing(
    run_cli: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = TranscribeEnvironment(ffmpeg_bin=None, whisper_bin=None, whisper_model=None)
    monkeypatch.setattr(cli, "detect_transcribe_env", lambda **kwargs: missing)
    code, out, _err = run_cli(["doctor", "--offline", "--json"])
    assert code == 0
    data = _ok_data(out, "doctor")
    assert data["transcribe_ready"] is False
    assert data["transcribe"]["missing"] == ["ffmpeg", "whisper.cpp", "whisper_model"]

    code_txt, out_txt, _err_txt = run_cli(["doctor", "--offline"])
    assert code_txt == 0
    assert "视频转写: 未就绪" in out_txt

    ready = TranscribeEnvironment(
        ffmpeg_bin=tmp_path / "ffmpeg",
        whisper_bin=tmp_path / "whisper-cli",
        whisper_model=tmp_path / "ggml-base.bin",
    )
    monkeypatch.setattr(cli, "detect_transcribe_env", lambda **kwargs: ready)
    code, out, _err = run_cli(["doctor", "--offline", "--json"])
    assert code == 0
    data = _ok_data(out, "doctor")
    assert data["transcribe_ready"] is True
    assert data["transcribe"]["ffmpeg"] == str(tmp_path / "ffmpeg")
    assert data["transcribe"]["whisper"] == str(tmp_path / "whisper-cli")
    assert data["transcribe"]["model"] == str(tmp_path / "ggml-base.bin")


def test_config_set_and_show_transcribe_options(run_cli: Any, tmp_path: Path) -> None:
    code, out, _err = run_cli(
        [
            "config",
            "set",
            "--transcribe",
            "--ffmpeg-bin",
            str(tmp_path / "ffmpeg"),
            "--whisper-bin",
            str(tmp_path / "whisper-cli"),
            "--whisper-model",
            str(tmp_path / "ggml-base.bin"),
            "--whisper-lang",
            "en",
            "--json",
        ]
    )
    assert code == 0
    data = _ok_data(out, "config set")
    assert data["config"]["transcribe"] is True
    assert data["config"]["whisper_lang"] == "en"

    code, out, _err = run_cli(["config", "set", "--no-transcribe", "--json"])
    assert code == 0
    assert _ok_data(out, "config set")["config"]["transcribe"] is False

    code, out, _err = run_cli(["config", "show"])
    assert code == 0
    assert "transcribe:" in out
    assert "whisper_lang: en" in out


def test_note_cli_transcribe_success_and_graceful_degrade(
    run_cli: Any,
    patch_scraper: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    video = _video_detail(NOTE_ID_1)
    patch_scraper({"fetch_note": video})

    ready_env = TranscribeEnvironment(
        ffmpeg_bin=tmp_path / "ffmpeg",
        whisper_bin=tmp_path / "whisper-cli",
        whisper_model=tmp_path / "ggml-base.bin",
    )
    monkeypatch.setattr(cli, "detect_transcribe_env", lambda **kwargs: ready_env)
    monkeypatch.setattr(
        transcribe, "transcribe_video_url", lambda url, env: "口播逐字稿正文内容。"
    )

    out_md = tmp_path / "video.md"
    code, out, err = run_cli(["note", NOTE_ID_1, "--transcribe", "--out", str(out_md), "--json"])
    assert code == 0
    assert err == ""
    data = _ok_data(out, "note")
    assert data["note"]["transcript"] == "口播逐字稿正文内容。"
    rendered = out_md.read_text(encoding="utf-8")
    assert "## 视频口播逐字稿" in rendered
    assert "口播逐字稿正文内容。" in rendered

    missing_env = TranscribeEnvironment(ffmpeg_bin=None, whisper_bin=None, whisper_model=None)
    monkeypatch.setattr(cli, "detect_transcribe_env", lambda **kwargs: missing_env)
    code, out, err = run_cli(["note", NOTE_ID_1, "--transcribe", "--json"])
    assert code == 0
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["data"]["note"].get("transcript", "") == ""
    assert any("brew install ffmpeg" in w for w in payload["warnings"])


def test_blogger_and_track_sync_transcribe_behavior(
    run_cli: Any,
    patch_scraper: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    video_note = _video_detail(NOTE_ID_1)
    image_note = make_detail(NOTE_ID_2, title="合成图文笔记")
    patch_scraper(
        {
            "fetch_blogger": {
                "profile": make_profile(),
                "notes": [video_note, image_note],
                "warnings": [],
            }
        }
    )

    ready_env = TranscribeEnvironment(
        ffmpeg_bin=tmp_path / "ffmpeg",
        whisper_bin=tmp_path / "whisper-cli",
        whisper_model=tmp_path / "ggml-base.bin",
    )
    monkeypatch.setattr(cli, "detect_transcribe_env", lambda **kwargs: ready_env)

    called_urls: list[str] = []

    def fake_transcribe(url: str, env: TranscribeEnvironment) -> str:
        called_urls.append(url)
        return "视频逐字稿同步样本。"

    monkeypatch.setattr(transcribe, "transcribe_video_url", fake_transcribe)

    # blogger --transcribe --out-dir
    blogger_dir = tmp_path / "blogger_out"
    code, out, _err = run_cli(
        ["blogger", USER_ID, "--transcribe", "--out-dir", str(blogger_dir), "--json"]
    )
    assert code == 0
    bdata = _ok_data(out, "blogger")
    assert bdata["transcribed"] == 1
    assert len(called_urls) == 1
    video_md = next(blogger_dir.glob(f"{NOTE_ID_1}-*.md")).read_text(encoding="utf-8")
    image_md = next(blogger_dir.glob(f"{NOTE_ID_2}-*.md")).read_text(encoding="utf-8")
    assert "## 视频口播逐字稿" in video_md
    assert "视频逐字稿同步样本。" in video_md
    assert "## 视频口播逐字稿" not in image_md

    # blogger --no-details --transcribe warns cleanly
    code, out, _err = run_cli(["blogger", USER_ID, "--no-details", "--transcribe", "--json"])
    assert code == 0
    payload = json.loads(out)
    assert any("--no-details" in w for w in payload["warnings"])

    # track sync --dry-run --transcribe must not invoke transcription
    called_urls.clear()
    run_cli(["track", "add", USER_ID, "--name", "alice_demo", "--json"])
    sync_dir = tmp_path / "sync_out"
    code, out, _err = run_cli(
        ["track", "sync", "--dry-run", "--transcribe", "--out-dir", str(sync_dir), "--json"]
    )
    assert code == 0
    assert called_urls == []

    # track sync --transcribe transcribes new video note once, then skips on second sync
    code, out, _err = run_cli(
        ["track", "sync", "--transcribe", "--out-dir", str(sync_dir), "--json"]
    )
    assert code == 0
    sdata = _ok_data(out, "track sync")
    assert sdata["written"] == 2
    assert sdata["transcribed"] == 1
    assert len(called_urls) == 1
    synced_video_md = next((sync_dir / "alice_demo").glob(f"{NOTE_ID_1}-*.md")).read_text(
        encoding="utf-8"
    )
    assert "## 视频口播逐字稿" in synced_video_md

    # Second sync skips already-seen notes and does not re-transcribe
    code, out, _err = run_cli(
        ["track", "sync", "--transcribe", "--out-dir", str(sync_dir), "--json"]
    )
    assert code == 0
    assert _ok_data(out, "track sync")["transcribed"] == 0
    assert len(called_urls) == 1
