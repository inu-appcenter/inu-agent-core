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


def test_site_map_blocks_deprecated_cyber_host():
    from app.agent.site_map import normalize_menu_url

    assert normalize_menu_url("https://cyber.inu.ac.kr/course/index.php") is None
    assert normalize_menu_url("https://lms.inu.ac.kr/course/index.php") == "https://lms.inu.ac.kr/course/index.php"


@pytest.mark.asyncio
async def test_route_memory_rejects_and_prunes_deprecated_host(tmp_path, monkeypatch):
    from app.agent import route_memory as rm_mod
    from app.agent.route_memory import PlaybookStep, RouteMemory, RouteRecord

    mem = RouteMemory(file_path=tmp_path / "routes.json")
    mem._redis_unavailable = True

    async def fake_emb(texts):
        return [[1.0, 0.0, 0.0] for _ in texts]

    monkeypatch.setattr(rm_mod, "get_embeddings", fake_emb)

    # observe() ignores deprecated host
    ignored = await mem.observe(
        "이러닝 공지사항 확인",
        ["browser:cyber.inu.ac.kr"],
        ["browser_open"],
        "t1",
        steps=[PlaybookStep(op="open", url_path="cyber.inu.ac.kr/")],
    )
    assert ignored is None

    # seed stale confirmed route directly and confirm search skips + prune removes
    stale_cyber = RouteRecord(
        route_id="rt_cyber",
        intent_text="이러닝 공지사항 확인",
        status="confirmed",
        refs=["browser:cyber.inu.ac.kr"],
        tools=["browser_open"],
        embedding=[1.0, 0.0, 0.0],
        expires_at=9999999999.0,
    )
    stale_tool = RouteRecord(
        route_id="rt_dead_tool",
        intent_text="삭제된 도구 호출",
        status="confirmed",
        refs=["tool:nonexistent_legacy_tool_xyz"],
        tools=["nonexistent_legacy_tool_xyz"],
        embedding=[0.0, 1.0, 0.0],
        expires_at=9999999999.0,
    )
    await mem._save(stale_cyber)
    await mem._save(stale_tool)

    found = await mem.search("이러닝 공지사항 확인")
    assert all(r.route_id != "rt_cyber" for r in found)

    pruned = await mem.prune_stale_routes()
    assert pruned >= 1
    remaining_ids = {r.route_id for r in await mem.list_all(include_expired=True)}
    assert "rt_cyber" not in remaining_ids


@pytest.mark.asyncio
async def test_embed_memory_fact_and_manual_save_wiring():
    import inspect
    from app.api.v1 import me as me_api
    from app.proactive.memory_extractor import embed_memory_fact
    from app.tools import agent_self_tools

    class _GoodEmbedder:
        async def embed(self, texts):
            return [[0.01] * 1024 for _ in texts]

    class _BadEmbedder:
        async def embed(self, texts):
            raise RuntimeError("boom")

    vec = await embed_memory_fact("컴퓨터공학부 4학년", embedder=_GoodEmbedder())
    assert isinstance(vec, list) and len(vec) == 1024
    assert await embed_memory_fact("컴퓨터공학부 4학년", embedder=_BadEmbedder()) is None
    assert await embed_memory_fact("   ", embedder=_GoodEmbedder()) is None

    assert "embed_memory_fact" in inspect.getsource(agent_self_tools.ManageAgentMemoryTool.execute)
    assert "embed_memory_fact" in inspect.getsource(me_api.create_my_memory)
    assert "embed_memory_fact" in inspect.getsource(me_api.update_my_memory)


def test_sanitize_text_preserve_campus_email_option():
    from app.core.anonymizer import sanitize_text

    sample = "문의: prof@inu.ac.kr / 연구실: lab@cse.inu.ac.kr / 개인: user@gmail.com"
    default_masked = sanitize_text(sample)
    assert "prof@inu.ac.kr" not in default_masked
    assert "lab@cse.inu.ac.kr" not in default_masked
    assert "user@gmail.com" not in default_masked

    campus_kept = sanitize_text(sample, preserve_campus_email=True)
    assert "prof@inu.ac.kr" in campus_kept
    assert "lab@cse.inu.ac.kr" in campus_kept
    assert "user@gmail.com" not in campus_kept
    assert "[이메일]" in campus_kept


