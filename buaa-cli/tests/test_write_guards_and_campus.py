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
        gateway.gateway_login(tr, username="SYNTH0001", password="", dry_run=False, yes=False)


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
        if "sso.buaa.edu.cn/login" in url:
            return make_response(
                req["url"],
                status=302,
                route=req["route"],
                headers={"Location": "https://iclass.buaa.edu.cn:8346/?type=jumpMyCenter&ticket=ST-IC"},
            )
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


def test_live_calibrated_protocols_regression(
    transport_factory: MockTransportFactory,
) -> None:
    """Cover 2026-12 live-calibrated endpoints: portal items/detail, eval bpdm/bpmc, xk notice, venue, finance reimb, ygdk unquote, dorm params."""
    # 1. Portal two-step items + card balance + detail
    def _portal_handler(req: dict) -> object:
        url = req["logical_url"]
        if "/personal/frontend/data/info" in url:
            return make_response(url, json_data={"e": 0, "d": {"info": {"name": "示例同学", "xgh": "SYNTH001"}}})
        if "/personal/frontend/data/items" in url:
            return make_response(
                url,
                json_data={
                    "e": 0,
                    "d": {
                        "data": [
                            {"key": "card.balance", "id": "ID_CARD", "unit": "元"},
                            {"key": "net.netFee", "id": "ID_NET", "unit": ""},
                            {"key": "mail.unread", "id": "ID_MAIL", "unit": ""},
                            {"key": "book.bookNum", "id": "ID_BOOK", "unit": ""},
                            {"key": "wangPan.wangPan", "id": "ID_PAN", "unit": "G"},
                        ]
                    },
                },
            )
        if "/buaa/frontend/card/balance" in url:
            return make_response(url, json_data={"e": 0, "d": {"value": "12.34", "unit": "元"}})
        if "/personal/frontend/data/detail" in url:
            if "ID_NET" in url:
                return make_response(url, json_data={"e": 0, "d": {"data": {"value": 25.0, "unit": ""}}})
            if "ID_MAIL" in url:
                return make_response(url, json_data={"e": 0, "d": {"data": {"value": "5", "unit": ""}}})
            if "ID_BOOK" in url:
                return make_response(url, json_data={"e": 0, "d": {"data": {"value": 0, "unit": ""}}})
            if "ID_PAN" in url:
                return make_response(url, json_data={"e": 0, "d": {"data": {"value": 80, "unit": "G"}}})
        return make_response(url, status=404)

    pm = portal.fetch_portal_metrics(transport_factory.build(_portal_handler))
    assert pm["metrics"]["card_balance"]["value"] == "12.34"
    assert pm["metrics"]["net_fee"]["value"] == 25.0
    assert pm["metrics"]["cloud_remaining"]["unit"] == "G"

    # 2. Eval real bpdm/bpmc & ypjcs/xypjcs + topic payload assembly
    def _eval_handler(req: dict) -> object:
        url = req["logical_url"]
        if "sso.buaa.edu.cn/login" in url:
            return make_response("https://spoc.buaa.edu.cn/pjxt/", text="ok")
        if "listObtainPersonnelEvaluationTasks" in url:
            return make_response(url, json_data={"result": {"list": [{"rwid": "RW1", "rwxnxq": "2026-20271"}]}})
        if "getQuestionnaireListToTask" in url:
            return make_response(url, json_data={"result": [{"wjid": "WJ1"}]})
        if "getRequiredReviewsData" in url:
            return make_response(
                url,
                json_data={
                    "result": [
                        {"kcdm": "C101", "kcmc": "示例课程A", "bpdm": "T001", "bpmc": "张老师", "ypjcs": 0, "xypjcs": 1, "rwh": "RWH1", "sxz": "SXZ1"},
                        {"kcdm": "C102", "kcmc": "示例课程B", "bpdm": "T002", "bpmc": "李老师", "ypjcs": 1, "xypjcs": 1},
                    ]
                },
            )
        return make_response(url, status=404)

    ev = evaluation.fetch_evaluation_tasks(transport_factory.build(_eval_handler))
    assert ev["pending_count"] == 1
    assert ev["completed_count"] == 1
    assert ev["items"][0]["teacher_id"] == "T001"
    assert ev["items"][0]["teacher_name"] == "张老师"

    built = evaluation._build_pjxt_submit_body(
        {
            "pjxtWjWjbReturnEntity": {
                "wjid": "WJ1",
                "rwid": "RW1",
                "wjzblist": [
                    {
                        "tklist": [
                            {"tmid": "7541", "tmlx": "1", "tgmc": "教学内容", "tmxxlist": [{"tmxxid": "9180", "xxmc": "优秀", "xxfz": 9.5}, {"tmxxid": "9181", "xxmc": "良好", "xxfz": 7.5}]},
                            {"tmid": "7547", "tmlx": "6", "tgmc": "优秀之处", "tmxxlist": [{"tmxxid": "9210"}]},
                            {"tmid": "7548", "tmlx": "6", "tgmc": "不足之处", "tmxxlist": [{"tmxxid": "9211"}]},
                        ]
                    }
                ],
            },
            "pjxtPjjgPjjgckb": [
                {"pjid": "P1", "pjrjsdm": "JS1", "wjid": "WJ1", "wjssrwid": "RW1", "bprdm": "T001", "bprmc": None, "kcdm": "C101"},
                {"pjid": "P2", "pjrjsdm": "JS1", "wjid": "WJ1", "wjssrwid": "RW1", "bprdm": "T001", "bprmc": None, "kcdm": "C101"},
            ],
            "pjmap": {"RWID": "RW1", "PJJGBM": "TB1", "PJJGXXBM": "TB2"},
        },
        score_level="good",
        comment="课程讲解清晰，收获很多。",
        teacher_name_fallback="张老师",
    )
    assert built["pjidlist"] == []
    assert len(built["pjjglist"]) == 1
    rec0 = built["pjjglist"][0]
    assert rec0["pjdf"] == 7.5
    assert rec0["zsxz"] == "JS1"
    assert rec0["bprmc"] == "张老师"
    assert rec0["pjmap"]["RWID"] == "RW1"
    assert rec0["pjxxlist"][0]["xxdalist"] == ["9181"]
    assert rec0["pjxxlist"][1]["xxdalist"] == ["<p>课程讲解清晰，收获很多。</p>"]
    assert rec0["pjxxlist"][1]["wjstctid"] == "9210"
    assert rec0["pjxxlist"][2]["xxdalist"] == []
    assert rec0["pjxxlist"][2]["wjstctid"] == "9211"

    # 3. XK out-of-round graceful response
    xk_tr = transport_factory.build(lambda r: make_response("https://byxk.buaa.edu.cn/xsxk/auth/cas", text="<html>学生不在选课轮次中，暂时不能登录</html>"))
    xk_res = xk.list_selected_courses(xk_tr)
    assert xk_res["in_round"] is False and xk_res["count"] == 0

    # 4. Venue Domain=buaa.edu.cn cookie + data.content pagination
    def _venue_handler(req: dict) -> object:
        url = req["logical_url"]
        if "sso.buaa.edu.cn/login" in url:
            return make_response("https://cgyy.buaa.edu.cn/venue-zhjs", text="ok")
        if url.endswith("/api/login"):
            return make_response(url, json_data={"code": 200, "data": {"token": {"access_token": "CG_AT"}}})
        if "/api/front/website/venues" in url:
            return make_response(
                url,
                json_data={"code": 200, "data": {"content": [{"id": 107, "venueName": "研讨室A", "campusName": "学院路校区", "siteList": [{"id": 1, "siteName": "A101"}]}]}},
            )
        return make_response(url, status=404)

    v_tr = transport_factory.build(_venue_handler)
    v_tr.set_cookie("direct", CookieRecord(name="sso_buaa_zhjs_token", value="SSO_V", domain="buaa.edu.cn"))
    v_res = venue.list_venues(v_tr)
    assert v_res["count"] == 1 and v_res["items"][0]["site_name"] == "A101"

    # 5. Finance reimbursements (/api-zhcx/bxkxx/getBxkdsList) + WebVPN Location unwrap
    def _fin_handler(req: dict) -> object:
        url = req["logical_url"]
        if "sso.buaa.edu.cn/login" in url:
            return make_response("http://icw.buaa.edu.cn/Newindex.aspx", route=req["route"], text="ok")
        if "jump.aspx" in url:
            return make_response(
                url,
                status=302,
                route="webvpn",
                headers={"Location": "https://d.buaa.edu.cn/https/77726476706e69737468656265737421f3ff4084323e26597d1fc7ae8d54227b06457e2a55a5/?Userid=U1&Cypt=C1&Stamp=S1"},
            )
        if "api-zhcx/login" in url:
            return make_response(url, route="webvpn", json_data={"code": 200, "data": {"token": "JWT_FIN"}})
        if "bxkxx/getBxkdsList" in url:
            return make_response(
                url,
                route="webvpn",
                json_data={"code": 200, "data": {"bxkdsList": [{"pzbh": "PZ001", "bz": "差旅报销", "je": 500.0, "statustext": "成功", "rq": "2026-12-20"}]}},
            )
        return make_response(url, status=404)

    fin_r = finance.fetch_finance_reimbursements(transport_factory.build(_fin_handler))
    assert fin_r["count"] == 1 and fin_r["items"][0]["order_no"] == "PZ001"

    # 6. YGDK URL-encoded token unquote + Term/get + Clockin/getCount
    def _yg_handler(req: dict) -> object:
        url = req["logical_url"]
        if "uc/api/oauth/index" in url:
            return make_response("https://ygdk.buaa.edu.cn/#/home?code=C1", text="ok")
        if "campusAppLogin" in url:
            return make_response(url, json_data={"code": 1, "result": {"data": {"uid": 99, "token": "abc%2Bdef%3D"}}})
        if "Classify/getList" in url:
            assert b"token=abc%2Bdef%3D" in (req["body"] or b"")
            return make_response(url, json_data={"code": 1, "result": {"list": [{"classify_id": 1, "name": "体育打卡"}]}})
        if "Item/getList" in url:
            return make_response(url, json_data={"code": 1, "result": {"list": [{"item_id": 2, "name": "跑步"}]}})
        if "Term/get" in url:
            return make_response(url, json_data={"code": 1, "result": {"name": "2026年秋季学期"}})
        if "Clockin/getCount" in url:
            return make_response(url, json_data={"code": 1, "result": {"term_count": 12, "term_num": 16}})
        return make_response(url, status=404)

    yg_ov = ygdk.fetch_ygdk_overview(transport_factory.build(_yg_handler))
    assert yg_ov["term_name"] == "2026年秋季学期" and yg_ov["summary"]["term_count"] == 12

    # 7. Dorm info clean query params (no malformed t=timestamp=...)
    def _dorm_handler(req: dict) -> object:
        url = req["logical_url"]
        if "uc/api/oauth/index" in url:
            return make_response("https://gy.buaa.edu.cn/wxweb/", text="ok")
        if "caslogin" in url:
            return make_response(url, json_data={"code": 0, "token": "GY_TOK"})
        if "sys/user/info" in url:
            return make_response(url, json_data={"user": {"username": "SYNTH001"}})
        if "queryPersonDetailInfoByPersonsn" in url:
            assert "t=timestamp=" not in url
            assert "timestamp=" in url and "accessKey=" in url
            return make_response(url, json_data={"code": 0, "personvo": {"dormitoryinfo": "示例校区-东区-01公寓-3层-301-1床", "bedCode": "B1"}})
        return make_response(url, status=404)

    d_info = dorm.fetch_dorm_info(transport_factory.build(_dorm_handler))
    assert d_info["room"] == "301" and d_info["verification"] == "live-verified"


