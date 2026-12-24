"""
app/agent/guards.py 가드 및 보정 유틸리티 단위 테스트
"""
from types import SimpleNamespace

from app.agent.guards import (
    _MenuPathGuard,
    _TokenSanitizer,
    _brief_for_broad_question,
    _parse_leaked_calls,
)


def test_token_sanitizer_holds_partial_special_token_and_mutes_leaked_call():
    san = _TokenSanitizer()
    assert san.feed("안녕<|th") == "안녕"
    assert san.feed("ought|>하세요") == "하세요"
    assert san.feed(" cal") == " "
    assert san.feed("l:search_notices{}") == ""
    assert san.muted is True
    assert san.flush() == ""


def test_menu_path_guard_rewrites_unverified_menu_paths():
    guard = _MenuPathGuard("포털 > 학사 > 수강신청")
    out = guard.feed("포털 > 학사 > 수강신청에서 확인하세요.\n")
    assert "수강신청" in out
    fake = guard.feed("포털 > 없는메뉴 > 가짜경로에서 신청하세요.\n")
    assert "가짜경로" not in fake
    assert "관련 메뉴" in fake


def test_parse_leaked_calls_recovers_valid_tools_only():
    calls, prefix = _parse_leaked_calls(
        '잠시만요 call:search_notices{keywords:["장학금"],read_top:2} call:unknown_tool{}',
        {"search_notices"},
    )
    assert prefix == "잠시만요"
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "search_notices"
    assert calls[0]["function"]["arguments"] == {"keywords": ["장학금"], "read_top": 2}


def test_brief_for_broad_question_keeps_first_item_only():
    raw = '{"results": [{"title": "A"}, {"title": "B"}, {"title": "C"}]}'
    import json
    parsed = json.loads(_brief_for_broad_question(raw))
    assert len(parsed["results"]) == 1
    assert parsed["other_open_count"] == 2


def test_has_required_auth_allows_standalone_agent_for_schedule_job():
    from app.agent.policy import has_required_auth

    assert has_required_auth("schedule_agent_job", None, {"auth": "", "agent_user_id": "user_1"}) is True
    assert has_required_auth("schedule_agent_job", None, {"auth": "", "agent_user_id": ""}) is False
    assert has_required_auth("action_manage_reminder", None, {"auth": "", "agent_user_id": "user_1"}) is False
    assert has_required_auth("action_manage_reminder", None, {"auth": "intip_jwt", "agent_user_id": ""}) is True


def test_sanitize_user_facing_text_strips_leaked_call_blocks():
    from app.agent.output_guard import sanitize_user_facing_text

    assert sanitize_user_facing_text("call:discover_tools{query:확정전 성적 조회}") == ""
    assert sanitize_user_facing_text("call:관련 기능{query:확정전 성적 조회}") == ""
    assert sanitize_user_facing_text("확인해 볼게요. call:discover_tools{query:성적}") == "확인해 볼게요."


def test_evaluate_no_tool_guards_retries_on_leaked_call_start():
    from app.agent.loop_step import LoopState, evaluate_no_tool_guards
    from app.agent.state import AgentTask

    task = AgentTask(task_id="t_leak", messages=[{"role": "user", "content": "올라오면 알려줄 수 있어?"}])
    ls = LoopState()
    retry, _, _, _, _ = evaluate_no_tool_guards(
        task,
        ls,
        "call:discover_tools{query:확정전 성적 조회}",
        [],
        False,
        followup_hold=False,
        absence_hold=False,
        declined_pending=False,
        zero_tool_hold=False,
        date_hold=False,
        assign_call_ids_fn=lambda r: [],
    )
    assert retry is True
    assert ls.retried_broken_call is True


def test_normalize_options_flattens_nested_and_literal_list_items():
    from app.agent.control_tools import normalize_options

    assert normalize_options([["매일 아침"], ["3시간마다"]]) == ["매일 아침", "3시간마다"]
    assert normalize_options(["['매일 아침']", '["매일 밤"]']) == ["매일 아침", "매일 밤"]
    assert normalize_options([{"label": "1시간마다"}, {"value": "매일 저녁"}]) == ["1시간마다", "매일 저녁"]
    assert normalize_options([["중복"], "중복", ""]) == ["중복"]
