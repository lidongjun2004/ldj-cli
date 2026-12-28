"""Tests for write-operation safety guards (--dry-run / --yes) and campus modules."""

from __future__ import annotations

import base64
import json
from datetime import datetime
from pathlib import Path

import pytest

from buaa_cli.config import ConfigStore, CookieRecord
from buaa_cli.crypto import _aes_ecb_encrypt
from buaa_cli.errors import InvalidArgumentError, WriteConfirmationError
from buaa_cli.formatting import CST
from buaa_cli.services import (
    bhpan,
    boya,
    bus,
    digest,
    dorm,
    evaluation,
    finance,
    gateway,
    iclass,
    library,
    notices,
    portal,
    spoc,
    venue,
    xk,
    ygdk,
)
from tests.conftest import MockTransportFactory, make_response


def test_all_write_operations_block_without_yes_and_preview_on_dry_run(
    transport_factory: MockTransportFactory,
    tmp_path: Path,
) -> None:
    """Every mutating operation must block (exit 2) without --yes and make zero network calls on --dry-run."""
    tr = transport_factory.build(lambda r: make_response(r["url"], status=500))
    dummy_file = tmp_path / "sample.txt"
    dummy_file.write_text("hello buaa", encoding="utf-8")

    invocations = [
        lambda **kw: boya.enroll_boya_course(tr, course_id=101, **kw),
        lambda **kw: boya.drop_boya_course(tr, course_id=101, **kw),
        lambda **kw: xk.select_xk_course(tr, clazz_id="JXB1", secret_val="sec", **kw),
        lambda **kw: xk.drop_xk_course(tr, clazz_id="JXB1", secret_val="sec", **kw),
        lambda **kw: evaluation.submit_evaluation(
            tr, task_id="R1", questionnaire_id="W1", teacher_id="T1", course_code="C1", score_level="good", **kw
        ),
        lambda **kw: spoc.submit_spoc_homework(
            tr, course_id="K1", homework_id="H1", file_id="F1", file_name="a.pdf", **kw
        ),
        lambda **kw: library.reserve_library_seat(tr, seat_id="S1", segment="SEG1", day="2026-12-29", **kw),
        lambda **kw: library.cancel_library_reservation(tr, reservation_id="RES1", **kw),
        lambda **kw: venue.book_venue(
            tr, site_id="1", space_id="2", time_ids=["10"], date_str="2026-12-29", phone="00000000000", **kw
        ),
        lambda **kw: venue.cancel_venue_order(tr, order_id=99, **kw),
        lambda **kw: bhpan.bhpan_mkdir(tr, parent_docid="gns://root", name="notes", **kw),
        lambda **kw: bhpan.bhpan_upload(tr, local_path=dummy_file, parent_docid="gns://root", **kw),
        lambda **kw: gateway.gateway_login(tr, username="SYNTH", password="pw", **kw),
        lambda **kw: gateway.gateway_logout(tr, username="SYNTH", **kw),
    ]

    for call in invocations:
        with pytest.raises(WriteConfirmationError) as exc_info:
            call(dry_run=False, yes=False)
        assert exc_info.value.exit_code == 2

        preview = call(dry_run=True, yes=False)
        assert preview["dry_run"] is True
        assert preview["executed"] is False

    # Zero HTTP requests should have fired for any blocked or dry-run invocation
    assert len(transport_factory.calls) == 0


def test_evaluation_perfect_requires_comment_length(transport_factory: MockTransportFactory) -> None:
    tr = transport_factory.build(lambda r: make_response(r["url"]))
    with pytest.raises(InvalidArgumentError):
        evaluation.submit_evaluation(
            tr,
            task_id="R1",
            questionnaire_id="W1",
            teacher_id="T1",
            course_code="C1",
            score_level="perfect",
            comment="太短",
            dry_run=True,
        )


