"""Controlled browser CDP content writes: comment and pin post.

All tests run completely offline against a real loopback RFC 6455 MockCDPServer.
No real browser or real Zhihu account is ever touched.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import threading
from pathlib import Path
from typing import Any

import pytest

from zhihu_cli import browser_login, browser_write
from zhihu_cli.browser_login import (
    LOOPBACK_HOST,
    OPCODE_CLOSE,
    OPCODE_TEXT,
    WS_GUID,
    FrameReader,
    encode_frame,
)
from zhihu_cli.config import ConfigStore, Credentials
from zhihu_cli.errors import (
    AuthExpiredError,
    BrowserWriteError,
    InvalidArgumentError,
    RiskControlError,
)


def _payload(text: str) -> dict[str, Any]:
    return json.loads(text)


def _make_executable(tmp_path: Path, name: str = "fake-browser") -> Path:
    path = tmp_path / name
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(path, 0o755)
    return path


class FakeProcess:
    """Minimal stand-in for subprocess.Popen of a managed browser."""

    def __init__(self, *, exit_code: int | None = None) -> None:
        self.terminated = False
        self.killed = False
        self._exit_code = exit_code

    def poll(self) -> int | None:
        return self._exit_code

    def terminate(self) -> None:
        self.terminated = True
        self._exit_code = 0

    def kill(self) -> None:
        self.killed = True
        self._exit_code = -9

    def wait(self, timeout: float | None = None) -> int | None:
        return self._exit_code


class MockWriteCDPServer:
    """Loopback HTTP + RFC 6455 server simulating Zhihu page interactions over CDP."""

    def __init__(
        self,
        *,
        final_url: str | None = None,
        page_text: str = "正常页面内容",
        need_opener_click: bool = False,
        submit_clears_editor: bool = True,
        risk_after_submit: bool = False,
    ) -> None:
        self.final_url = final_url
        self.page_text = page_text
        self.need_opener_click = need_opener_click
        self.submit_clears_editor = submit_clears_editor
        self.risk_after_submit = risk_after_submit

        self.methods: list[str] = []
        self.navigated_urls: list[str] = []
        self.inserted_texts: list[str] = []
        self.cookies_set: list[dict[str, Any]] = []

        self._editor_open = not need_opener_click
        self._submitted = False
        self._current_url = "about:blank"

        self._closed = threading.Event()
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._socket.bind((LOOPBACK_HOST, 0))
        self._socket.listen(8)
        self.port = int(self._socket.getsockname()[1])
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> MockWriteCDPServer:
        self._thread.start()
        return self

    def close(self) -> None:
        self._closed.set()
        try:
            self._socket.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)

    def __enter__(self) -> MockWriteCDPServer:
        return self.start()

    def __exit__(self, *exc: object) -> bool:
        self.close()
        return False

    def _serve(self) -> None:
        while not self._closed.is_set():
            try:
                conn, _ = self._socket.accept()
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        try:
            reader = FrameReader(conn)
            head = reader.read_until(b"\r\n\r\n").decode("latin-1")
            lines = head.split("\r\n")
            _, path, _ = lines[0].split(" ", 2)
            headers: dict[str, str] = {}
            for line in lines[1:]:
                name, _, value = line.partition(":")
                if name:
                    headers[name.strip().lower()] = value.strip()

            if path == "/json/list":
                body = json.dumps(
                    [
                        {
                            "type": "page",
                            "webSocketDebuggerUrl": f"ws://{LOOPBACK_HOST}:{self.port}/devtools/page/1",
                        }
                    ]
                ).encode("utf-8")
                response = (
                    "HTTP/1.1 200 OK\r\n"
                    "Content-Type: application/json\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii") + body
                conn.sendall(response)
                return

            if path.startswith("/devtools/page/"):
                key = headers.get("sec-websocket-key", "")
                accept = base64.b64encode(
                    hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
                ).decode("ascii")
                handshake = (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode("ascii")
                conn.sendall(handshake)
                self._ws_loop(conn, reader)
        except Exception:  # noqa: BLE001 - test server cleanup
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _ws_loop(self, conn: socket.socket, reader: FrameReader) -> None:
        while not self._closed.is_set():
            frame = reader.read_frame()
            if frame.opcode == OPCODE_CLOSE:
                break
            if frame.opcode != OPCODE_TEXT:
                continue
            message = json.loads(frame.payload.decode("utf-8"))
            msg_id = message["id"]
            method = message["method"]
            params = message.get("params") or {}
            self.methods.append(method)

            result = self._dispatch(method, params)
            reply = json.dumps({"id": msg_id, "result": result}).encode("utf-8")
            conn.sendall(encode_frame(reply, opcode=OPCODE_TEXT))

    def _dispatch(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method in ("Page.enable", "Runtime.enable", "Network.enable"):
            return {}
        if method == "Network.setCookies":
            self.cookies_set.extend(params.get("cookies") or [])
            return {}
        if method == "Page.navigate":
            url = str(params.get("url") or "")
            self.navigated_urls.append(url)
            self._current_url = self.final_url or url
            return {"frameId": "main"}
        if method == "Input.insertText":
            self.inserted_texts.append(str(params.get("text") or ""))
            return {}
        if method == "Runtime.evaluate":
            expr = str(params.get("expression") or "")
            return {"result": {"type": "object", "value": self._eval(expr)}}
        return {}

    def _eval(self, expr: str) -> Any:
        # 1) navigate_and_wait readyState check
        if "document.readyState" in expr:
            return {
                "ready": "complete",
                "href": self._current_url,
                "text": self.page_text,
            }
        # 2) wait_submit_outcome poll
        if "editor_present" in expr:
            if self.risk_after_submit:
                return {
                    "href": "https://www.zhihu.com/account/unhuman?type=verify",
                    "editor_present": True,
                    "editor_empty": False,
                    "body_contains_snippet": False,
                    "body_head": "请完成安全验证",
                }
            return {
                "href": self._current_url,
                "editor_present": True,
                "editor_empty": self._submitted and self.submit_clears_editor,
                "body_contains_snippet": self._submitted and self.submit_clears_editor,
                "body_head": self.page_text,
            }
        # 3) _find_and_focus_js
        if "return {found:" in expr:
            if self._editor_open:
                return {"found": True, "selector": '[contenteditable="true"][role="textbox"]'}
            return {"found": False, "selector": None}
        # 4) _click_any_js (either opener or submit button)
        if "return {clicked:" in expr:
            if not self._editor_open:
                self._editor_open = True
                return {"clicked": True, "selector": 'button[aria-label*="评论"]', "label": "评论"}
            self._submitted = True
            return {"clicked": True, "selector": "button.Button--primary", "label": "发布"}
        return None


# --- text & cdp url validation ---------------------------------------------


def test_validate_write_text_rejects_empty_and_too_long():
    assert browser_write.validate_write_text("  你好知乎  ", kind="评论", max_length=20) == "你好知乎"
    with pytest.raises(InvalidArgumentError):
        browser_write.validate_write_text("   ", kind="评论", max_length=20)
    with pytest.raises(InvalidArgumentError):
        browser_write.validate_write_text("x" * 21, kind="评论", max_length=20)


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://127.0.0.1:9222",
        "ws://example.com:9222/devtools/page/1",
        "http://192.168.1.2:9222",
        "ws://127.0.0.1/devtools/page/1",
    ],
)
def test_preview_rejects_non_loopback_cdp_url(bad_url):
    with pytest.raises(InvalidArgumentError):
        browser_write.preview_pin(text="测试想法", cdp_url=bad_url)


def test_preview_comment_and_pin_shapes():
    comment = browser_write.preview_comment(target_type="article", target_id=6006, text="好文章")
    assert comment["protocol"] == "cdp"
    assert comment["tier"] == "content"
    assert comment["target_url"] == "https://zhuanlan.zhihu.com/p/6006"
    assert comment["text_length"] == 3

    pin = browser_write.preview_pin(text="今日笔记", cdp_url="http://127.0.0.1:9222")
    assert pin["action"] == "pin_post"
    assert pin["target_url"] == "https://www.zhihu.com/pins"
    assert pin["cdp_url"] == "http://127.0.0.1:9222"


# --- end-to-end loopback CDP tests -----------------------------------------


def test_post_comment_attached_cdp_end_to_end():
    creds = Credentials(z_c0="fake-z-c0", d_c0="fake-d-c0", cookie_extra="_xsrf=fake-xsrf")
    with MockWriteCDPServer(need_opener_click=True) as server:
        result = browser_write.post_comment(
            target_type="answer",
            target_id=4004,
            text="这是一条合成测试评论",
            credentials=creds,
            cdp_url=f"http://127.0.0.1:{server.port}",
            timeout=5.0,
            poll_interval=0.01,
        )

    assert result.confirmed is True
    assert result.cdp_mode == "attached"
    assert result.target_url == "https://www.zhihu.com/answer/4004"
    assert result.submit_button == "发布"
    assert server.navigated_urls == ["https://www.zhihu.com/answer/4004"]
    assert server.inserted_texts == ["这是一条合成测试评论"]
    cookie_names = {c["name"] for c in server.cookies_set}
    assert {"z_c0", "d_c0", "_xsrf"} <= cookie_names
    dumped = json.dumps(result.to_dict(), ensure_ascii=False)
    assert "fake-z-c0" not in dumped
    assert "fake-xsrf" not in dumped


def test_post_pin_managed_browser_launches_and_closes(tmp_path, monkeypatch):
    fake_browser = _make_executable(tmp_path)
    fake_proc = FakeProcess()
    launched_args: dict[str, Any] = {}

    with MockWriteCDPServer() as server:
        monkeypatch.setattr(browser_login, "allocate_port", lambda: server.port)

        def fake_launch(
            browser: str, *, port: int, profile_dir: Path, url: str = "", headless: bool = False
        ) -> FakeProcess:
            launched_args.update(
                {"browser": browser, "port": port, "profile_dir": profile_dir, "url": url, "headless": headless}
            )
            return fake_proc

        monkeypatch.setattr(browser_login, "launch_browser", fake_launch)

        result = browser_write.post_pin(
            text="合成想法正文",
            credentials=Credentials(z_c0="fake-z-c0"),
            browser=str(fake_browser),
            profile_dir=tmp_path / "profile",
            timeout=5.0,
            poll_interval=0.01,
            headless=True,
        )

    assert result.confirmed is True
    assert result.cdp_mode == "managed"
    assert launched_args["headless"] is True
    assert fake_proc.terminated is True
    assert server.navigated_urls == ["https://www.zhihu.com/pins"]
    assert server.inserted_texts == ["合成想法正文"]


def test_cdp_write_aborts_on_unhuman_risk_control():
    with MockWriteCDPServer(
        final_url="https://www.zhihu.com/account/unhuman?type=1"
    ) as server:
        with pytest.raises(RiskControlError) as excinfo:
            browser_write.post_comment(
                target_type="article",
                target_id=6006,
                text="评论",
                cdp_url=f"http://127.0.0.1:{server.port}",
                timeout=5.0,
                poll_interval=0.01,
            )

    assert excinfo.value.exit_code == 4
    assert server.inserted_texts == []


def test_cdp_write_aborts_on_signin_redirect():
    with MockWriteCDPServer(final_url="https://www.zhihu.com/signin?next=%2Fpins") as server:
        with pytest.raises(AuthExpiredError) as excinfo:
            browser_write.post_pin(
                text="想法",
                cdp_url=f"http://127.0.0.1:{server.port}",
                timeout=5.0,
                poll_interval=0.01,
            )

    assert excinfo.value.exit_code == 3
    assert server.inserted_texts == []


def test_cdp_write_detects_risk_control_after_submit():
    with MockWriteCDPServer(risk_after_submit=True) as server:
        with pytest.raises(RiskControlError):
            browser_write.post_pin(
                text="想法",
                cdp_url=f"http://127.0.0.1:{server.port}",
                timeout=3.0,
                poll_interval=0.01,
            )


def test_cdp_write_raises_when_submit_not_confirmed():
    with MockWriteCDPServer(submit_clears_editor=False) as server:
        with pytest.raises(BrowserWriteError):
            browser_write.post_pin(
                text="想法",
                cdp_url=f"http://127.0.0.1:{server.port}",
                timeout=0.05,
                poll_interval=0.01,
            )


# --- CLI integration for comment & pin post --------------------------------


def test_cli_comment_and_pin_guards_and_dry_run(run_cli, monkeypatch, isolated_config):
    called = {"comment": 0, "pin": 0}
    monkeypatch.setattr(
        browser_write,
        "post_comment",
        lambda **kwargs: called.__setitem__("comment", called["comment"] + 1),
    )
    monkeypatch.setattr(
        browser_write,
        "post_pin",
        lambda **kwargs: called.__setitem__("pin", called["pin"] + 1),
    )

    # Without --dry-run or --yes -> CONFIRMATION_REQUIRED
    code, out, _ = run_cli("comment", "answer", "4004", "--text", "测试评论", "--json")
    assert code == 1
    assert _payload(out)["error"]["code"] == "CONFIRMATION_REQUIRED"

    code, out, _ = run_cli("pin", "post", "--text", "测试想法", "--json")
    assert code == 1
    assert _payload(out)["error"]["code"] == "CONFIRMATION_REQUIRED"

    # --dry-run (even combined with --yes) never invokes browser_write or writes rate-limit file
    code, out, _ = run_cli(
        "comment",
        "article",
        "https://zhuanlan.zhihu.com/p/6006",
        "--text",
        "测试评论",
        "--dry-run",
        "--yes",
        "--json",
    )
    payload = _payload(out)
    assert code == 0
    assert payload["data"]["dry_run"] is True
    assert payload["data"]["preview"]["protocol"] == "cdp"
    assert payload["data"]["preview"]["target_url"] == "https://zhuanlan.zhihu.com/p/6006"

    code, out, _ = run_cli("pin", "post", "--text", "测试想法", "--dry-run", "--json")
    payload = _payload(out)
    assert code == 0
    assert payload["command"] == "pin post"
    assert payload["data"]["preview"]["target_url"] == "https://www.zhihu.com/pins"

    assert called == {"comment": 0, "pin": 0}
    assert not (isolated_config / "write_rate_limit.json").exists()


def test_cli_comment_and_pin_execute_with_yes_and_content_rate_limit(
    run_cli, isolated_config
):
    ConfigStore(isolated_config).save(
        z_c0="fake-z-c0", d_c0="fake-d-c0", cookie_extra="_xsrf=fake-xsrf"
    )
    with MockWriteCDPServer() as server:
        code, out, err = run_cli(
            "comment",
            "answer",
            "4004",
            "--text",
            "CLI 端到端测试评论",
            "--cdp-url",
            f"http://127.0.0.1:{server.port}",
            "--yes",
            "--json",
        )
        payload = _payload(out)
        assert code == 0
        assert err == ""
        assert payload["data"]["executed"] is True
        assert payload["data"]["result"]["confirmed"] is True
        assert "fake-z-c0" not in out
        assert "fake-xsrf" not in out

        # Second content write immediately hits local content rate limit (30s)
        code2, out2, _ = run_cli(
            "pin",
            "post",
            "--text",
            "第二条太快了",
            "--cdp-url",
            f"http://127.0.0.1:{server.port}",
            "--yes",
            "--json",
        )
        payload2 = _payload(out2)
        assert code2 == 4
        assert payload2["error"]["code"] == "RATE_LIMITED"
        assert server.inserted_texts == ["CLI 端到端测试评论"]


def test_cli_comment_rejects_bad_timeout_and_empty_text(run_cli):
    code, out, _ = run_cli("comment", "answer", "4004", "--text", "ok", "--timeout", "0", "--dry-run", "--json")
    assert code == 1
    assert _payload(out)["error"]["code"] == "INVALID_ARGUMENT"

    code2, out2, _ = run_cli("pin", "post", "--text", "   ", "--dry-run", "--json")
    assert code2 == 1
    assert _payload(out2)["error"]["code"] == "INVALID_ARGUMENT"
