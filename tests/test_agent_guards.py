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
