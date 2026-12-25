"""
단독 앱 인증 라우팅, 401 분류 통합, 출처 티어 만료 오표시 차단 단위 테스트
"""
import json
from types import SimpleNamespace

from app.agent.confirmation import build_job_confirmation
from app.agent.state import AgentTask
from app.agent.tool_selector import apply_source_tier
from app.agent.turn_context import CallOutcome
from app.llm.schemas import ChatRequest
from app.orchestrator.executors.server_tool import _handle_tool_error_result


def test_server_tool_classifies_401_for_agent_self_category():
    tool = SimpleNamespace(name="manage_agent_memory", category="AGENT_SELF")
    req = ChatRequest(message="기억해줘", client_context={"isApp": True})
    status_state, status_title, summary_out, _card_ev = _handle_tool_error_result(
        tool=tool,
        res={"error": "Unauthorized", "status_code": 401, "auth_required": True},
        request=req,
        emitted_cards=set(),
        tool_display_name="장기 기억 관리",
        tt_tool=False,
    )
    assert status_state == "completed"
    assert "로그인 필요" in status_title
    assert "[인증 필요 (401 Unauthorized)]" in summary_out
    assert "[시스템 오류 고지]" not in summary_out


def test_apply_source_tier_hides_intip_expiry_message_without_token():
    task_no_tok = AgentTask(client="APP", messages=[{"role": "user", "content": "내 시간표 알려줘"}])
    task_no_tok.source_tier = {"turn": 1, "kind": "timetable", "stage": "fast"}
    note_no_tok = apply_source_tier(
        task_no_tok,
        "api_timetable",
        '{"error": "status 401 unauthorized"}',
        has_intip_token=False,
    )
    assert "인팁 로그인이 만료돼" not in note_no_tok
    assert task_no_tok.source_tier["stage"] == "canonical"

    task_with_tok = AgentTask(client="APP", messages=[{"role": "user", "content": "내 시간표 알려줘"}])
    task_with_tok.source_tier = {"turn": 1, "kind": "timetable", "stage": "fast"}
    note_with_tok = apply_source_tier(
        task_with_tok,
        "api_timetable",
        '{"error": "status 401 unauthorized"}',
        has_intip_token=True,
    )
    assert "인팁 로그인이 만료돼" in note_with_tok


def test_server_tool_401_regex_avoids_bus_number_and_gates_timetable_expiry():
    bus_tool = SimpleNamespace(name="api_bus", category="BUS")
    req = ChatRequest(message="401번 버스", client_context={"isApp": False})
    status_state, _title, summary_out, _card = _handle_tool_error_result(
        tool=bus_tool,
        res={"error": "401번 버스 노선 정보 조회 지연 (timeout 4012ms)"},
        request=req,
        emitted_cards=set(),
        tool_display_name="버스 조회",
        tt_tool=False,
    )
    assert status_state == "failed"
    assert "[시스템 오류 고지]" in summary_out
    assert "401 Unauthorized" not in summary_out

    tt_tool = SimpleNamespace(name="api_timetable", category="TIMETABLE")
    _st, _t, tt_no_tok, _c = _handle_tool_error_result(
        tool=tt_tool,
        res={"error": "status 401 unauthorized", "status_code": 401},
        request=req,
        emitted_cards=set(),
        tool_display_name="시간표",
        tt_tool=True,
        has_intip_token=False,
    )
    assert "인팁 로그인이 만료됐을 수 있습니다" not in tt_no_tok

    _st, _t, tt_with_tok, _c = _handle_tool_error_result(
        tool=tt_tool,
        res={"error": "status 401 unauthorized", "status_code": 401},
        request=req,
        emitted_cards=set(),
        tool_display_name="시간표",
        tt_tool=True,
        has_intip_token=True,
    )
    assert "인팁 로그인이 만료됐을 수 있습니다" in tt_with_tok


def test_build_job_confirmation_skips_intip_redirect_for_standalone_user():
    base_messages = [
        {"role": "user", "content": "장학 공지 올라오면 매일 9시에 알려줘"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "tc1",
                    "type": "function",
                    "function": {
                        "name": "search_notices",
                        "arguments": json.dumps({"keywords": ["장학"], "boards": ["장학금"]}, ensure_ascii=False),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "tc1",
            "name": "search_notices",
            "content": json.dumps({"results": [{"title": "2026 국가장학금 안내", "url": "https://www.inu.ac.kr/1"}]}, ensure_ascii=False),
        },
    ]
    tool = SimpleNamespace(name="schedule_agent_job")
    args = {"goal": "장학 공지 알림", "condition": "new_items", "repeatType": "EVERYDAY", "targetTime": "09:00"}

    # INTIP 토큰 없음 -> 리다이렉트 없이 승인 카드 생성
    task_standalone = AgentTask(client="APP", messages=list(base_messages))
    outcome_standalone = CallOutcome()
    build_job_confirmation(task_standalone, outcome_standalone, "tc2", tool, args, has_intip_token=False)
    assert outcome_standalone.pending is not None
    assert outcome_standalone.pending.kind == "confirmation"

    # INTIP 토큰 있음 -> 기존 action_notice_keyword 리다이렉트 유지
    task_intip = AgentTask(client="APP", messages=list(base_messages))
    outcome_intip = CallOutcome()
    build_job_confirmation(task_intip, outcome_intip, "tc2", tool, args, has_intip_token=True)
    assert outcome_intip.pending is None
    assert "action_notice_keyword" in (outcome_intip.content or "")