def test_digest_unauthenticated_fails_fast_and_classroom_403_and_venue_retry(
    transport_factory: MockTransportFactory,
    tmp_store: ConfigStore,
) -> None:
    from buaa_cli.config import DualSlotSession
    from buaa_cli.errors import AuthRequiredError
    from buaa_cli.services import classroom
    from buaa_cli.transport import BuaaTransport

    # 1. digest fails fast with exit code 3 when unauthenticated
    unauth_tr = BuaaTransport(store=tmp_store, session=DualSlotSession(), route="direct")
    with pytest.raises(AuthRequiredError) as exc_info:
        digest.run_digest(unauth_tr, tmp_store)
    assert exc_info.value.exit_code == 3

    # 2. classroom transcript & ppt degrade gracefully on HTTP 403
    tr_403 = transport_factory.build(lambda r: make_response(r["url"], status=403, text=""))
    tr_403.set_cookie(
        "direct",
        CookieRecord(
            name="_token",
            value="eyJhbGciOiJIUzI1NiJ9.eyJpZCI6MX0.sig",
            domain="classroom.msa.buaa.edu.cn",
        ),
    )
    t_res = classroom.fetch_classroom_transcript(tr_403, course_id="1", sub_id="2")
    assert t_res["segment_count"] == 0 and "HTTP 403" in str(t_res.get("note") or "")
    p_res = classroom.fetch_classroom_ppt(tr_403, course_id="1", sub_id="2")
    assert p_res["timeline_count"] == 0 and p_res["warnings"]

    # 3. venue retries once on transient HTTP 200 code=500 login response
    attempts = {"login": 0}

    def _venue_retry_handler(req: dict) -> object:
        url = req["logical_url"]
        if "sso.buaa.edu.cn/login" in url:
            return make_response("https://cgyy.buaa.edu.cn/venue-zhjs", text="ok")
        if url.endswith("/api/login"):
            attempts["login"] += 1
            if attempts["login"] == 1:
                return make_response(url, json_data={"code": 500, "message": "transient"})
            return make_response(url, json_data={"code": 200, "data": {"token": {"access_token": "AT2"}}})
        if "/api/front/website/venues" in url:
            return make_response(url, json_data={"code": 200, "data": {"content": []}})
        return make_response(url, status=404)

    v_tr = transport_factory.build(_venue_retry_handler)
    v_tr.set_cookie("direct", CookieRecord(name="sso_buaa_zhjs_token", value="SSO_TOK", domain="buaa.edu.cn"))
    v_out = venue.list_venues(v_tr)
    assert attempts["login"] == 2 and v_out["count"] == 0


def test_digest_gracefully_degrades_failed_sections(
    transport_factory: MockTransportFactory,
    tmp_store: ConfigStore,
) -> None:
    tr = transport_factory.build(lambda r: make_response(r["url"], status=500, text="boom"))
    res = digest.run_digest(tr, tmp_store, include_intranet=False)
    assert "sections" in res
    assert len(res["warnings"]) > 0
