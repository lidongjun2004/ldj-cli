"""Shared fixtures: isolated config dir, mock CDP server, scripted page scripts, fake scraper."""

from __future__ import annotations

import json
import re
import socket
import threading
from pathlib import Path
from typing import Any

import pytest

from tests.mock_cdp import MockCDPServer
from xhs_cli import cli
from xhs_cli.scraper import Throttle

# Synthetic identifiers only: no real account, note or blogger data anywhere.
USER_ID = "00000000000000000000000a"
OTHER_USER_ID = "00000000000000000000000b"
NOTE_ID_1 = "000000000000000000000001"
NOTE_ID_2 = "000000000000000000000002"
NOTE_ID_3 = "000000000000000000000003"
SYNTHETIC_IMAGE = "https://example.invalid/synthetic/1.jpg"

MARKER_RE = re.compile(r"/\*xhs-cli:([a-z_]+)\*/")


def make_card(
    note_id: str = NOTE_ID_1,
    *,
    title: str = "合成标题一",
    author: str = "alice_demo",
    author_id: str = USER_ID,
    likes: str = "1.2万",
    href: str = "",
) -> dict[str, Any]:
    """One synthetic note card payload as returned by the page script."""
    return {
        "note_id": note_id,
        "title": title,
        "author": author,
        "author_id": author_id,
        "likes": likes,
        "href": href or f"/user/profile/{author_id}/{note_id}?xsec_token=synthetic",
    }


def make_detail(note_id: str = NOTE_ID_1, *, title: str = "合成标题一") -> dict[str, Any]:
    """One synthetic note detail payload as returned by the page script."""
    return {
        "note_id": note_id,
        "url": f"https://www.xiaohongshu.com/explore/{note_id}",
        "title": title,
        "desc": "第一段合成正文。\n第二段合成正文。",
        "date": "2026-01-01",
        "author": "alice_demo",
        "author_id": USER_ID,
        "likes": "1.2万",
        "collects": "234",
        "comments_count": "56",
        "tags": ["合成标签", "演示"],
        "images": [SYNTHETIC_IMAGE],
        "comments": [
            {"author": "bob_demo", "content": "合成评论一", "likes": "12"},
            {"author": "carol_demo", "content": "合成评论二", "likes": "3"},
        ],
    }


def make_profile(user_id: str = USER_ID, *, name: str = "alice_demo") -> dict[str, Any]:
    """One synthetic blogger profile payload."""
    return {
        "user_id": user_id,
        "name": name,
        "red_id": "synthetic_id",
        "ip_location": "合成属地",
        "desc": "合成简介",
        "tags": ["合成标签"],
        "stats": ["关注 1", "粉丝 2", "获赞与收藏 3"],
        "url": f"https://www.xiaohongshu.com/user/profile/{user_id}",
    }


def logged_in_state(user_id: str = USER_ID) -> dict[str, Any]:
    return {
        "url": "https://www.xiaohongshu.com/explore",
        "has_profile_link": True,
        "login_modal": False,
        "logged_in": True,
        "user_id": user_id,
        "sidebar_user_id": user_id,
    }


def logged_out_state() -> dict[str, Any]:
    return {
        "url": "https://www.xiaohongshu.com/explore",
        "has_profile_link": False,
        "login_modal": True,
        "logged_in": False,
        "user_id": "",
        "sidebar_user_id": "",
    }


DEFAULT_SCRIPTS: dict[str, Any] = {
    "ready": "complete",
    "login_state": logged_in_state(),
    "profile": make_profile(),
    "note_cards": {"url": "https://www.xiaohongshu.com/explore", "count": 0, "items": []},
    "open_following": {"clicked": True},
    "relation_items": {"open": True, "items": []},
    "note_detail": make_detail(),
    "scroll_probe": {"found": True, "x": 400, "y": 300, "top": 0, "height": 2000, "client": 800},
    "scroll_by": {"scrolled": True},
}


class ScriptedEvaluate:
    """Answer page scripts by marker; a list value is consumed one entry per call."""

    def __init__(self, responses: dict[str, Any] | None = None) -> None:
        self.queues: dict[str, list[Any]] = {}
        for key, value in (responses or {}).items():
            self.queues[key] = list(value) if isinstance(value, list) else [value]
        self.calls: list[str] = []
        self._lock = threading.Lock()

    def __call__(self, expression: str) -> str:
        match = MARKER_RE.search(expression or "")
        marker = match.group(1) if match else "unknown"
        with self._lock:
            self.calls.append(marker)
            queue = self.queues.get(marker)
            if not queue:
                value = DEFAULT_SCRIPTS.get(marker, {})
            else:
                value = queue.pop(0) if len(queue) > 1 else queue[0]
        return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


