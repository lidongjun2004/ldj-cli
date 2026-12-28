"""Pure standard-library RFC 6455 codec, framing and client behaviour."""

from __future__ import annotations

import socket
import struct
import threading
from typing import Any

import pytest

from xhs_cli.cdp import (
    OP_BINARY,
    OP_CLOSE,
    OP_CONTINUATION,
    OP_PING,
    OP_PONG,
    OP_TEXT,
    Frame,
    WebSocketClient,
    WebSocketError,
    decode_frame,
    encode_frame,
    read_frame,
)


def attached_client(sock: socket.socket) -> WebSocketClient:
    """A client whose transport is an already connected socket pair end."""
    client = WebSocketClient("ws://127.0.0.1:9222/devtools/page/x")
    client.sock = sock
    return client


def test_encode_decode_small_frame_roundtrip() -> None:
    raw = encode_frame(OP_TEXT, b"hello", mask=False)
    frame, consumed = decode_frame(raw)
    assert consumed == len(raw)
    assert frame == Frame(fin=True, opcode=OP_TEXT, payload=b"hello", masked=False)
    assert raw[1] == 5


def test_encode_uses_16_bit_length() -> None:
    payload = b"x" * 200
    raw = encode_frame(OP_TEXT, payload, mask=False)
    assert raw[1] == 126
    assert struct.unpack("!H", raw[2:4])[0] == 200
    frame, _ = decode_frame(raw)
    assert frame.payload == payload


def test_encode_uses_64_bit_length() -> None:
    payload = b"y" * 70000
    raw = encode_frame(OP_BINARY, payload, mask=False)
    assert raw[1] == 127
    assert struct.unpack("!Q", raw[2:10])[0] == 70000
    frame, _ = decode_frame(raw)
    assert frame.opcode == OP_BINARY
    assert frame.payload == payload


def test_client_frames_are_masked_and_decoded_back() -> None:
    raw = encode_frame(OP_TEXT, b"masked payload", mask=True, mask_key=b"\x01\x02\x03\x04")
    assert raw[1] & 0x80
    assert raw[2:6] == b"\x01\x02\x03\x04"
    assert raw[6:] != b"masked payload"
    frame, _ = decode_frame(raw)
    assert frame.payload == b"masked payload"
    assert frame.masked is True


def test_mask_key_must_be_four_bytes() -> None:
    with pytest.raises(ValueError):
        encode_frame(OP_TEXT, b"x", mask=True, mask_key=b"123")


def test_decode_rejects_rsv_bits_and_truncated_frames() -> None:
    with pytest.raises(WebSocketError):
        decode_frame(b"\x40\x00")
    with pytest.raises(WebSocketError):
        decode_frame(b"\x81")
    with pytest.raises(WebSocketError):
        decode_frame(b"\x81\x05abc")
    with pytest.raises(WebSocketError):
        decode_frame(b"\x81\xfe\x00")


def test_decode_rejects_invalid_64_bit_length() -> None:
    raw = b"\x82\x7f" + struct.pack("!Q", 1 << 63)
    with pytest.raises(WebSocketError):
        decode_frame(raw)


def test_read_frame_reads_exact_frames_from_a_socket() -> None:
    left, right = socket.socketpair()
    try:
        right.sendall(
            encode_frame(OP_TEXT, b"a" * 300, mask=False) + encode_frame(OP_TEXT, b"b", mask=False)
        )
        assert read_frame(left).payload == b"a" * 300
        assert read_frame(left).payload == b"b"
    finally:
        left.close()
        right.close()


def test_read_frame_reads_masked_and_64_bit_frames() -> None:
    left, right = socket.socketpair()
    payload = b"z" * 70000

    def send() -> None:
        right.sendall(encode_frame(OP_TEXT, payload, mask=True))

    # The payload exceeds the socket buffer, so the writer must run concurrently.
    sender = threading.Thread(target=send, daemon=True)
    sender.start()
    try:
        frame = read_frame(left)
        assert frame.masked is True
        assert frame.payload == payload
    finally:
        sender.join(timeout=5)
        left.close()
        right.close()


