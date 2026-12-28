"""auth login / status / logout: browser detection, login polling, permissions, exit codes."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import USER_ID, logged_in_state, logged_out_state
from tests.mock_cdp import MockCDPServer
from xhs_cli import cli
from xhs_cli.cdp import detect_browser
from xhs_cli.config import DIR_MODE, FILE_MODE, ConfigStore
from xhs_cli.errors import InvalidArgumentError, NotFoundError


class FakeProcess:
    """Minimal Popen stand-in for a launched browser."""

    def __init__(self) -> None:
        self.terminated = False
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0

    def wait(self, timeout: float | None = None) -> int | None:
        return self.returncode

    def kill(self) -> None:
        self.terminated = True
        self.returncode = -9


@pytest.fixture
def fake_browser(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Patch launch/stop so auth login starts a mock CDP server on the requested port."""
    binary = tmp_path / "FakeBrowser"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(binary, 0o755)

    state: dict[str, Any] = {
        "binary": binary,
        "launched": [],
        "stopped": [],
        "process": FakeProcess(),
        "servers": [],
        "evaluate": None,
    }

    def fake_launch(
        browser: Path,
        *,
        port: int,
        profile_dir: Path,
        url: str,
        headless: bool = False,
    ) -> FakeProcess:
        state["launched"].append(
            {
                "browser": str(browser),
                "port": port,
                "profile_dir": str(profile_dir),
                "url": url,
                "headless": headless,
            }
        )
        server = MockCDPServer(evaluate=state["evaluate"], port=port).start()
        state["servers"].append(server)
        return state["process"]

    def fake_stop(process: FakeProcess, *, timeout: float = 10.0) -> bool:
        state["stopped"].append(process)
        process.terminate()
        return True

    monkeypatch.setattr(cli, "launch_browser", fake_launch)
    monkeypatch.setattr(cli, "stop_browser", fake_stop)
    monkeypatch.setattr(cli, "LOGIN_POLL_INTERVAL", 0.0)
    yield state
    for server in state["servers"]:
        server.stop()


def make_executable(path: Path) -> Path:
    path.write_text("x", encoding="utf-8")
    os.chmod(path, 0o755)
    return path


def test_detect_browser_explicit_path(tmp_path: Path) -> None:
    binary = make_executable(tmp_path / "chrome")
    assert detect_browser(str(binary)) == binary


def test_detect_browser_rejects_missing_and_non_executable(tmp_path: Path) -> None:
    with pytest.raises(InvalidArgumentError):
        detect_browser(str(tmp_path / "nope"))
    plain = tmp_path / "plain"
    plain.write_text("x", encoding="utf-8")
    os.chmod(plain, 0o644)
    with pytest.raises(InvalidArgumentError):
        detect_browser(str(plain))


def test_detect_browser_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    binary = make_executable(tmp_path / "env-chrome")
    monkeypatch.setenv("XHS_CLI_BROWSER", str(binary))
    assert detect_browser() == binary


def test_detect_browser_prefers_first_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = make_executable(tmp_path / "first")
    second = make_executable(tmp_path / "second")
    monkeypatch.setattr("xhs_cli.cdp.BROWSER_CANDIDATES", (str(first), str(second)))
    assert detect_browser() == first


def test_detect_browser_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("xhs_cli.cdp.BROWSER_CANDIDATES", ("/nonexistent/browser",))
    with pytest.raises(NotFoundError):
        detect_browser()