class FakeScraper:
    """Stand-in for XhsScraper: records calls and returns canned payloads."""

    def __init__(self, responses: dict[str, Any] | None = None) -> None:
        self.responses = dict(responses or {})
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def _call(self, name: str, **kwargs: Any) -> Any:
        self.calls.append((name, kwargs))
        value = self.responses.get(name, {})
        if isinstance(value, BaseException):
            raise value
        return value

    def fetch_following(self, *, limit: int = 50) -> Any:
        return self._call("fetch_following", limit=limit)

    def fetch_blogger(
        self, user_id: str, *, limit: int = 10, details: bool = True, comments: int = 5
    ) -> Any:
        return self._call(
            "fetch_blogger", user_id=user_id, limit=limit, details=details, comments=comments
        )

    def fetch_note(self, note_id: str, *, url: str = "", comments: int = 5) -> Any:
        return self._call("fetch_note", note_id=note_id, url=url, comments=comments)

    def fetch_tab(self, tab: str, *, limit: int = 20) -> Any:
        return self._call("fetch_tab", tab=tab, limit=limit)

    def search(self, keyword: str, *, limit: int = 20) -> Any:
        return self._call("search", keyword=keyword, limit=limit)


DEFAULT_SCRAPER_RESPONSES: dict[str, Any] = {
    "fetch_following": {
        "user_id": USER_ID,
        "items": [
            {
                "name": "alice_demo",
                "desc": "合成简介",
                "starred": True,
                "user_id": USER_ID,
                "url": f"https://www.xiaohongshu.com/user/profile/{USER_ID}",
            }
        ],
    },
    "fetch_blogger": {"profile": make_profile(), "notes": [make_card()], "warnings": []},
    "fetch_note": make_detail(),
    "fetch_tab": {"user_id": USER_ID, "tab": "fav", "items": [make_card()]},
    "search": {"keyword": "合成关键词", "items": [make_card()]},
}


@pytest.fixture(autouse=True)
def isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep every test away from the real ~/.config/xhs-cli and from env overrides."""
    config_dir = tmp_path / "xhs-cli-config"
    monkeypatch.setenv("XHS_CLI_CONFIG_DIR", str(config_dir))
    monkeypatch.delenv("XHS_CLI_CDP_URL", raising=False)
    monkeypatch.delenv("XHS_CLI_BROWSER", raising=False)
    monkeypatch.delenv("XHS_CLI_FFMPEG_BIN", raising=False)
    monkeypatch.delenv("XHS_CLI_WHISPER_BIN", raising=False)
    monkeypatch.delenv("XHS_CLI_WHISPER_MODEL", raising=False)
    monkeypatch.delenv("XHS_CLI_WHISPER_LANG", raising=False)
    monkeypatch.delenv("XHS_CLI_WRITE_COOLDOWN", raising=False)
    monkeypatch.delenv("XHS_CLI_WRITE_MAX_PER_HOUR", raising=False)
    monkeypatch.delenv("XHS_CLI_WRITE_MAX_PER_DAY", raising=False)
    return config_dir


@pytest.fixture
def run_cli(capsys: pytest.CaptureFixture[str]):
    def run(argv: list[str]) -> tuple[int, str, str]:
        try:
            code = cli.main(argv)
        except SystemExit as exc:  # argparse usage errors
            code = int(exc.code or 0)
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    return run


@pytest.fixture
def mock_cdp():
    """Factory for started mock CDP servers; all of them are stopped at teardown."""
    servers: list[MockCDPServer] = []

    def factory(**kwargs: Any) -> MockCDPServer:
        server = MockCDPServer(**kwargs).start()
        servers.append(server)
        return server

    yield factory
    for server in servers:
        server.stop()


@pytest.fixture
def scripted():
    def factory(responses: dict[str, Any] | None = None) -> ScriptedEvaluate:
        return ScriptedEvaluate(responses)

    return factory


@pytest.fixture
def instant_throttle() -> Throttle:
    """Throttle at the safety floor with a no-op sleep, for fast tests."""
    return Throttle(0.3, 0.3, sleep=lambda _seconds: None)


@pytest.fixture
def patch_scraper(monkeypatch: pytest.MonkeyPatch):
    def apply(responses: dict[str, Any] | None = None) -> FakeScraper:
        merged = dict(DEFAULT_SCRAPER_RESPONSES)
        merged.update(responses or {})
        scraper = FakeScraper(merged)
        monkeypatch.setattr(cli, "build_scraper", lambda args: scraper)
        return scraper

    return apply


@pytest.fixture
def closed_port() -> int:
    """A loopback port with nothing listening on it."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    sock.close()
    return port
