"""Tests for dual-route transport, domain routing table, TLS verify and auto-reauth."""

from __future__ import annotations

import ssl

import pytest

from buaa_cli.config import ConfigStore, CookieRecord, DualSlotSession
from buaa_cli.errors import AuthRequiredError, InvalidArgumentError, NetworkError, VpnRequiredError
from buaa_cli.transport import BuaaTransport, build_ssl_context, resolve_route_for_host
from tests.conftest import MockTransportFactory, make_response


def test_truststore_ssl_context_strict_verify() -> None:
    ctx = build_ssl_context()
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True


def test_domain_routing_table() -> None:
    # DIRECT_ONLY hosts always direct, reject explicit webvpn
    assert resolve_route_for_host("bhpan.buaa.edu.cn", requested="auto", has_webvpn_ticket=True) == "direct"
    assert resolve_route_for_host("space.lib.buaa.edu.cn", requested="auto", has_webvpn_ticket=True) == "direct"
    with pytest.raises(InvalidArgumentError):
        resolve_route_for_host("bhpan.buaa.edu.cn", requested="webvpn", has_webvpn_ticket=True)

    # Intranet hosts auto-switch to webvpn when ticket present
    assert resolve_route_for_host("judge.buaa.edu.cn", requested="auto", has_webvpn_ticket=True) == "webvpn"
    assert resolve_route_for_host("chaxun.icw.buaa.edu.cn", requested="auto", has_webvpn_ticket=True) == "webvpn"
    assert resolve_route_for_host("judge.buaa.edu.cn", requested="auto", has_webvpn_ticket=False) == "direct"

    # Regular public campus hosts default direct unless forced
    assert resolve_route_for_host("spoc.buaa.edu.cn", requested="auto", has_webvpn_ticket=True) == "direct"
    assert resolve_route_for_host("spoc.buaa.edu.cn", requested="webvpn", has_webvpn_ticket=True) == "webvpn"


def test_intranet_off_campus_without_vpn_raises_vpn_required(tmp_store: ConfigStore) -> None:
    session = DualSlotSession(
        direct=[CookieRecord(name="CASTGC", value="TGT-ONLY", domain="sso.buaa.edu.cn")]
    )

    def _fail_direct(**_kwargs: object) -> object:
        raise NetworkError("connection timed out")

    tr = BuaaTransport(store=tmp_store, session=session, route="auto", raw_sender=_fail_direct)  # type: ignore[arg-type]
    with pytest.raises(VpnRequiredError) as exc_info:
        tr.request("GET", "https://judge.buaa.edu.cn/courselist.jsp")
    assert exc_info.value.exit_code == 4


def test_cas_activate_triggers_silent_reauth_once(tmp_store: ConfigStore) -> None:
    session = DualSlotSession()
    attempts = {"reauth": 0}

    def _reauth(tr: BuaaTransport) -> bool:
        attempts["reauth"] += 1
        tr.session.upsert("direct", CookieRecord(name="CASTGC", value="TGT-RENEWED", domain="sso.buaa.edu.cn"))
        return True

    tr = BuaaTransport(
        store=tmp_store,
        session=session,
        route="direct",
        reauth_callback=_reauth,
        raw_sender=lambda **kw: make_response("https://byxt.buaa.edu.cn/jwapp/sys/homeapp/index.do", text="ok"),
    )
    resp = tr.cas_activate("https://byxt.buaa.edu.cn/jwapp/sys/homeapp/index.do")
    assert attempts["reauth"] == 1
    assert resp.status == 200


def test_require_auth_without_castgc_raises_exit_3(tmp_store: ConfigStore) -> None:
    tr = BuaaTransport(store=tmp_store, session=DualSlotSession(), route="direct")
    with pytest.raises(AuthRequiredError) as exc_info:
        tr.require_auth()
    assert exc_info.value.exit_code == 3


def test_webvpn_redirect_unwraps_correctly(transport_factory: MockTransportFactory) -> None:
    seen: list[str] = []

    def _handler(req: dict) -> object:
        seen.append(req["url"])
        if len(seen) == 1:
            return make_response(
                req["url"],
                status=302,
                route="webvpn",
                headers={"Location": "/https/77726476706e69737468656265737421f2ee4a9f69327d517f468ca88d1b203b/done"},
            )
        return make_response(req["url"], route="webvpn", json_data={"ok": True})

    tr = transport_factory.build(_handler, route="webvpn")
    resp = tr.request("GET", "https://judge.buaa.edu.cn/start")
    assert resp.status == 200
    assert resp.logical_url == "https://bykc.buaa.edu.cn/done"


def test_cas_activate_intranet_host_uses_direct_sso_then_webvpn(
    transport_factory: MockTransportFactory,
) -> None:
    calls: list[tuple[str, str]] = []

    def _handler(req: dict) -> object:
        calls.append((req["route"], req["logical_url"]))
        if "sso.buaa.edu.cn/login" in req["logical_url"]:
            return make_response(
                req["url"],
                status=302,
                route=req["route"],
                headers={"Location": "https://judge.buaa.edu.cn/?ticket=ST-MOCK"},
            )
        return make_response(req["url"], route=req["route"], text="ok")

    tr = transport_factory.build(_handler, route="auto")
    resp = tr.cas_activate("https://judge.buaa.edu.cn/")
    assert resp.status == 200
    assert calls[0][0] == "direct"
    assert "sso.buaa.edu.cn/login" in calls[0][1]
    assert calls[1][0] == "webvpn"
    assert "judge.buaa.edu.cn/?ticket=ST-MOCK" in calls[1][1]
