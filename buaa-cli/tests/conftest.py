"""Shared synthetic fixtures for buaa-cli tests (zero real credentials or personal paths)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from buaa_cli.config import ConfigStore, CookieRecord, DualSlotSession
from buaa_cli.crypto import from_webvpn_url
from buaa_cli.transport import BuaaTransport, HttpResponse


@pytest.fixture()
def tmp_store(tmp_path: Path) -> ConfigStore:
    return ConfigStore(tmp_path / "buaa-config")


@pytest.fixture()
def fake_session() -> DualSlotSession:
    return DualSlotSession(
        direct=[
            CookieRecord(name="CASTGC", value="TGT-SYNTHETIC-DIRECT", domain="sso.buaa.edu.cn", http_only=True),
        ],
        webvpn=[
            CookieRecord(name="CASTGC", value="TGT-SYNTHETIC-VPN", domain="sso.buaa.edu.cn", http_only=True),
            CookieRecord(
                name="wengine_vpn_ticketd_buaa_edu_cn",
                value="VPN-SYNTHETIC-TICKET",
                domain="d.buaa.edu.cn",
                http_only=True,
            ),
        ],
        username="SYNTH0001",
        auth_mode="synthetic_test",
    )


def make_response(
    url: str,
    *,
    status: int = 200,
    json_data: Any = None,
    text: str | None = None,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    route: str = "direct",
    logical_url: str | None = None,
) -> HttpResponse:
    if body is not None:
        raw = body
    elif json_data is not None:
        raw = json.dumps(json_data, ensure_ascii=False).encode("utf-8")
    elif text is not None:
        raw = text.encode("utf-8")
    else:
        raw = b""
    logical = logical_url or (from_webvpn_url(url) if route == "webvpn" else url)
    return HttpResponse(
        status=status,
        url=url,
        logical_url=logical,
        headers=headers or {},
        body=raw,
        route=route,
    )


class MockTransportFactory:
    """Helper to build a BuaaTransport backed by a deterministic callback."""

    def __init__(self, store: ConfigStore, session: DualSlotSession) -> None:
        self.store = store
        self.session = session
        self.calls: list[dict[str, Any]] = []

    def build(
        self,
        handler: Callable[[dict[str, Any]], HttpResponse],
        *,
        route: str = "auto",
    ) -> BuaaTransport:
        def _sender(
            *,
            method: str,
            url: str,
            route: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> HttpResponse:
            rec = {
                "method": method,
                "url": url,
                "logical_url": from_webvpn_url(url) if route == "webvpn" else url,
                "route": route,
                "headers": dict(headers),
                "body": body,
                "timeout": timeout,
            }
            self.calls.append(rec)
            return handler(rec)

        return BuaaTransport(
            store=self.store,
            session=self.session,
            route=route,
            raw_sender=_sender,
        )


@pytest.fixture()
def transport_factory(tmp_store: ConfigStore, fake_session: DualSlotSession) -> MockTransportFactory:
    return MockTransportFactory(tmp_store, fake_session)
