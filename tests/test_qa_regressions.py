"""Regression tests for QA fixes across ssv_parser and card_synthesizer."""
import pytest
from app.core.ssv_parser import normalize_action_callback_data, parse_scholarship_records, parse_tuition_records
from app.orchestrator.card_synthesizer import CardSynthesizer


def test_parse_scholarship_empty_success():
    rs = "\x1e"
    us = "\x1f"
    ssv = f"SSV:utf-8{rs}ErrorCode:int=0{rs}Dataset:DS_SCAL{rs}_RowType_{us}scalNm{rs}"
    parsed = parse_scholarship_records({"actionId": "PORTAL_GET_SCHOLARSHIP", "scholarshipSsv": ssv, "ssv": ""})
    assert parsed is not None
    assert parsed["reportType"] == "SCHOLARSHIP"
    assert parsed["count"] == 0


def test_normalize_portal_tuition_callback():
    rs = "\x1e"
    us = "\x1f"
    ssv = f"SSV:utf-8{rs}ErrorCode:int=0{rs}Dataset:DS_REG{rs}_RowType_{us}yy{us}tmGbn{us}regAmt{rs}N{us}2026{us}20{us}4500000{rs}"
    normalized, err = normalize_action_callback_data("PORTAL", {"actionId": "PORTAL_GET_TUITION", "tuitionSsv": ssv, "ssv": ssv})
    assert err is None
    assert normalized["reportType"] == "TUITION"
    assert normalized["count"] == 1
    assert normalized["tuitions"][0]["semesterName"] == "2026년 2학기"


def test_cafeteria_card_dynamic_title():
    card_tomorrow = CardSynthesizer.synthesize_for_domain(
        domain="CAFETERIA",
        tool_name="api_cafeteria",
        data=[{"cafeteria": "27호관식당", "lunch": "수육국밥"}],
        query="내일 27호관 식당 메뉴 보여줘",
    )
    assert card_tomorrow is not None
    assert "내일의" in card_tomorrow.title


def test_grade_card_sorts_latest_first():
    data = {
        "targetYear": "2026",
        "targetSemester": "20",
        "courseGrades": [
            {"year": "2020", "semester": "10", "courseName": "옛과목", "semesterName": "2020년 1학기", "credits": "3", "grade": "A+"},
            {"year": "2025", "semester": "20", "courseName": "최신과목", "semesterName": "2025년 2학기", "credits": "3", "grade": "A+"},
        ],
    }
    card = CardSynthesizer.synthesize_for_domain(domain="GRADE", tool_name="action_portal_get_grade_report", data=data)
    assert card is not None
    assert card.items[0].title == "최신과목"


def test_lms_card_strips_html_and_handles_courses():
    card_ev = CardSynthesizer.synthesize_for_domain(
        domain="LMS",
        tool_name="action_lms_get_upcoming_assignments",
        data={"events": [{"name": "과제1", "formattedtime": '<a href="https://lms.inu.ac.kr">12월 31일</a> <strong>&raquo;</strong> 23:59'}]},
    )
    assert card_ev is not None
    assert "<a " not in card_ev.data["events"][0]["formattedtime"]
    assert "»" in card_ev.data["events"][0]["formattedtime"]

    card_courses = CardSynthesizer.synthesize_for_domain(
        domain="LMS",
        tool_name="action_lms_get_courses",
        data=[{"id": 101, "fullname": "알고리즘"}],
    )
    assert card_courses is not None
    assert card_courses.items[0].title == "알고리즘"
    assert card_courses.items[0].tag == "강좌"


def test_directory_card_fallback_name():
    card = CardSynthesizer.synthesize_for_domain(
        domain="DIRECTORY",
        tool_name="api_directory",
        data=[{"position": "장학지원팀", "phoneNumber": "032-835-9264"}],
    )
    assert card is not None
    assert card.items[0].title == "장학지원팀"