def test_boya_write_confirmed_and_encrypted_roundtrip(
    transport_factory: MockTransportFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixed_key = b"1234567890abcdef"
    orig_encrypt = boya.boya_encrypt_request

    def _patched_encrypt(payload: dict) -> tuple[str, str, str, bytes]:
        return orig_encrypt(payload, aes_key=fixed_key)

    monkeypatch.setattr(boya, "boya_encrypt_request", _patched_encrypt)

    def _handler(req: dict) -> object:
        if "sso.buaa.edu.cn/login" in req["logical_url"]:
            return make_response("https://bykc.buaa.edu.cn/cas-login?token=BOYA_TOK", text="ok")
        if req["logical_url"].endswith("/choseCourse"):
            assert req["headers"].get("Authtoken") == "BOYA_TOK"
            assert req["headers"].get("Ak") and req["headers"].get("Sk")
            resp_plain = json.dumps({"status": "0", "data": {"courseCurrentCount": 25}}).encode("utf-8")
            ct_b64 = base64.b64encode(_aes_ecb_encrypt(resp_plain, fixed_key)).decode("ascii")
            return make_response(req["logical_url"], text=json.dumps(ct_b64))
        return make_response(req["logical_url"], status=404)

    tr = transport_factory.build(_handler)
    res = boya.enroll_boya_course(tr, course_id=555, yes=True)
    assert res["executed"] is True
    assert res["response"]["courseCurrentCount"] == 25


def test_finance_incomes_lsh_incremental_dedup(
    transport_factory: MockTransportFactory,
    tmp_store: ConfigStore,
) -> None:
    def _handler(req: dict) -> object:
        url = req["logical_url"]
        if "sso.buaa.edu.cn/login" in url:
            return make_response("http://icw.buaa.edu.cn/Newindex.aspx", route=req["route"], text="ok")
        if "jump.aspx" in url:
            return make_response(
                url,
                status=302,
                route=req["route"],
                headers={"Location": "https://chaxun.icw.buaa.edu.cn/?Userid=U1&Cypt=C1&Stamp=S1"},
            )
        if "api-zhcx/login" in url:
            return make_response(url, route=req["route"], json_data={"code": 200, "data": {"token": "JWT_FIN"}})
        if "getStudentSRCX" in url:
            return make_response(
                url,
                route=req["route"],
                json_data={
                    "code": 200,
                    "data": {
                        "total": 2,
                        "mx": [
                            {"lsh": "LSH001", "ffxm": "助研津贴", "sfje": "1200.00", "lrrq": "2026-12-25"},
                            {"lsh": "LSH002", "ffxm": "学业奖学金", "sfje": "3000.00", "lrrq": "2026-12-28"},
                        ],
                    },
                },
            )
        return make_response(url, status=404)

    tr = transport_factory.build(_handler)
    first = finance.fetch_finance_incomes(tr, store=tmp_store, only_new=True)
    assert first["new_count"] == 2
    assert first["items"][0]["lsh"] == "LSH001"

    second = finance.fetch_finance_incomes(tr, store=tmp_store, only_new=True)
    assert second["total_count"] == 2
    assert second["new_count"] == 0
    assert second["items"] == []


def test_dorm_meter_matching_and_reading(transport_factory: MockTransportFactory) -> None:
    def _handler(req: dict) -> object:
        if "QueryIdData" in req["url"]:
            return make_response(
                req["url"],
                json_data=[
                    {"id": "1001", "name": "沙河1号楼101[照明]", "building": "1号楼", "room": "101", "address": "沙河1号楼101"},
                    {"id": "1002", "name": "沙河错录", "building": "1号楼", "room": "101", "address": "沙河1号楼999"},
                ],
            )
        if "/BuaaPay/Meter" in req["url"]:
            return make_response(
                req["url"],
                json_data={"id": "1001", "meterNo": "M1001", "address": "沙河1号楼101", "remain": 15.5, "price": 0.4883, "readingTime": "2026-12-29 00:10"},
            )
        return make_response(req["url"], status=404)

    tr = transport_factory.build(_handler)
    res = dorm.query_electricity(tr, campus="shahe", building="1号楼", room="101")
    # Address mismatch entry (1002) must be rejected to prevent reading wrong dorm meter
    assert res["matched_count"] == 1
    assert res["meters"][0]["estimated_yuan"] == 7.57
    assert res["meters"][0]["low_power_warning"] is True


def test_dorm_meter_suffix_and_campus_only_html(transport_factory: MockTransportFactory) -> None:
    from buaa_cli.errors import VpnRequiredError

    def _handler(req: dict) -> object:
        if "xylktsd.buaa.edu.cn" in req["url"]:
            return make_response(req["url"], text="<html><body><h1>请在校园网环境下访问</h1></body></html>")
        if "QueryIdData" in req["url"]:
            return make_response(
                req["url"],
                json_data=[
                    {
                        "id": "40890",
                        "name": "1公寓北楼-1-101",
                        "campus": "学院路校区",
                        "building": "1公寓北楼",
                        "room": "101",
                        "address": "1公寓北楼-1-101[照明]",
                    },
                    {
                        "id": "40371",
                        "name": "1公寓北楼-1-101",
                        "campus": "学院路校区",
                        "building": "1公寓北楼",
                        "room": "101",
                        "address": "1公寓北楼-1-101[空调]",
                    },
                ],
            )
        if "/BuaaPay/Meter" in req["url"]:
            return make_response(
                req["url"],
                json_data={"id": "40890", "meterNo": "*9659", "address": "1公寓北楼-1-101[照明]", "remain": 62.0, "price": 0.48, "readingTime": "2026-12-28T00:00:00"},
            )
        return make_response(req["url"], status=404)

    tr = transport_factory.build(_handler)
    res = dorm.query_electricity(tr, campus="xueyuanlu", building="1公寓北楼", room="101")
    assert res["matched_count"] == 2
    assert len(res["warnings"]) == 1
    assert "xylktsd.buaa.edu.cn" in res["warnings"][0]

    with pytest.raises(VpnRequiredError):
        dorm.query_electricity(tr, campus="xueyuanlu", host="xylktsd.buaa.edu.cn", list_buildings=True)


def test_gateway_login_guard_before_password(transport_factory: MockTransportFactory) -> None:
    tr = transport_factory.build(lambda req: make_response(req["url"], status=200))
    with pytest.raises(WriteConfirmationError):
        gateway.gateway_login(tr, username="23371100", password="", dry_run=False, yes=False)


def test_portal_metrics_and_notices(transport_factory: MockTransportFactory) -> None:
    def _handler(req: dict) -> object:
        if "it.buaa.edu.cn" in req["url"]:
            return make_response(
                req["url"],
                json_data={
                    "e": 0,
                    "d": {
                        "info": {"name": "测试同学", "xgh": "SYNTH0001", "depart": "计算机学院"},
                        "items": [
                            {"key": "card.balance", "value": 86.5, "unit": "元"},
                            {"key": "net.netFee", "value": 30.0, "unit": "元"},
                            {"key": "mail.unread", "value": 3, "unit": "封"},
                            {"key": "book.bookNum", "value": 1, "unit": "本"},
                            {"key": "wangPan.wangPan", "value": "95.2GB", "unit": ""},
                        ],
                    },
                },
            )
        if "jiaowu.buaa.edu.cn" in req["logical_url"]:
            return make_response(
                req["url"],
                text='<li><span>2026-12-28</span><a href="info/1021/9999.htm">关于 2026 秋季学期期末考试安排的通知</a></li>',
            )
        return make_response(req["url"], status=404)

    tr = transport_factory.build(_handler)
    pm = portal.fetch_portal_metrics(tr)
    assert pm["metrics"]["card_balance"]["value"] == 86.5
    assert pm["metrics"]["mail_unread"]["value"] == 3

    nt = notices.fetch_notices(tr, source="jiaowu", limit=5)
    assert nt["count"] == 1
    assert nt["items"][0]["date"] == "2026-12-28"

    # Verify DD YYYY.MM date format used by news.buaa.edu.cn
    news_items = notices.parse_notice_list(
        '<a href="info/1002/70731.htm">28 2026.12 综合新闻 示例标题测试</a>',
        base_url="https://news.buaa.edu.cn/",
        source="news",
    )
    assert len(news_items) == 1
    assert news_items[0]["date"] == "2026-12-28"


def test_iclass_ygdk_bus_readonly_and_bhpan_mkdir(transport_factory: MockTransportFactory) -> None:
    # 1. iClass read-only with 8346 WebVPN deadlock recovery
    iclass_step = {"8346": 0}

    def _iclass_handler(req: dict) -> object:
        url = req["logical_url"]
        if ":8346" in url:
            iclass_step["8346"] += 1
            if iclass_step["8346"] == 1:
                return make_response(req["url"], route="webvpn", status=200, text="<html>vue spa</html>")
            return make_response(
                req["url"],
                route="webvpn",
                logical_url="https://iclass.buaa.edu.cn:8346/?loginName=ENC_USER&type=jumpMyCenter",
            )
        if "get_timestamp.action" in url:
            return make_response(req["url"], route="webvpn", json_data={"STATUS": "0"})
        if "login.action" in url:
            return make_response(req["url"], route="webvpn", json_data={"STATUS": "0", "result": {"id": "U9", "sessionId": "SID9"}})
        if "get_stu_course_sched.action" in url:
            return make_response(
                req["url"],
                route="webvpn",
                json_data={
                    "STATUS": "0",
                    "result": [
                        {"id": "S1", "courseName": "软件工程", "classBeginTime": "08:00", "classEndTime": "09:35", "signStatus": 1},
                        {"id": "S2", "courseName": "编译技术", "classBeginTime": "14:00", "classEndTime": "15:35", "signStatus": 0},
                    ],
                },
            )
        return make_response(req["url"], status=404)

    tr_ic = transport_factory.build(_iclass_handler, route="auto")
    ic = iclass.fetch_iclass_today(tr_ic, date_str="2026-12-29")
    assert ic["read_only"] is True
    assert ic["signed_count"] == 1 and ic["unsigned_count"] == 1
    assert iclass_step["8346"] == 2  # Verified deadlock recovery executed

    # 2. YGDK read-only overview & records
    def _ygdk_handler(req: dict) -> object:
        url = req["logical_url"]
        if "uc/api/oauth/index" in url:
            return make_response("https://ygdk.buaa.edu.cn/#/home?code=YGDK_CODE", text="ok")
        if "campusAppLogin" in url:
            return make_response(url, json_data={"code": 1, "result": {"uid": 88, "token": "YG_TOK"}})
        if "Classify/getList" in url:
            return make_response(url, json_data={"code": 1, "result": {"list": [{"classify_id": 7, "name": "阳光体育"}]}})
        if "Item/getList" in url:
            return make_response(url, json_data={"code": 1, "result": {"list": [{"id": 1, "name": "校园跑"}]}})
        if "getSummary" in url:
            return make_response(url, json_data={"code": 1, "result": {"completed": 18, "target": 24}})
        if "Clockin/getList" in url:
            return make_response(url, json_data={"code": 1, "result": {"total": 1, "list": [{"id": 501, "item_name": "校园跑", "place": "沙河操场", "create_time": "2026-12-27 17:00", "status": 1}]}})
        return make_response(url, status=404)

    tr_yg = transport_factory.build(_ygdk_handler)
    ov = ygdk.fetch_ygdk_overview(tr_yg)
    assert ov["read_only"] is True and ov["summary"]["completed"] == 18
    recs = ygdk.fetch_ygdk_records(tr_yg)
    assert recs["count"] == 1 and recs["records"][0]["valid"] is True

    # 3. Bus timetable read-only
    fixed_dt = datetime(2026, 12, 29, 8, 10, tzinfo=CST)  # Tuesday
    b_res = bus.query_bus_schedule(route="s2x", now=fixed_dt, limit=2)
    assert b_res["day_type"] == "weekday"
    assert b_res["upcoming"][0] == {"time": "08:30", "wait_minutes": 20}

    # 4. BHPan mkdir confirmed
    tr_bp = transport_factory.build(lambda r: make_response(r["url"], json_data={"docid": "gns://root/newdir"}))
    tr_bp.set_cookie("direct", CookieRecord(name="client.oauth2_token", value="BP_TOK", domain="bhpan.buaa.edu.cn"))
    mk = bhpan.bhpan_mkdir(tr_bp, parent_docid="gns://root", name="courses", yes=True)
    assert mk["executed"] is True and mk["docid"] == "gns://root/newdir"


def test_digest_gracefully_degrades_failed_sections(
    transport_factory: MockTransportFactory,
    tmp_store: ConfigStore,
) -> None:
    tr = transport_factory.build(lambda r: make_response(r["url"], status=500, text="boom"))
    res = digest.run_digest(tr, tmp_store, include_intranet=False)
    assert "sections" in res
    assert len(res["warnings"]) > 0
