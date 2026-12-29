"""Tests for academic (schedule/ICS/exams/grades/rooms/program), SPOC, Judge and Classroom."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from buaa_cli.config import ConfigStore, CookieRecord
from buaa_cli.errors import InvalidArgumentError, OptionalDependencyError
from buaa_cli.services import academic, classroom, judge, spoc
from tests.conftest import MockTransportFactory, make_response


def test_schedule_week_and_ics_export(
    transport_factory: MockTransportFactory,
    tmp_path: Path,
) -> None:
    def _handler(req: dict) -> object:
        url = req["logical_url"]
        if "currentUser.do" in url:
            return make_response(url, json_data={"datas": {"termCode": "2026-2027-1", "week": 16}})
        if "getMyScheduleDetail.do" in url:
            return make_response(
                url,
                json_data={
                    "code": "0",
                    "datas": {
                        "arrangedList": [
                            {
                                "courseCode": "B3I061010",
                                "courseName": "操作系统",
                                "teacherName": "示例教师",
                                "placeName": "沙河教3-101",
                                "dayOfWeek": 1,
                                "beginSection": 1,
                                "endSection": 2,
                            },
                            {
                                "courseCode": "B3I061020",
                                "courseName": "编译原理",
                                "teacherName": "示例教师B",
                                "placeName": "主M202",
                                "dayOfWeek": 3,
                                "beginSection": 6,
                                "endSection": 7,
                            },
                        ]
                    },
                },
            )
        return make_response(url, status=404)

    tr = transport_factory.build(_handler)
    res = academic.fetch_schedule(tr, scope="week")
    assert res["count"] == 2
    assert res["items"][0]["start_time"] == "08:00"
    assert res["items"][0]["end_time"] == "09:35"

    ics_file = tmp_path / "schedule.ics"
    academic.export_schedule_ics(res["items"], output_path=ics_file, base_monday=date(2026, 12, 28))
    content = ics_file.read_text(encoding="utf-8")
    assert "BEGIN:VCALENDAR" in content
    assert "DTSTART;TZID=Asia/Shanghai:20261228T080000" in content
    assert "SUMMARY:操作系统" in content
    assert "SUMMARY:编译原理" in content


def test_grades_gpa_and_incremental_diff(
    transport_factory: MockTransportFactory,
    tmp_store: ConfigStore,
) -> None:
    def _handler(req: dict) -> object:
        url = req["logical_url"]
        if "currentUser.do" in url:
            return make_response(url, json_data={"datas": {"welcomeInfo": {"xnxqdm": "2026-2027-1", "classWeek": 17}}})
        if "scores.do" in url:
            return make_response(
                url,
                json_data={
                    "code": "0",
                    "datas": [
                        {"courseNo": "C001", "courseName": "计算机组成", "credit": 4.0, "scoreDisplay": "92", "score": 92.0, "courseType": "必修"},
                        {"courseNo": "C002", "courseName": "离散数学", "credit": 3.0, "scoreDisplay": "85", "score": 85.0, "courseType": "必修"},
                    ],
                },
            )
        return make_response(url, status=404)

    tr = transport_factory.build(_handler)
    first = academic.fetch_grades(tr, term_code="2026-2027-1", store=tmp_store)
    assert first["count"] == 2
    assert first["new_count"] == 2
    assert first["summary"]["total_credits"] == 7.0
    assert first["summary"]["weighted_average"] == 89.0
    assert first["summary"]["weighted_gpa"] is not None

    # Default omitted term_code fetches all history
    all_hist = academic.fetch_grades(tr, term_code=None)
    assert all_hist["term_code"] == "all"
    assert all_hist["count"] == 2

    # Second run sees zero new courses
    second = academic.fetch_grades(tr, term_code="2026-2027-1", store=tmp_store)
    assert second["new_count"] == 0

    # Legacy buaascore e/m/d format still parses cleanly
    legacy = academic.parse_grades_response(
        "2025-2026-2",
        {"e": 0, "m": "ok", "d": {"c1": {"kch": "C003", "kcmc": "算法设计", "xf": "3.0", "kccj": "90"}}},
    )
    assert legacy["count"] == 1 and legacy["summary"]["weighted_average"] == 90.0

    with pytest.raises(InvalidArgumentError):
        academic.parse_term_code("bad-term")


def test_exams_program_free_rooms_and_gsmis(transport_factory: MockTransportFactory) -> None:
    def _handler(req: dict) -> object:
        url = req["logical_url"]
        if "currentUser.do" in url:
            return make_response(
                url,
                json_data={
                    "datas": {
                        "userType": "student",
                        "welcomeInfo": {"xnxqdm": "2026-2027-1", "classWeek": 17},
                    }
                },
            )
        if "teachingSchedule/detail.do" in url:
            assert "rq=2026-12-29" in url and "lxdm=student" in url
            return make_response(
                url,
                json_data={"code": "0", "datas": [{"bizName": "示例课程", "place": "教3-201", "time": "09:50-11:50"}]},
            )
        if "exams.do" in url:
            return make_response(
                url,
                json_data={
                    "code": "0",
                    "datas": [
                        {
                            "courseNo": "C001",
                            "courseName": "操作系统",
                            "examDate": "2026-12-30 00:00:00",
                            "startTime": "09:50",
                            "endTime": "11:50",
                            "examPlace": "教3-201",
                            "examSeatNo": "15",
                        }
                    ],
                },
            )
        if "educational-program.do" in url:
            return make_response(
                url,
                json_data={"code": "0", "datas": [{"planId": "P001", "planName": "示例培养方案", "totalCredit": 160, "alreadyGainCredit": 120.5, "major": True}]},
            )
        if "academic-status.do" in url:
            return make_response(
                url,
                json_data={"code": "0", "datas": {"academicRate": 75.3, "academicUnusual": 0, "graduate": False, "flunkList": [], "nutrients": [{}]}},
            )
        if "buaafreeclass/wap/default/search1" in url:
            return make_response(
                url,
                json_data={"e": 1, "m": "ok", "d": {"list": {"沙河教学楼3号": [{"id": "1", "floorid": "1", "name": "教3-101", "kxsds": "1,2,3"}]}}},
            )
        if "sso.buaa.edu.cn/login" in url:
            return make_response("https://gsmis.buaa.edu.cn/", text="ok")
        return make_response(url, text="<html>gsmis</html>")

    tr = transport_factory.build(_handler)
    today = academic.fetch_schedule(tr, scope="today", target_date="2026-12-29")
    assert today["count"] == 1 and today["items"][0]["start_time"] == "09:50"

    ex = academic.fetch_exams(tr)
    assert ex["count"] == 1 and ex["items"][0]["seat_no"] == "15"
    assert ex["items"][0]["exam_date"] == "2026-12-30"
    assert ex["items"][0]["exam_time"] == "09:50-11:50"

    prog = academic.fetch_program_progress(tr)
    assert prog["count"] == 1 and prog["modules"][0]["name"] == "示例培养方案"
    assert prog["academic_status"]["academic_rate"] == 75.3

    rooms = academic.fetch_free_rooms(tr, campus="shahe", target_date="2026-12-29")
    assert rooms["room_count"] == 1 and rooms["code"] == 1

    grad = academic.fetch_schedule(tr, scope="week", graduate=True)
    assert grad["backend"] == "gsmis"


def test_spoc_500_token_recovery_homework_and_download(
    transport_factory: MockTransportFactory,
    tmp_path: Path,
) -> None:
    calls = {"kclb": 0, "cas": 0}

    def _handler(req: dict) -> object:
        url = req["logical_url"]
        if "/spocnewht/cas" in url:
            calls["cas"] += 1
            return make_response(f"https://spoc.buaa.edu.cn/spocnew/?token=tok_{calls['cas']}", text="ok")
        if "/inco/ht/queryOne" in url:
            return make_response(url, json_data={"code": 200, "content": {"mrxq": "2026-20271"}})
        if "/jxkj/queryKclb" in url:
            calls["kclb"] += 1
            if calls["kclb"] == 1:
                return make_response(url, status=500, json_data={"code": 0, "msg": "未知异常错误"})
            return make_response(
                url,
                json_data={"code": 200, "content": [{"kcid": "KC1", "jw_kcdm": "B3I061010", "kcmc": "操作系统"}]},
            )
        if "/kczy/queryXsZyList" in url:
            return make_response(
                url,
                json_data={
                    "code": 200,
                    "content": {
                        "list": [
                            {"id": "HW1", "zymc": "Lab 1", "zyjzsj": "2026-12-30 23:59", "tjzt": "0"},
                            {"id": "HW2", "zymc": "Lab 0", "zyjzsj": "2026-12-20 23:59", "tjzt": "1"},
                        ]
                    },
                },
            )
        if "/inco-filesystem/fileManagerSystem/downLoadFile" in url:
            return make_response(url, body=b"%PDF-1.4 synthetic")
        return make_response(url, status=404)

    tr = transport_factory.build(_handler)
    courses = spoc.fetch_spoc_courses(tr)
    assert calls["kclb"] == 2  # Retried once on HTTP 500 expired token
    assert courses["items"][0]["course_code"] == "B3I061010"

    hw = spoc.fetch_spoc_homework(tr, pending_only=True)
    assert hw["pending_count"] == 1
    assert hw["items"][0]["homework_id"] == "HW1"

    out = tmp_path / "slides.pdf"
    dl = spoc.download_spoc_file(tr, file_id="F123", output_path=out)
    assert dl["bytes_written"] == len(b"%PDF-1.4 synthetic")
    assert out.read_bytes() == b"%PDF-1.4 synthetic"


def test_judge_html_parsing_via_webvpn(transport_factory: MockTransportFactory) -> None:
    def _handler(req: dict) -> object:
        url = req["logical_url"]
        if "sso.buaa.edu.cn/login" in url:
            return make_response(
                req["url"],
                status=302,
                route=req["route"],
                headers={"Location": "https://judge.buaa.edu.cn/?ticket=ST-MOCK"},
            )
        if "courselist.jsp" in url and "courseID=0" in url:
            return make_response(
                req["url"],
                route=req["route"],
                text='<a href="courselist.jsp?courseID=42">数据结构与算法</a>',
            )
        if "assignment/index.jsp" in url:
            return make_response(
                req["url"],
                route=req["route"],
                text="""
                <table>
                  <tr><th>名称</th><th>截止时间</th><th>状态</th></tr>
                  <tr><td><a href="detail.jsp?assignmentID=901">第三次上机</a></td><td>2026-12-31 23:59</td><td>未提交</td></tr>
                  <tr><td><a href="detail.jsp?assignmentID=900">第二次上机</a></td><td>2026-12-10 23:59</td><td>已提交</td></tr>
                </table>
                """,
            )
        return make_response(req["url"], route=req["route"], text="ok")

    tr = transport_factory.build(_handler, route="auto")
    res = judge.fetch_judge_homework(tr, pending_only=True)
    assert res["count"] == 1
    assert res["items"][0]["title"] == "第三次上机"
    # Judge is intranet fallback -> automatically routed over WebVPN when ticket exists
    assert any(c["route"] == "webvpn" for c in transport_factory.calls)

    # Modern sidebar assignID link parsing
    sidebar_rows = judge.parse_judge_assignments(
        '<a href="index.jsp?courseID=25&amp;assignID=1828" class="list-group-item">第七次作业</a>',
        course_id="25",
        course_name="数据结构",
    )
    assert len(sidebar_rows) == 1 and sidebar_rows[0]["assignment_id"] == "1828"


def test_classroom_status_jwt_transcript_and_ppt_dedup(
    transport_factory: MockTransportFactory,
    tmp_path: Path,
) -> None:
    # Verify corrected sub_status mapping
    assert classroom.map_sub_status(1) == "直播中"
    assert classroom.map_sub_status(3) == "回放生成中"
    assert classroom.map_sub_status(5) == "回放生成中"
    assert classroom.map_sub_status(6) == "可看回放"
    assert classroom.map_sub_status(7) == "可看回放"

    # Verify PHP-serialized _token cookie JWT extraction
    sample_jwt = "eyJhbGciOiJIUzI1NiJ9.eyJpZCI6MX0.signature_part"
    php_serialized = f'a:1:{{s:5:"token";s:{len(sample_jwt)}:"{sample_jwt}";}}'
    assert classroom.extract_jwt_from_token_cookie(php_serialized) == sample_jwt

    def _handler(req: dict) -> object:
        url = req["logical_url"]
        if "search-live-course-list" in url:
            return make_response(
                url,
                json_data={
                    "code": 0,
                    "list": [
                        {
                            "course_id": "100",
                            "title": "计算机网络",
                            "realname": "张老师",
                            "sub_data": [
                                {"sub_id": "201", "sub_status": 1, "start_time": "2026-12-29 08:00"},
                                {"sub_id": "202", "sub_status": 6, "start_time": "2026-12-22 08:00"},
                            ],
                        }
                    ],
                },
            )
        if "search-subtitle" in url:
            return make_response(
                url,
                json_data={"code": 0, "list": [{"time": "00:01:12", "text": "今天我们讲 TCP 拥塞控制。"}]},
            )
        if "search-ppt" in url:
            return make_response(
                url,
                json_data={
                    "code": 0,
                    "list": [
                        {"create_time": "08:05", "pptimgurl": "https://resource.msa.buaa.edu.cn/p1.jpg"},
                        {"create_time": "08:06", "pptimgurl": "https://resource.msa.buaa.edu.cn/p2.jpg"},
                        {"create_time": "08:10", "pptimgurl": "https://resource.msa.buaa.edu.cn/p3.jpg"},
                    ],
                },
            )
        if "resource.msa.buaa.edu.cn/p1.jpg" in url or "p2.jpg" in url:
            return make_response(url, body=b"IDENTICAL_SLIDE_FRAME_A")
        if "resource.msa.buaa.edu.cn/p3.jpg" in url:
            return make_response(url, body=b"DIFFERENT_SLIDE_FRAME_B")
        return make_response(url, status=404)

    tr = transport_factory.build(_handler)
    tr.set_cookie("direct", CookieRecord(name="_token", value=php_serialized, domain="classroom.msa.buaa.edu.cn"))

    found = classroom.search_classroom(tr, title="计算机网络")
    assert found["count"] == 2
    assert found["items"][0]["status"] == "直播中"
    assert found["items"][1]["status"] == "可看回放"

    md_path = tmp_path / "lecture.md"
    tr_res = classroom.fetch_classroom_transcript(tr, course_id="100", sub_id="202", output_path=md_path)
    assert tr_res["segment_count"] == 1
    assert "TCP 拥塞控制" in md_path.read_text(encoding="utf-8")

    # Dedup on raw synthetic bytes (falls back cleanly when Pillow not installed)
    kept, removed, _mode = classroom.deduplicate_slide_images(
        [(0, b"AAA"), (1, b"AAA"), (2, b"BBB")]
    )
    assert [i for i, _ in kept] == [0, 2]
    assert removed == [1]

    # When python-pptx is missing, exporting pptx raises OptionalDependencyError gracefully
    try:
        import pptx  # noqa: F401
    except ImportError:
        with pytest.raises(OptionalDependencyError):
            classroom.export_slides_pptx([(0, b"AAA")], tmp_path / "out.pptx")
