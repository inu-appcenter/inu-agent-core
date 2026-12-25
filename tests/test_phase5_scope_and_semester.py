"""
Phase 5 단위 테스트: 범위 외 오탐 해소, 학기/계절학기 경계 산출, DEVICE_SAFE_ACTIONS 카탈로그 불변식
"""
from datetime import datetime

from app.agent.jobs.recipe import DEVICE_SAFE_ACTIONS
from app.orchestrator.prompts import classify_out_of_scope, get_current_semester
from app.rules.catalog import DEFAULT_ACTION_RULES


def test_classify_out_of_scope_allows_winter_course_query_and_blocks_pure_coding():
    assert classify_out_of_scope("2026 동계 파이썬 찾아줘") is None
    assert classify_out_of_scope("Python 계절학기 개설 과목") is None
    assert classify_out_of_scope("이번 하계 계절학기 자바 분반 시간표") is None
    assert classify_out_of_scope("") is None
    assert classify_out_of_scope("파이썬 퀵정렬 코드 짜줘") == "coding"


def test_get_current_semester_distinguishes_vacation_and_seasonal_boundaries():
    assert get_current_semester(datetime(2026, 2, 28)) == "2025학년도 2학기 (겨울계절/방학)"
    assert get_current_semester(datetime(2026, 3, 1)) == "2026학년도 1학기"
    assert get_current_semester(datetime(2026, 6, 21)) == "2026학년도 1학기"
    assert get_current_semester(datetime(2026, 6, 22)) == "2026학년도 1학기 (여름계절/방학)"
    assert get_current_semester(datetime(2026, 8, 31)) == "2026학년도 1학기 (여름계절/방학)"
    assert get_current_semester(datetime(2026, 9, 1)) == "2026학년도 2학기"
    assert get_current_semester(datetime(2026, 12, 21)) == "2026학년도 2학기"
    assert get_current_semester(datetime(2026, 12, 22)) == "2026학년도 2학기 (겨울계절/방학)"
    assert get_current_semester(datetime(2027, 1, 15)) == "2026학년도 2학기 (겨울계절/방학)"


def test_device_safe_actions_all_exist_in_rule_catalog():
    registered_ids = set(DEFAULT_ACTION_RULES.keys())
    missing = sorted(action_id for action_id in DEVICE_SAFE_ACTIONS if action_id not in registered_ids)
    assert missing == [], f"미등록 DEVICE_SAFE_ACTIONS 발견: {missing}"