def test_recv_text_reassembles_fragments() -> None:
    left, right = socket.socketpair()
    try:
        client = attached_client(left)
        right.sendall(encode_frame(OP_TEXT, b"hel", fin=False, mask=False))
        right.sendall(encode_frame(OP_CONTINUATION, b"lo", fin=True, mask=False))
        assert client.recv_text() == "hello"
    finally:
        left.close()
        right.close()


def test_recv_text_answers_ping_and_skips_pong() -> None:
    left, right = socket.socketpair()
    try:
        client = attached_client(left)
        right.sendall(encode_frame(OP_PING, b"ping", mask=False))
        right.sendall(encode_frame(OP_PONG, b"pong", mask=False))
        right.sendall(encode_frame(OP_TEXT, b"payload", mask=False))
        assert client.recv_text() == "payload"
        reply = read_frame(right)
        assert reply.opcode == OP_PONG
        assert reply.payload == b"ping"
    finally:
        left.close()
        right.close()


def test_recv_text_raises_on_close_frame() -> None:
    left, right = socket.socketpair()
    try:
        client = attached_client(left)
        right.sendall(encode_frame(OP_CLOSE, b"\x03\xe8", mask=False))
        with pytest.raises(WebSocketError):
            client.recv_text()
        assert client.closed is True
    finally:
        left.close()
        right.close()


def test_recv_text_rejects_binary_continuation_and_overlap() -> None:
    left, right = socket.socketpair()
    try:
        client = attached_client(left)
        right.sendall(encode_frame(OP_BINARY, b"bin", mask=False))
        with pytest.raises(WebSocketError):
            client.recv_text()
    finally:
        left.close()
        right.close()

    left, right = socket.socketpair()
    try:
        client = attached_client(left)
        right.sendall(encode_frame(OP_CONTINUATION, b"orphan", fin=True, mask=False))
        with pytest.raises(WebSocketError):
            client.recv_text()
    finally:
        left.close()
        right.close()

    left, right = socket.socketpair()
    try:
        client = attached_client(left)
        right.sendall(encode_frame(OP_TEXT, b"one", fin=False, mask=False))
        right.sendall(encode_frame(OP_TEXT, b"two", fin=True, mask=False))
        with pytest.raises(WebSocketError):
            client.recv_text()
    finally:
        left.close()
        right.close()


def test_send_and_receive_without_connection_raise() -> None:
    client = WebSocketClient("ws://127.0.0.1:9222/x")
    with pytest.raises(WebSocketError):
        client.send_text("x")
    with pytest.raises(WebSocketError):
        client.recv_frame()


def test_close_is_safe_without_connection() -> None:
    client = WebSocketClient("ws://127.0.0.1:9222/x")
    client.close()
    client.close()
    assert client.closed is True


def test_non_loopback_and_non_ws_urls_are_refused() -> None:
    with pytest.raises(WebSocketError):
        WebSocketClient("ws://example.com:9222/x").connect()
    with pytest.raises(WebSocketError):
        WebSocketClient("wss://127.0.0.1:9222/x").connect()


def test_connect_to_closed_port_raises(closed_port: int) -> None:
    with pytest.raises(WebSocketError):
        WebSocketClient(f"ws://127.0.0.1:{closed_port}/x", timeout=2).connect()


def test_handshake_succeeds_against_mock_server(mock_cdp: Any) -> None:
    server = mock_cdp()
    client = WebSocketClient(f"ws://127.0.0.1:{server.port}/devtools/page/TARGET0001", timeout=5)
    client.connect()
    try:
        assert client.sock is not None
        client.send_text("ping-text")
    finally:
        client.close()


def test_handshake_rejection_raises(mock_cdp: Any) -> None:
    server = mock_cdp(handshake_status="400 Bad Request")
    client = WebSocketClient(f"ws://127.0.0.1:{server.port}/devtools/page/x", timeout=5)
    with pytest.raises(WebSocketError):
        client.connect()
