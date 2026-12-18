"""
2단계 품질 개선(데이터 소스 라우팅 일원화, 도구 출력 구조화, 프롬프트 경량화) 단위·회귀 테스트
"""
from datetime import date
import json
from unittest.mock import AsyncMock

import pytest

from app.agent.notice_search import NoticeSearcher
from app.agent.observation import cafeteria_calendar_header, enrich_tool_observation
from app.agent.prompts import build_agent_system_prompt


def test_cafeteria_calendar_header_resolves_exact_iso_week():
    # 2026-12-14는 월요일
    today = date(2026, 12, 14)
    header = cafeteria_calendar_header({"cafeteria": "학생식당", "day": 3}, today=today)
    assert "오늘: 2026-12-14(월)" in header
    assert "조회 대상: 2026-12-16(수)" in header
    assert "수 12/16" in header
    assert "일 12/20" in header

    enriched = enrich_tool_observation("api_cafeteria", {"day": 1}, '{"menu": []}', today=today)
    assert enriched.startswith("[식단 날짜 기준]")
    assert '{"menu": []}' in enriched


def test_observation_enriches_knowledge_only_when_results_exist():
    non_empty = '{"count": 2, "results": [{"id": "K1"}]}'
    out = enrich_tool_observation("search_knowledge", {}, non_empty)
    assert "[규정 대조]" in out

    empty = '{"count": 0, "results": []}'
    assert enrich_tool_observation("search_knowledge", {}, empty) == empty


@pytest.mark.asyncio
async def test_search_notices_adds_routing_hint_for_job_and_starinu(monkeypatch):
    searcher = NoticeSearcher()
    monkeypatch.setattr(searcher, "_get", AsyncMock(return_value=("", "mock")))

    raw_job = await searcher.search({"keywords": ["추천채용"], "boards": ["전체"]})
    data_job = json.loads(raw_job)
    assert "routing_hint" in data_job
    assert "job.inu.ac.kr" in data_job["routing_hint"]
    assert "read_site_guide('job')" in data_job["routing_hint"]

    raw_starinu = await searcher.search({"keywords": ["유니포인트"], "boards": ["전체"]})
    data_starinu = json.loads(raw_starinu)
    assert "routing_hint" in data_starinu
    assert "starinu" in data_starinu["routing_hint"]


def test_system_prompt_has_explicit_4_source_routing_and_is_compact():
    prompt = build_agent_system_prompt("WEB", has_action_runner=True, browser_mode="client")
    assert "job.inu.ac.kr" in prompt
    assert 'read_site_guide("job")' in prompt
    assert 'read_site_guide("starinu")' in prompt
    assert "search_notices" in prompt
    assert "M003440" in prompt
    assert "action_portal_get_student_timetable" in prompt
    assert len(prompt) < 10000