def test_auth_login_launches_browser_and_detects_login(
    run_cli: Any,
    scripted: Any,
    fake_browser: dict[str, Any],
    isolated_config: Path,
    closed_port: int,
) -> None:
    fake_browser["evaluate"] = scripted(
        {"login_state": [logged_out_state(), logged_in_state()]}
    )
    code, out, _err = run_cli(
        [
            "auth",
            "login",
            "--port",
            str(closed_port),
            "--browser",
            str(fake_browser["binary"]),
            "--timeout",
            "5",
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["command"] == "auth login"
    data = payload["data"]
    assert data["logged_in"] is True
    assert data["reused_existing_cdp"] is False
    assert data["port"] == closed_port
    assert data["user_id"] == USER_ID
    assert data["kept_open"] is False
    assert data["browser_closed"] is True

    assert len(fake_browser["launched"]) == 1
    launched = fake_browser["launched"][0]
    assert launched["url"].endswith("/explore")
    assert launched["profile_dir"].endswith("chrome-profile")
    assert launched["headless"] is False
    assert fake_browser["stopped"]

    store = ConfigStore(isolated_config)
    assert stat.S_IMODE(store.profile_path().stat().st_mode) == DIR_MODE
    assert stat.S_IMODE(store.config_file.stat().st_mode) == FILE_MODE
    assert store.load_config().cdp_url == f"http://127.0.0.1:{closed_port}"
    assert fake_browser["evaluate"].calls.count("login_state") >= 2


def test_auth_login_keep_open_leaves_browser_running(
    run_cli: Any,
    scripted: Any,
    fake_browser: dict[str, Any],
    closed_port: int,
) -> None:
    fake_browser["evaluate"] = scripted({"login_state": logged_in_state()})
    code, out, _err = run_cli(
        [
            "auth",
            "login",
            "--port",
            str(closed_port),
            "--browser",
            str(fake_browser["binary"]),
            "--keep-open",
            "--json",
        ]
    )
    assert code == 0
    data = json.loads(out)["data"]
    assert data["kept_open"] is True
    assert data["browser_closed"] is False
    assert fake_browser["stopped"] == []


def test_auth_login_reuses_running_cdp(
    run_cli: Any, mock_cdp: Any, scripted: Any, fake_browser: dict[str, Any]
) -> None:
    server = mock_cdp(evaluate=scripted({"login_state": logged_in_state()}))
    code, out, _err = run_cli(
        [
            "auth",
            "login",
            "--port",
            str(server.port),
            "--browser",
            str(fake_browser["binary"]),
            "--json",
        ]
    )
    assert code == 0
    data = json.loads(out)["data"]
    assert data["reused_existing_cdp"] is True
    assert data["logged_in"] is True
    assert fake_browser["launched"] == []
    assert fake_browser["stopped"] == []


def test_auth_login_timeout_exits_3_and_stops_browser(
    run_cli: Any,
    scripted: Any,
    fake_browser: dict[str, Any],
    closed_port: int,
) -> None:
    fake_browser["evaluate"] = scripted({"login_state": logged_out_state()})
    code, out, _err = run_cli(
        [
            "auth",
            "login",
            "--port",
            str(closed_port),
            "--browser",
            str(fake_browser["binary"]),
            "--timeout",
            "0",
            "--json",
        ]
    )
    assert code == 3
    payload = json.loads(out)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "AUTH_REQUIRED"
    assert payload["error"]["hint"]
    assert fake_browser["stopped"]


def test_auth_login_rejects_unknown_browser(run_cli: Any, tmp_path: Path) -> None:
    code, out, _err = run_cli(
        ["auth", "login", "--browser", str(tmp_path / "missing"), "--json"]
    )
    assert code == 2
    assert json.loads(out)["error"]["code"] == "INVALID_ARGUMENT"


def test_auth_status_json_contract(run_cli: Any, mock_cdp: Any, scripted: Any) -> None:
    server = mock_cdp(evaluate=scripted({"login_state": logged_in_state()}))
    code, out, _err = run_cli(["--cdp-url", server.url, "auth", "status", "--json"])
    assert code == 0
    payload = json.loads(out)
    assert payload["command"] == "auth status"
    data = payload["data"]
    assert data["profile_exists"] is False
    assert data["cdp"]["connected"] is True
    assert data["logged_in"] is True
    assert data["read_only"] is True
    assert isinstance(data["browser_detected"], str)
    assert isinstance(data["permissions"], list)


def test_auth_status_without_cdp(run_cli: Any, closed_port: int) -> None:
    code, out, _err = run_cli(
        ["--cdp-url", f"http://127.0.0.1:{closed_port}", "auth", "status", "--json"]
    )
    assert code == 0
    data = json.loads(out)["data"]
    assert data["cdp"]["connected"] is False
    assert data["logged_in"] is None
    assert data["cdp"]["hint"]


def test_auth_logout_requires_yes(run_cli: Any, isolated_config: Path) -> None:
    store = ConfigStore(isolated_config)
    store.ensure_profile_dir()
    code, out, _err = run_cli(["auth", "logout", "--json"])
    assert code == 2
    assert json.loads(out)["error"]["code"] == "INVALID_ARGUMENT"
    assert store.profile_path().exists()


def test_auth_logout_removes_profile(run_cli: Any, isolated_config: Path) -> None:
    store = ConfigStore(isolated_config)
    profile = store.ensure_profile_dir()
    (profile / "Cookies").write_text("synthetic", encoding="utf-8")
    code, out, _err = run_cli(["auth", "logout", "--yes", "--json"])
    assert code == 0
    data = json.loads(out)["data"]
    assert data["removed"] is True
    assert profile.exists() is False
    assert store.config_dir.exists() is True


def test_auth_logout_without_profile_is_noop(run_cli: Any) -> None:
    code, out, _err = run_cli(["auth", "logout", "--yes", "--json"])
    assert code == 0
    assert json.loads(out)["data"]["removed"] is False


def test_auth_logout_refuses_path_outside_config_dir(
    run_cli: Any, isolated_config: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside-profile"
    outside.mkdir()
    ConfigStore(isolated_config).save_config({"profile_dir": str(outside)})
    code, out, _err = run_cli(["auth", "logout", "--yes", "--json"])
    assert code == 1
    assert json.loads(out)["error"]["code"] == "CONFIG_ERROR"
    assert outside.exists() is True