def test_portal_dashboard_guides_to_nexacro_erp():
    from app.agent.browser.controller import BrowserCapabilities, BrowserController
    from app.agent.skills import get_guide_body

    guide = get_guide_body("portal")
    assert guide is not None
    first_line = guide.splitlines()[0]
    assert "erp.inu.ac.kr:8443/nx/" in first_line
    assert "공결" in first_line

    ctrl = BrowserController({}, BrowserCapabilities(client_actions=True, is_app=True), "t-portal")
    text = ctrl.apply_client_result(
        "open",
        True,
        {"url": "https://portal.inu.ac.kr:444/enview/portal/main.face", "title": "인천대 포털", "text": "공지", "elements": []},
        None,
        None,
    )
    assert "https://erp.inu.ac.kr:8443/nx/" in text
    assert "read_site_guide('portal')" in text

    login_text = ctrl.apply_client_result(
        "open",
        True,
        {"url": "https://portal.inu.ac.kr:444/enview/", "title": "인천대 포털", "text": "로그인 폼", "elements": []},
        None,
        None,
    )
    assert "여기는 포털 메인 대시보드" not in login_text


def test_catalog_advisor_and_lms_assignment_metadata_and_unlinked_prompt():
    from app.agent.prompts import build_agent_system_prompt
    from app.rules.catalog import DEFAULT_ACTION_RULES

    acad = DEFAULT_ACTION_RULES["PORTAL_GET_ACADEMIC_RECORD"]
    assert "담임교수" in acad.title
    assert "담임 교수님" in acad.description

    lms = DEFAULT_ACTION_RULES["LMS_GET_UPCOMING_ASSIGNMENTS"]
    assert "Formative evaluation" in lms.description
    assert "폭력예방교육" in lms.description
    assert "[과제]" in lms.description

    prompt = build_agent_system_prompt(client="INTIP", has_action_runner=False)
    assert "포털 계정을 연동하면" in prompt


def test_portal_tuition_does_not_synthesize_empty_academic_card():
    tuition_card = CardSynthesizer.synthesize_for_domain(
        domain="PORTAL",
        tool_name="action_portal_get_tuition",
        data={"reportType": "TUITION", "tuitions": [{"year": "2026", "semesterName": "2026년 2학기"}], "count": 1},
    )
    assert tuition_card is None

    valid_card = CardSynthesizer.synthesize_for_domain(
        domain="PORTAL",
        tool_name="action_portal_get_academic_record",
        data={"koreanName": "홍길동", "departmentName": "컴퓨터공학부", "acquiredCredits": "100"},
    )
    assert valid_card is not None
    assert valid_card.type == "ACADEMIC_INFO"


