"""
Issue #253 단위 테스트:
- _domain_for_action 접두사 우선 분류
- 범용 SSV PII 제거, GRADE 폴백 파싱, 내부 상대 .do URL 제거
- BrowserController ERP .do URL 가드
- LIB_CANCEL_SEAT 규칙 스펙 및 MUTATION 지정
- CampusSiteDirectoryTool 90+ 통합 디렉터리 및 비-학과 공지 오염 방지
- client_action 일시정지 시 안전한 서버 읽기 전용 형제 도구 선실행 및 순서 보존
- browser_open 성공 시 SiteMenuMap 검증 메뉴 바로가기 주입
"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.agent.browser.controller import BrowserCapabilities, BrowserController
from app.agent.interrupts import close_pending
from app.agent.loop_step import LoopState, run_tool_batch
from app.agent.state import AgentTask, PendingInterrupt
from app.agent.turn_context import CallOutcome, RunContext, _domain_for_action
from app.core.ssv_parser import normalize_action_callback_data, parse_ssv_envelope_generic
from app.rules.catalog import DEFAULT_ACTION_RULES
from app.tools.action_tool import ClientActionTool
from app.tools.campus_site_directory import CampusSiteDirectoryTool
from app.agent.tool_execution import _compact_action_data_for_llm, append_sitemap_hints
from app.agent.site_map import site_menu_map


def test_domain_for_action_prefix_priority():
    assert _domain_for_action("act_portal_get_course_eval_status_ab12", "PORTAL") == "PORTAL"
    assert _domain_for_action("PORTAL_GET_PROVISIONAL_GRADES", "PORTAL") == "PORTAL"
    assert _domain_for_action("act_portal_get_grade_report_cd34", "PORTAL") == "GRADE"
    assert _domain_for_action("act_portal_get_semester_grades_ef56", "PORTAL") == "GRADE"
    assert _domain_for_action("act_portal_get_student_timetable_7890", "PORTAL") == "TIMETABLE"
    assert _domain_for_action("act_lms_get_courses_1111", "LMS") == "LMS"
    assert _domain_for_action("act_lib_cancel_seat_2222", "LIBRARY") == "LIBRARY"
    assert _domain_for_action("act_portal_get_dormitory_student_info_3333", "DORM") == "DORM"


def test_generic_ssv_strips_pii_and_internal_do_url():
    ssv = (
        "SSV:utf-8\x1eErrorCode:int=0\x1eErrorMsg:string=\x1e"
        "Dataset:DS_DATA\x1e"
        "_RowType_\x1fstuno\x1fkorNm\x1fhandpNo\x1fbirthDt\x1fsbjtNm\x1fevalYn\x1e"
        "N\x1f202001518\x1f홍길동\x1f010-1234-5678\x1f20010101\x1f운영체제\x1fN\x1e"
    )
    generic = parse_ssv_envelope_generic({"actionId": "PORTAL_GET_COURSE_EVAL_STATUS", "ssv": ssv})
    assert generic is not None
    assert generic["datasets"]["DS_DATA"] == [{"sbjtNm": "운영체제", "evalYn": "N"}]

    # Already-sanitized callback payload still strips relative .do url
    cleaned, err = normalize_action_callback_data(
        "PORTAL",
        {
            "actionId": "PORTAL_GET_COURSE_EVAL_STATUS",
            "url": "/uni/scor/CrevCtr/findUseAllChk.do",
            "datasets": {"DS_DATA": [{"sbjtNm": "운영체제", "evalYn": "N"}]},
        },
        action_id="PORTAL_GET_COURSE_EVAL_STATUS",
    )
    assert err is None
    assert "url" not in cleaned

    # GRADE fallback parses generic SSV instead of throwing session-expired error
    grade_fb, g_err = normalize_action_callback_data(
        "GRADE",
        {"actionId": "PORTAL_GET_PROVISIONAL_GRADES", "ssv": ssv},
        action_id="PORTAL_GET_PROVISIONAL_GRADES",
    )
    assert g_err is None
    assert grade_fb["datasets"]["DS_DATA"] == [{"sbjtNm": "운영체제", "evalYn": "N"}]

    compacted = _compact_action_data_for_llm(
        "PORTAL",
        {"ok": True, "url": "/uni/scor/CrevCtr/findUseAllChk.do", "ssv": ssv, "rowCount": 1},
    )
    assert "url" not in compacted
    assert "ssv" not in compacted
    assert compacted["rowCount"] == 1


@pytest.mark.asyncio
async def test_browser_controller_blocks_erp_do_endpoints():
    ctrl = BrowserController({}, BrowserCapabilities(client_actions=True, snapshot=True), "t1")
    res = await ctrl.run("browser_open", {"url": "https://erp.inu.ac.kr:8443/nx/uni/scor/CrevCtr/findUseAllChk.do"})
    assert res.action is None
    payload = json.loads(res.content or "{}")
    assert "내부 데이터 통신 주소" in payload["error"]


@pytest.mark.asyncio
async def test_lib_cancel_seat_rule_builds_delete_instruction():
    rule = DEFAULT_ACTION_RULES["LIB_CANCEL_SEAT"]
    assert rule.action_type == "MUTATION"
    assert rule.requires_confirmation is True
    tool = ClientActionTool(rule)
    inst = await tool.execute({"seatCharge": 1044403}, {})
    assert inst.request.method == "POST"
    assert inst.request.url == "https://lib.inu.ac.kr/pyxis-api/1/api/seat-charges/1044403"
    assert inst.request.params == {"_method": "delete", "smufMethodCode": "MOBILE"}


@pytest.mark.asyncio
async def test_unified_campus_site_directory_covers_all_sites_without_notice_pollution():
    CampusSiteDirectoryTool._cached_sites = None
    sites = CampusSiteDirectoryTool._load_sites()
    assert len(sites) >= 85
    hosts = {h for s in sites for h in s.get("allowed_hosts") or []}
    for expected in ("ctl.inu.ac.kr", "intern.inu.ac.kr", "safetylabs.inu.ac.kr", "inucoop.com", "rule.inu.ac.kr", "fm.inu.ac.kr", "cse.inu.ac.kr", "sports.inu.ac.kr"):
        assert expected in hosts

    sports_entry = next(s for s in sites if "sports.inu.ac.kr" in (s.get("allowed_hosts") or []))
    assert sports_entry["base_url"].startswith("https://")

    tool = CampusSiteDirectoryTool()
    res_dept = await tool.execute({"query": "산경과 과사"}, {"agent_browser": True})
    assert any("ime.inu.ac.kr" in m["base_url"] for m in res_dept["matches"])

    res_ctl = await tool.execute({"query": "교육혁신본부"}, {"agent_browser": True})
    assert any("ctl.inu.ac.kr" in m["base_url"] for m in res_ctl["matches"])

    res_notice = await tool.execute({"query": "공지사항"}, {"agent_browser": True})
    assert res_notice["matches"][0]["site_id"] == "inu_main"


@pytest.mark.asyncio
async def test_run_tool_batch_preexecutes_readonly_server_siblings_on_client_action_pause():
    task = AgentTask(client="WEB")
    rt = RunContext(
        client="WEB",
        client_context={},
        exec_context={},
        has_action_runner=True,
        is_app=False,
    )
    ls = LoopState()
    call_log = []

    async def fake_handle(t, r, tc, outcome):
        name = tc["function"]["name"]
        call_log.append(name)
        if name == "action_portal_get_academic_record":
            outcome.pending = PendingInterrupt(
                kind="client_action",
                tool_call_id=tc["id"],
                tool_name=name,
                payload={"action_id": "act_1"},
            )
            return
        if name == "search_notices":
            outcome.content = json.dumps({"count": 2, "results": []}, ensure_ascii=False)
            return
        if name == "search_knowledge":
            outcome.content = json.dumps({"count": 1, "results": []}, ensure_ascii=False)
            return
        outcome.content = "{}"
        if False:
            yield None

    async def fake_pause(t, outcome):
        t.pending = outcome.pending
        if False:
            yield None

    async def fake_finalize(t, r, note):
        if False:
            yield None

    batch = [
        {"id": "c1", "function": {"name": "action_portal_get_academic_record", "arguments": {}}},
        {"id": "c2", "function": {"name": "search_notices", "arguments": {"keywords": ["장학"]}}},
        {"id": "c3", "function": {"name": "browser_open", "arguments": {"url": "https://www.inu.ac.kr"}}},
        {"id": "c4", "function": {"name": "search_knowledge", "arguments": {"query": "장학 기준"}}},
    ]

    async for _ev, _ret in run_tool_batch(
        task, rt, ls, batch,
        handle_call_fn=fake_handle,
        pause_fn=fake_pause,
        finalize_fn=fake_finalize,
    ):
        pass

    assert call_log == ["action_portal_get_academic_record", "search_notices", "search_knowledge"]
    assert task.pending is not None
    after = task.pending.payload["after_calls"]
    assert [(x["id"], x["completed"]) for x in after] == [
        ("c2", True),
        ("c3", False),
        ("c4", True),
    ]

    close_pending(task, json.dumps({"ok": True}))
    appended = task.messages[-4:]
    assert [m["tool_call_id"] for m in appended] == ["c1", "c2", "c3", "c4"]
    assert json.loads(appended[1]["content"])["count"] == 2
    assert json.loads(appended[2]["content"])["skipped"] is True
    assert json.loads(appended[3]["content"])["count"] == 1


@pytest.mark.asyncio
async def test_append_sitemap_hints_only_injects_verified_menus():
    with patch.object(
        site_menu_map,
        "lookup_menus",
        new=AsyncMock(return_value=[{"label": "장학(유니)포인트 내역", "url": "https://starinu.inu.ac.kr/ptfol/imng/eflnMlgDtls/index.do"}]),
    ):
        enriched = await append_sitemap_hints(
            "https://starinu.inu.ac.kr/index.do?paramStart=paramStart",
            "[현재 페이지] STARinU\nURL: https://starinu.inu.ac.kr/index.do?paramStart=paramStart",
            "유니포인트 내역",
        )
        assert "[자동 확인된 사이트 메뉴 바로가기]" in enriched
        assert "eflnMlgDtls/index.do" in enriched

        # Non-root page without matching token does not inject unrelated menus
        unchanged = await append_sitemap_hints(
            "https://starinu.inu.ac.kr/some/other/page.do",
            "[현재 페이지] 기타\nURL: https://starinu.inu.ac.kr/some/other/page.do",
            "식당 메뉴",
        )
        assert "[자동 확인된 사이트 메뉴 바로가기]" not in unchanged


def test_generic_ssv_preserves_hp_credits_and_rejects_html_garbage():
    ssv = (
        "SSV:utf-8\x1eErrorCode:int=0\x1eErrorMsg:string=\x1e"
        "Dataset:DS_CRS\x1e"
        "_RowType_\x1fSTUNO\x1fEMAIL\x1fscNm\x1fhp\x1e"
        "N\x1f202001518\x1fa@inu.ac.kr\x1f알고리즘\x1f3\x1e"
    )
    cleaned, err = normalize_action_callback_data(
        "PORTAL", {"ssv": ssv}, action_id="PORTAL_GET_PROVISIONAL_GRADES"
    )
    assert err is None
    assert cleaned["datasets"]["DS_CRS"] == [{"scNm": "알고리즘", "hp": "3"}]

    for dom, aid in [("PORTAL", "PORTAL_GET_COURSE_EVAL_STATUS"), ("GRADE", "PORTAL_GET_SEMESTER_GRADES")]:
        res, g_err = normalize_action_callback_data(dom, {"ssv": "<html><body>login</body></html>"}, action_id=aid)
        assert res is None
        assert g_err is not None

    empty_code, e_err = normalize_action_callback_data(
        "PORTAL", {"ssv": "SSV:utf-8\x1eErrorCode:string=\x1e"}, action_id="PORTAL_GET_ATTENDANCE_APPEALS"
    )
    assert empty_code is None
    assert e_err is not None


def test_is_safe_parallel_server_readonly_blocks_auto_safe_mutation_and_browse():
    from app.agent.loop_step import _is_safe_parallel_server_readonly
    from app.tools.registry import tool_registry

    rt_auto = RunContext(
        client="WEB",
        client_context={},
        exec_context={"agent_user_id": "u1", "x_agent_auth": "tok"},
        has_action_runner=True,
        is_app=False,
        autonomy_level="auto_safe",
    )
    mem_tool = SimpleNamespace(name="manage_agent_memory", category="AGENT_SELF", requires_confirmation=False)
    browse_tool = SimpleNamespace(name="campus_client_browse", category="CAMPUS_BROWSE", requires_confirmation=False)

    def fake_get_tool(name):
        return {"manage_agent_memory": mem_tool, "campus_client_browse": browse_tool}.get(name)

    with patch.object(tool_registry, "get_tool", side_effect=fake_get_tool):
        assert _is_safe_parallel_server_readonly(
            {"id": "x1", "function": {"name": "manage_agent_memory", "arguments": {"action": "ADD", "factText": "test"}}},
            rt_auto,
        ) is False
        assert _is_safe_parallel_server_readonly(
            {"id": "x2", "function": {"name": "campus_client_browse", "arguments": {"url": "https://starinu.inu.ac.kr"}}},
            rt_auto,
        ) is False
        assert _is_safe_parallel_server_readonly(
            {"id": "x3", "function": {"name": "schedule_agent_job", "arguments": {"goal": "test"}}},
            rt_auto,
        ) is False
        assert _is_safe_parallel_server_readonly(
            {"id": "x4", "function": {"name": "search_notices", "arguments": "not_a_dict"}},
            rt_auto,
        ) is False