@pytest.mark.asyncio
async def test_library_pyxis_action_rules_and_url_substitution():
    from app.rules.catalog import DEFAULT_ACTION_RULES
    from app.tools.action_tool import ClientActionTool

    seats_tool = ClientActionTool(DEFAULT_ACTION_RULES["LIB_GET_ROOM_SEATS"])
    seats_inst = await seats_tool.execute({"roomId": 1}, {})
    assert seats_inst.request.url == "https://lib.inu.ac.kr/pyxis-api/1/api/rooms/1/seats"
    assert seats_inst.request.params["smufMethodCode"] == "PC"

    reserve_tool = ClientActionTool(DEFAULT_ACTION_RULES["LIB_RESERVE_SEAT"])
    assert reserve_tool.rule.requires_confirmation is True
    res_inst = await reserve_tool.execute({"seatId": 1234}, {})
    assert res_inst.requires_confirmation is True
    assert res_inst.request.body == {"smufMethodCode": "MOBILE", "seatId": 1234}

    assert "LIB_RESERVE_STUDY_ROOM" not in DEFAULT_ACTION_RULES
    study_rooms_tool = ClientActionTool(DEFAULT_ACTION_RULES["LIB_GET_STUDY_ROOMS"])
    rooms_inst = await study_rooms_tool.execute({}, {})
    assert rooms_inst.request.url == "https://lib.inu.ac.kr/pyxis-api/1/api/rooms"
    assert rooms_inst.request.params["branchGroupId"] == 1

    timeline_tool = ClientActionTool(DEFAULT_ACTION_RULES["LIB_GET_STUDY_ROOM_TIMELINE"])
    timeline_inst = await timeline_tool.execute({"roomId": 9, "hopeDate": "2026-12-08"}, {})
    assert timeline_inst.request.url == "https://lib.inu.ac.kr/pyxis-api/1/api/rooms/9"
    assert timeline_inst.request.params["hopeDate"] == "2026-12-08"


def test_parse_real_ds_enro020t1_tuition_ssv():
    rs = "\x1e"
    us = "\x1f"
    ssv = (
        f"SSV:UTF-8{rs}ErrorCode:int=0{rs}Dataset:DS_ENRO020T1{rs}"
        f"_RowType_{us}yy{us}tmGbn{us}receiveNm{us}flRecivDt{us}tuitAmtTot{us}payLessonTotAmt{us}sch1TotAmt{rs}"
        f"N{us}2026{us}20{us}완납{us}20260810000000000{us}100000{us}100000{us}0{rs}"
    )
    normalized, err = normalize_action_callback_data("PORTAL", {"actionId": "PORTAL_GET_TUITION", "tuitionSsv": ssv, "ssv": ssv})
    assert err is None
    assert normalized["tuitions"][0]["semesterName"] == "2026년 2학기"
    assert normalized["tuitions"][0]["status"] == "완납"
    assert normalized["tuitions"][0]["paidDate"] == "2026-08-10"
    assert normalized["tuitions"][0]["paidAmount"] == "100000"


def test_legacy_intip_copy_removed_from_browser_and_cards():
    import inspect
    from app.agent.browser import controller as browser_ctrl
    from app.orchestrator.cards.academic import build_timetable_card
    from app.orchestrator.cards.campus import build_schedule_card

    src_ctrl = inspect.getsource(browser_ctrl)
    assert "INTIP 앱" not in src_ctrl

    empty_tt = build_timetable_card({"courses": []}, is_app=True)
    assert empty_tt is not None
    assert "인팁" not in (empty_tt.items[0].subtitle or "")
    assert "인팁" not in (empty_tt.footer_text or "")
    assert empty_tt.items[0].link is None

    sched = build_schedule_card([{"content": "개강", "start": "2027-03-02", "end": "2027-03-02"}])
    assert sched is not None
    assert "인팁" not in (sched.footer_text or "")


def test_browser_about_blank_guides_retry_open():
    from app.agent.browser.controller import BrowserCapabilities, BrowserController

    ctrl = BrowserController({}, BrowserCapabilities(client_actions=True, is_app=True), "t-blank")
    text = ctrl.apply_client_result(
        "open",
        True,
        {"url": "about:blank", "title": "", "text": "", "elements": []},
        None,
        None,
    )
    assert "about:blank" in text
    assert "browser_open" in text


def test_openapi_books_description_disambiguated_from_library():
    from app.tools.openapi import OpenApiConnector

    spec = {
        "paths": {
            "/api/books/search": {
                "get": {
                    "operationId": "searchBook",
                    "summary": "책 검색",
                    "parameters": [{"name": "query", "in": "query", "schema": {"type": "string"}}],
                }
            }
        }
    }
    tools = OpenApiConnector().parse_spec(spec)
    assert len(tools) == 1
    assert "중고책 거래" in tools[0].description
    assert "lib.inu.ac.kr" in tools[0].description
