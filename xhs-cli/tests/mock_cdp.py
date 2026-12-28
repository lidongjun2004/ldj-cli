"""Local mock Chrome DevTools endpoint: HTTP discovery plus a WebSocket page target.

The frame reader and the handshake accept key are implemented independently of
xhs_cli.cdp so that the interop tests exercise the real wire format.
"""

from __future__ import annotations

import base64
import hashlib
import json
import socketserver
import struct
import threading
import urllib.parse
from collections.abc import Callable
from typing import Any

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OP_CONTINUATION = 0x0
OP_TEXT = 0x1
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA


def _read_exact(sock: Any, size: int) -> bytes:
    chunks: list[bytes] = []
    received = 0
    while received < size:
        chunk = sock.recv(size - received)
        if not chunk:
            raise ConnectionError("socket closed")
        chunks.append(chunk)
        received += len(chunk)
    return b"".join(chunks)


def read_client_frame(sock: Any) -> tuple[bool, int, bytes]:
    """Server-side frame reader; client frames are masked."""
    head = _read_exact(sock, 2)
    fin = bool(head[0] & 0x80)
    opcode = head[0] & 0x0F
    masked = bool(head[1] & 0x80)
    length = head[1] & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", _read_exact(sock, 2))
    elif length == 127:
        (length,) = struct.unpack("!Q", _read_exact(sock, 8))
    key = _read_exact(sock, 4) if masked else b""
    payload = _read_exact(sock, length) if length else b""
    if masked:
        payload = bytes(byte ^ key[index % 4] for index, byte in enumerate(payload))
    return fin, opcode, payload


def server_frame(opcode: int, payload: bytes, *, fin: bool = True) -> bytes:
    """Encode one unmasked server frame."""
    header = bytearray()
    header.append((0x80 if fin else 0x00) | (opcode & 0x0F))
    length = len(payload)
    if length < 126:
        header.append(length)
    elif length <= 0xFFFF:
        header.append(126)
        header += struct.pack("!H", length)
    else:
        header.append(127)
        header += struct.pack("!Q", length)
    return bytes(header) + payload