def test_schedule_intent_and_timeless_job_confirmation_defaults_to_interval():
    import json
    from app.agent.confirmation import build_job_confirmation
    from app.agent.state import AgentTask
    from app.agent.turn_context import CallOutcome
    from app.tools.agent_job_tool import SCHEDULE_INTENT_RE, ScheduleAgentJobTool

    assert SCHEDULE_INTENT_RE.search("컴공 공지 올라오면 알려줘")
    assert SCHEDULE_INTENT_RE.search("컴공 공지 알림 설정해줘")
    assert not SCHEDULE_INTENT_RE.search("공지 알림이 뭐야?")
    assert not SCHEDULE_INTENT_RE.search("성적 공개 알림 오는지 궁금해")
    assert not SCHEDULE_INTENT_RE.search("주차자리 알림 기능 있어?")

    task = AgentTask(
        task_id="t-watch",
        messages=[
            {"role": "user", "content": "컴공 공지 올라오면 알려줘"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "search_notices", "arguments": json.dumps({"keywords": "컴퓨터공학부"})},
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call_1",
                "name": "search_notices",
                "content": json.dumps({"items": [{"title": "공지1", "url": "https://www.inu.ac.kr/1"}]}),
            },
        ],
    )
    outcome = CallOutcome()
    build_job_confirmation(
        task,
        outcome,
        "call_2",
        ScheduleAgentJobTool(),
        {"goal": "컴퓨터공학부 새 공지 알림", "condition": "new_items"},
    )
    assert outcome.pending is not None
    bound = outcome.pending.payload["bound_args"]
    assert bound["repeatType"] == "INTERVAL"
    assert bound["intervalMinutes"] == 60
    details = outcome.pending.payload["confirmation"]["details"]
    assert details[0]["label"] == "일정"
    assert details[0]["value"].startswith("60분마다")
    assert any(ev.event_type == "CONFIRM_REQUIRED" for ev in outcome.pause_events)

    # targetTime provided still defaults to EVERYDAY
    outcome_timed = CallOutcome()
    build_job_confirmation(
        task,
        outcome_timed,
        "call_3",
        ScheduleAgentJobTool(),
        {"goal": "컴공 공지 매일 아침 알림", "condition": "new_items", "targetTime": "09:00"},
    )
    assert outcome_timed.pending is not None
    assert outcome_timed.pending.payload["bound_args"]["repeatType"] == "EVERYDAY"

    # explicit EVERYDAY without targetTime still errors
    outcome_bad = CallOutcome()
    build_job_confirmation(
        task,
        outcome_bad,
        "call_4",
        ScheduleAgentJobTool(),
        {"goal": "컴공 공지", "condition": "new_items", "repeatType": "EVERYDAY"},
    )
    assert outcome_bad.pending is None
    assert "HH:mm" in (outcome_bad.content or "")


def test_round3_prompt_discipline_rules():
    from app.agent.prompts import build_agent_system_prompt

    prompt = build_agent_system_prompt(client="WEB", has_action_runner=True)
    assert "React" in prompt and "HTML/CSS" in prompt
    assert "과거 학년도 공지" in prompt
    assert "다음 학기·다음 연도 일정" in prompt
    assert "schedule_agent_job" in prompt
    assert "후속 턴 모두에서" in prompt
    assert "sugang.inu.ac.kr" in prompt
    assert "cyber.inu.ac.kr" in prompt


def test_sugang_no_assist_policy_across_prompt_guard_and_guide():
    from app.agent.prompts import build_agent_system_prompt
    from app.agent.skills import get_guide_body
    from app.tools.campus_web_fetch import validate_inu_url

    prompt = build_agent_system_prompt(client="WEB", has_action_runner=True)
    assert "수강신청 정보 안내" in prompt
    assert "직접 접속·대행·대기열 우회·새로고침 스크립트" in prompt
    assert "sugang.inu.ac.kr" in prompt
    assert "https://lms.inu.ac.kr" in prompt

    ok, msg = validate_inu_url("https://sugang.inu.ac.kr/")
    assert ok is False
    assert "도움을 제공하지 않습니다" in msg

    guide = get_guide_body("portal") or ""
    assert "수강신청 정보 안내" in guide
    assert "직접 접속·대행·대기열 우회" in guide


def test_browser_controller_preserves_selected_state_and_prompt_rule():
    from app.agent.browser.controller import BrowserCapabilities, BrowserController, format_snapshot
    from app.agent.prompts import build_agent_system_prompt

    state = {}
    ctrl = BrowserController(state, BrowserCapabilities(client_actions=True, is_app=True), "t-sel")
    ctrl._set_client_page({
        "url": "https://erp.inu.ac.kr:8443/nx/",
        "title": "개인학적조회",
        "text": "탭 테스트",
        "elements": [
            {"ref": "e1", "kind": "button", "name": "외국어자격정보", "selected": True},
            {"ref": "e2", "kind": "button", "name": "기본정보", "selected": False},
        ],
    }, op="open")
    assert state["elements"][0].get("selected") is True
    assert state["elements"][1].get("selected") is False
    rendered = format_snapshot(state)
    assert '"외국어자격정보" (선택됨)' in rendered
    assert '"기본정보" (선택됨)' not in rendered

    prompt = build_agent_system_prompt(client="WEB", has_action_runner=True)
    assert "[사이트 메뉴]" in prompt
    assert "(선택됨)" in prompt
    assert "대신 로그인할 수 없다" in prompt
    assert "use_device=true" in prompt
