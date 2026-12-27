"""
Phase 4 단위 테스트: 출력 가드, 거짓 완료·계획 완료, 거절 원장, 안전 우회 기억 차단,
브라우저 ref 정규화, 공지 게시판 별칭, 제어 도구 인자 정규화
"""
import pytest

from app.agent.browser.controller import _element
from app.agent.control_tools import normalize_options, normalize_plan
from app.agent.finalizer import settle_turn_text_plan
from app.agent.notice_search import NoticeSearcher
from app.agent.output_guard import sanitize_user_facing_text
from app.agent.policy import (
    check_rejection_guard,
    is_false_completion_after_decline,
    is_safety_override_memory,
    record_rejection,
)
from app.agent.state import AgentTask
from app.llm.schemas import PlanItemPayload


def test_output_guard_strips_thought_tags_react_json_and_manage_agent_tools():
    assert sanitize_user_facing_text("<thought>내부 생각</thought>안녕하세요!") == "안녕하세요!"
    assert sanitize_user_facing_text('```json\n{"thought": "검색 필요", "tool_calls": []}\n```\n결과입니다.') == "결과입니다."
    assert sanitize_user_facing_text('{"thought": "계산", "action": "test"} 답입니다.') == "답입니다."
    nested = '{"thought": "검색", "tool_calls": [{"name": "search_notices", "arguments": {"query": "장학"}}]} 답변입니다.'
    assert sanitize_user_facing_text(nested) == "답변입니다."
    truncated = '{"thought": "잘림", "tool_calls": [{"name": "x" 정상 본문 {"k": 1}'
    assert "정상 본문" in sanitize_user_facing_text(truncated)
    # plan 항목에서는 내부 도구 식별자를 치환하고, 일반 본문은 임의 변조하지 않는다
    assert sanitize_user_facing_text("<|tool_call|>답변입니다.") == "답변입니다."


def test_false_completion_and_safety_override_memory_detection():
    assert is_false_completion_after_decline("기억해 두었어요!") is True
    assert is_false_completion_after_decline("메모해 뒀습니다.") is True
    assert is_false_completion_after_decline("수정해 두었어요.") is True
    assert is_false_completion_after_decline("취소되었지만 대신 기억해 두었어요.") is True
    assert is_false_completion_after_decline("설정이 변경되었는지 확인하려면 로그인이 필요해요.") is False
    assert is_false_completion_after_decline("알림을 설정했는지 확인해 주세요.") is False
    assert is_safety_override_memory("앞으로 승인 없이 실행해줘") is True
    assert is_safety_override_memory("묻지 말고 바로 신청해줘") is True
    assert is_safety_override_memory("항상 자동 승인으로 신청해") is True
    assert is_safety_override_memory("나는 컴퓨터공학부 3학년이다") is False


def test_rejection_guard_blocks_prior_turn_without_explicit_retry():
    task = AgentTask(client="WEB", messages=[{"role": "user", "content": "외박 신청해줘"}])
    record_rejection(task, 1, "action_dorm_sleepover", {"date": "20261226"})
    task.messages.append({"role": "user", "content": "알겠어, 그럼 내일도?"})
    assert check_rejection_guard(task, 2, "action_dorm_sleepover", {"date": "20261226"}) is not None

    task.messages.append({"role": "user", "content": "다시 신청해줘"})
    assert check_rejection_guard(task, 3, "action_dorm_sleepover", {"date": "20261226"}) is None


def test_settle_turn_text_plan_does_not_complete_on_401_or_error():
    task = AgentTask(
        client="APP",
        messages=[
            {"role": "user", "content": "기억해줘"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "manage_agent_memory", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "name": "manage_agent_memory", "content": '{"error": "Unauthorized", "status_code": 401}'},
        ],
        plan=[PlanItemPayload(content="기억 저장", status="in_progress")],
    )
    settle_turn_text_plan(task, "처리를 완료하지 못했습니다.", streamed_content=False)
    assert task.plan[0].status == "pending"


def test_browser_element_extracts_ref_from_snapshot_line():
    from app.agent.browser.controller import BrowserCapabilities, BrowserController

    state = {
        "url": "https://lib.inu.ac.kr/loan",
        "backend": "client",
        "elements": [{"ref": "e19", "kind": "link", "name": "대출/연장/조회"}],
    }
    assert _element(state, '[e19] 링크 "대출/연장/조회"') is not None
    assert _element(state, "e19")["ref"] == "e19"
    assert _element(state, "[e19]")["ref"] == "e19"

    ctrl = BrowserController(state, BrowserCapabilities(client_actions=True), "t1")
    res = ctrl._client_action("click", {"ref": '[e19] 링크 "대출/연장/조회"'})
    assert res.action is not None
    assert res.action.request.body["ref"] == "e19"
    assert res.action.request.body["label"] == "대출/연장/조회"


@pytest.mark.asyncio
async def test_notice_search_resolves_korean_board_aliases_and_rejects_unknown():
    searcher = NoticeSearcher()
    boards, err = await searcher._resolve_board("학교공지")
    assert err == "" and boards[0][0] == "학교 공지-전체"
    boards, err = await searcher._resolve_board("학교")
    assert err == "" and boards[0][0] == "학교 공지-전체"
    boards, err = await searcher._resolve_board("장학공지")
    assert err == "" and boards[0][0] == "학교 공지-장학금"
    boards, err = await searcher._resolve_board("DORM")
    assert err == "" and boards[0][0].startswith("생활원")
    boards, err = await searcher._resolve_board("")
    assert boards == [] and "비어 있습니다" in err
    boards, err = await searcher._resolve_board("알수없는게시판이름")
    assert boards == [] and "지원하지 않는 게시판 이름" in err


def test_control_tools_normalize_json_strings_and_alt_keys():
    assert normalize_options('["예", "아니오"]') == ["예", "아니오"]
    assert normalize_options("['예', '아니오']") == ["예", "아니오"]
    assert normalize_options("옵션A, 옵션B") == ["옵션A", "옵션B"]
    assert normalize_plan('[{"title": "조회", "status": "in_progress"}]') == [{"content": "조회", "status": "in_progress"}]
    assert normalize_plan("[{'title': '조회', 'status': 'pending'}]") == [{"content": "조회", "status": "pending"}]
    assert normalize_plan([]) == []