class MockCDPServer:
    """Threaded loopback server speaking just enough CDP for the client under test."""

    def __init__(
        self,
        *,
        evaluate: Callable[[str], Any] | None = None,
        targets: list[dict[str, Any]] | None = None,
        fragment: bool = False,
        send_ping: bool = False,
        reject_new_target: bool = False,
        handshake_status: str = "101 Switching Protocols",
        port: int = 0,
    ) -> None:
        self.evaluate = evaluate or (lambda expression: "")
        self.requested_port = port
        self.targets: list[dict[str, Any]] = list(targets or [])
        self.fragment = fragment
        self.send_ping = send_ping
        self.reject_new_target = reject_new_target
        self.handshake_status = handshake_status
        self.messages: list[dict[str, Any]] = []
        self.http_requests: list[tuple[str, str]] = []
        self.version_payload: dict[str, Any] = {
            "Browser": "MockChrome/1.2.3",
            "Protocol-Version": "1.3",
            "webSocketDebuggerUrl": "",
        }
        self._lock = threading.Lock()
        self._server: socketserver.ThreadingTCPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    # ------------------------------------------------------------- lifecycle

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> MockCDPServer:
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:  # noqa: D102 - exercised through the server
                outer._handle(self)

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = Server(("127.0.0.1", self.requested_port), Handler)
        self.port = self._server.server_address[1]
        self.version_payload["webSocketDebuggerUrl"] = (
            f"ws://127.0.0.1:{self.port}/devtools/browser/mock"
        )
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def __enter__(self) -> MockCDPServer:
        return self.start()

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    # -------------------------------------------------------------- requests

    def methods(self) -> list[str]:
        with self._lock:
            return [str(message.get("method") or "") for message in self.messages]

    def params_for(self, method: str) -> list[dict[str, Any]]:
        with self._lock:
            return [
                dict(message.get("params") or {})
                for message in self.messages
                if message.get("method") == method
            ]

    def _make_target(self, url: str) -> dict[str, Any]:
        with self._lock:
            index = len(self.targets) + 1
        target_id = f"TARGET{index:04d}"
        return {
            "id": target_id,
            "type": "page",
            "title": "mock page",
            "url": url,
            "webSocketDebuggerUrl": f"ws://127.0.0.1:{self.port}/devtools/page/{target_id}",
        }

    def _handle(self, handler: socketserver.StreamRequestHandler) -> None:
        request_line = handler.rfile.readline().decode("latin-1").strip()
        if not request_line:
            return
        parts = request_line.split(" ")
        if len(parts) < 2:
            return
        method, path = parts[0], parts[1]
        headers: dict[str, str] = {}
        while True:
            line = handler.rfile.readline().decode("latin-1")
            if line in ("\r\n", "\n", ""):
                break
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        with self._lock:
            self.http_requests.append((method, path))
        if headers.get("upgrade", "").lower() == "websocket":
            self._handle_ws(handler, headers)
        else:
            self._handle_http(handler, method, path)

    @staticmethod
    def _send_json(handler: socketserver.StreamRequestHandler, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        reason = {200: "OK", 404: "Not Found", 405: "Method Not Allowed"}.get(status, "OK")
        head = (
            f"HTTP/1.1 {status} {reason}\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        )
        handler.wfile.write(head.encode("latin-1") + body)
        handler.wfile.flush()

    def _handle_http(self, handler: socketserver.StreamRequestHandler, method: str, path: str) -> None:
        route = path.split("?", 1)[0]
        if route == "/json/version":
            self._send_json(handler, 200, self.version_payload)
        elif route == "/json/list":
            with self._lock:
                payload = [dict(item) for item in self.targets]
            self._send_json(handler, 200, payload)
        elif route == "/json/new":
            if self.reject_new_target or method not in ("PUT", "GET"):
                self._send_json(handler, 405, {"error": "method not allowed"})
                return
            query = path.split("?", 1)[1] if "?" in path else ""
            target = self._make_target(urllib.parse.unquote(query))
            with self._lock:
                self.targets.append(target)
            self._send_json(handler, 200, target)
        elif route.startswith("/json/close/"):
            target_id = route.rsplit("/", 1)[-1]
            with self._lock:
                self.targets = [item for item in self.targets if item.get("id") != target_id]
            body = b"Target is closing"
            head = (
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: text/plain\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n"
            )
            handler.wfile.write(head.encode("latin-1") + body)
            handler.wfile.flush()
        else:
            self._send_json(handler, 404, {"error": "not found"})

    def _handle_ws(self, handler: socketserver.StreamRequestHandler, headers: dict[str, str]) -> None:
        key = headers.get("sec-websocket-key", "")
        accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode()
        if not self.handshake_status.startswith("101"):
            body = b"handshake refused"
            head = (
                f"HTTP/1.1 {self.handshake_status}\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n"
            )
            handler.wfile.write(head.encode("latin-1") + body)
            handler.wfile.flush()
            return
        response = (
            f"HTTP/1.1 {self.handshake_status}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        )
        handler.wfile.write(response.encode("latin-1"))
        handler.wfile.flush()

        sock = handler.connection
        while True:
            try:
                _fin, opcode, payload = read_client_frame(sock)
            except (ConnectionError, OSError, struct.error):
                return
            if opcode == OP_CLOSE:
                with_suppress(sock, server_frame(OP_CLOSE, payload[:2]))
                return
            if opcode == OP_PING:
                with_suppress(sock, server_frame(OP_PONG, payload))
                continue
            if opcode != OP_TEXT:
                continue
            try:
                message = json.loads(payload.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            with self._lock:
                self.messages.append(message)
            self._send_ws(sock, self._dispatch(message))

    def _send_ws(self, sock: Any, reply: dict[str, Any]) -> None:
        text = json.dumps(reply, ensure_ascii=False).encode("utf-8")
        if self.send_ping:
            sock.sendall(server_frame(OP_PING, b"ping"))
        if self.fragment:
            middle = max(1, len(text) // 2)
            sock.sendall(server_frame(OP_TEXT, text[:middle], fin=False))
            sock.sendall(server_frame(OP_CONTINUATION, text[middle:], fin=True))
        else:
            sock.sendall(server_frame(OP_TEXT, text))

    def _dispatch(self, message: dict[str, Any]) -> dict[str, Any]:
        method = str(message.get("method") or "")
        params = message.get("params") or {}
        message_id = message.get("id")
        if method == "Runtime.evaluate":
            expression = str(params.get("expression") or "")
            try:
                value = self.evaluate(expression)
            except Exception as exc:  # noqa: BLE001 - surfaced to the client as a CDP error
                return {"id": message_id, "error": {"code": -32000, "message": str(exc)}}
            kind = "string" if isinstance(value, str) else "object"
            return {"id": message_id, "result": {"result": {"type": kind, "value": value}}}
        if method == "Page.navigate":
            return {"id": message_id, "result": {"frameId": "FRAME", "loaderId": "LOADER"}}
        if method in (
            "Input.dispatchKeyEvent",
            "Input.dispatchMouseEvent",
            "Input.insertText",
            "DOM.enable",
            "DOM.setFileInputFiles",
            "Page.enable",
            "Page.disable",
            "Page.getFrameTree",
            "Target.activateTarget",
            "Target.attachToTarget",
        ):
            return {"id": message_id, "result": {}}
        if method == "DOM.getDocument":
            return {"id": message_id, "result": {"root": {"nodeId": 1}}}
        if method == "DOM.querySelector":
            selector = str(params.get("selector") or "")
            node_id = 42 if selector else 0
            return {"id": message_id, "result": {"nodeId": node_id}}
        if method == "Target.createTarget":
            target = self._make_target(str(params.get("url") or ""))
            with self._lock:
                self.targets.append(target)
            return {"id": message_id, "result": {"targetId": target["id"]}}
        if method == "Target.closeTarget":
            target_id = str(params.get("targetId") or "")
            with self._lock:
                self.targets = [item for item in self.targets if item.get("id") != target_id]
            return {"id": message_id, "result": {}}
        if method == "Target.getTargets":
            with self._lock:
                infos = [dict(item) for item in self.targets]
            return {"id": message_id, "result": {"targetInfos": infos}}
        return {
            "id": message_id,
            "error": {"code": -32601, "message": f"'{method}' wasn't found"},
        }


def with_suppress(sock: Any, data: bytes) -> None:
    """Best-effort send used while closing a connection."""
    try:
        sock.sendall(data)
    except OSError:
        pass
