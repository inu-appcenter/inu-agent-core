"""3단계 엄격 선톡 기준, 크롤러->선톡 브릿지 훅, agent_jobs 자체 DB CRUD/실행/IDOR 방지 테스트."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.agent.jobs.runner import JobRunResult
from app.api.v1 import jobs as jobs_mod
from app.core.config import settings
from app.core.jwt_auth import issue_agent_jwt
from app.db.base import close_db, get_sessionmaker, init_db
from app.db.models import AgentJob, AgentMessage, AgentProfile, AgentUser, NoticeStructuredCache
from app.proactive.composer import (
    ComposedProactive,
    classify_delivery_tier,
    evaluate_delivery_match,
    personalize_notice_alert,
)
from app.proactive.crawler_bridge import dispatch_crawled_notices, is_proactive_candidate
from app.proactive.notice_extractor import RawNotice
from app.proactive.nudge_guard import KST


def test_strict_three_tier_classification():
    now = datetime(2026, 12, 24, 10, 0, tzinfo=KST)
    profile = AgentProfile(
        user_id="u1",
        proactive_opt_in=True,
        department="컴퓨터공학부",
        admission_year=2023,
        interest_tags=["장학"],
    )

    # 1) 전교생 일반 설문/홍보 -> ignore
    survey = NoticeStructuredCache(
        notice_key="k1", title="캠퍼스 만족도 설문조사", category="GENERAL",
        target_departments=[], target_grades=[], urgency="LOW", actionable=False,
        deadline_at=now + timedelta(days=3), summary="",
    )
    assert classify_delivery_tier(survey, profile, now) == "ignore"

    # 2) 관심 분야(장학)지만 마감 여유(20일 뒤) & MEDIUM -> briefing 합산만
    later_scholarship = NoticeStructuredCache(
        notice_key="k2", title="OO장학금 안내", category="SCHOLARSHIP",
        target_departments=[], target_grades=[], urgency="MEDIUM", actionable=True,
        deadline_at=now + timedelta(days=20), summary="",
    )
    assert classify_delivery_tier(later_scholarship, profile, now) == "briefing"

    # 3) 학과 직접 지정 + 행동 필요 + 마감 3일 이내 -> immediate (즉시 선톡)
    dept_urgent = NoticeStructuredCache(
        notice_key="k3", title="컴퓨터공학부 장학 신청", category="SCHOLARSHIP",
        target_departments=["컴퓨터공학부"], target_grades=[4], urgency="HIGH", actionable=True,
        deadline_at=now + timedelta(days=3), summary="",
    )
    assert classify_delivery_tier(dept_urgent, profile, now) == "immediate"

    # 4) 학과 직접 지정이지만 비행동(결과 발표 등) -> briefing (즉시 선톡 안 보냄)
    dept_info = NoticeStructuredCache(
        notice_key="k4", title="컴퓨터공학부 행사 후기", category="GENERAL",
        target_departments=["컴퓨터공학부"], target_grades=[], urgency="LOW", actionable=False,
        summary="",
    )
    assert classify_delivery_tier(dept_info, profile, now) == "briefing"


def test_is_proactive_candidate_filters():
    now = datetime(2026, 12, 24, 10, 0, tzinfo=KST)
    # 정상 게시글 통과
    assert is_proactive_candidate(
        "https://cse.inu.ac.kr/bbs/cse/200/123/artclView.do",
        "2026-2학기 장학금 신청 안내",
        now - timedelta(days=1),
        now,
    ) is True
    # 정적 페이지 차단
    assert is_proactive_candidate("https://cse.inu.ac.kr/cse/123/subview.do", "학과 소개", now, now) is False
    # 설문 노이즈 차단
    assert is_proactive_candidate(
        "https://www.inu.ac.kr/bbs/inu/246/99/artclView.do",
        "학생 만족도 설문조사 참여 안내",
        now,
        now,
    ) is False
    # 14일 이상 지난 과거 글 차단
    assert is_proactive_candidate(
        "https://www.inu.ac.kr/bbs/inu/246/10/artclView.do",
        "장학금 신청 안내",
        now - timedelta(days=20),
        now,
    ) is False


@pytest.mark.asyncio
async def test_crawler_hook_toggle_and_agent_jobs_crud(monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setattr(settings, "AGENT_JWT_SECRET", "test-jobs-jwt-secret-1234567890")
    monkeypatch.setattr(settings, "PROACTIVE_CRAWLER_HOOK_ENABLED", False)
    await init_db()
    try:
        sm = get_sessionmaker()
        assert sm is not None

        # 토글 꺼짐 상태에서는 크롤러 훅이 실행되지 않음
        raws = [RawNotice(title="컴공 장학 신청", url="https://cse.inu.ac.kr/bbs/1/artclView.do", department="컴퓨터공학부")]
        res_off = await dispatch_crawled_notices(sm, raws)
        assert res_off["skipped_disabled"] == 1
        assert res_off["processed"] == 0

        # 토글 켜면 실행됨 (force_enabled)
        async with sm() as session:
            u1 = AgentUser(status="ACTIVE")
            u2 = AgentUser(status="ACTIVE")
            session.add_all([u1, u2])
            await session.flush()
            session.add(AgentProfile(user_id=u1.id, proactive_opt_in=True, department="컴퓨터공학부", admission_year=2023))
            session.add(AgentProfile(user_id=u2.id, proactive_opt_in=True, department="전자공학과", admission_year=2023))
            await session.commit()
            u1_id, u2_id = u1.id, u2.id

        res_on = await dispatch_crawled_notices(sm, raws, force_enabled=True)
        assert res_on["processed"] == 1
        assert res_on["errors"] == 0

        # agent_jobs 자체 CRUD + 5개 상한 + IDOR 차단 + 수동 실행
        app = FastAPI()
        app.include_router(jobs_mod.router, prefix="/api/v1")
        t1, _ = issue_agent_jwt(u1_id)
        t2, _ = issue_agent_jwt(u2_id)
        h1 = {"X-Agent-Auth": f"Bearer {t1}"}
        h2 = {"X-Agent-Auth": f"Bearer {t2}"}

        valid_recipe = {
            "version": 1,
            "goal": "장학 공지 새 글 알림",
            "steps": [{"tool": "search_notices", "args": {"query": "장학"}}],
            "condition": {"type": "new_items", "key": "url"},
        }

        with TestClient(app) as client:
            created = client.post(
                "/api/v1/agent/jobs",
                json={"title": "장학 공지 알림", "recipe": valid_recipe, "targetTime": "08:30", "repeatType": "WEEKDAYS"},
                headers=h1,
            )
            assert created.status_code == 200
            job_id = created.json()["job"]["id"]

            # 목록 확인
            listed = client.get("/api/v1/agent/jobs", headers=h1).json()["jobs"]
            assert len(listed) == 1
            assert listed[0]["id"] == job_id

            # 타인(u2) IDOR 차단 -> 404
            assert client.patch(f"/api/v1/agent/jobs/{job_id}/toggle?enabled=false", headers=h2).status_code == 404
            assert client.delete(f"/api/v1/agent/jobs/{job_id}", headers=h2).status_code == 404

            # 토글
            toggled = client.patch(f"/api/v1/agent/jobs/{job_id}/toggle?enabled=false", headers=h1)
            assert toggled.status_code == 200
            assert toggled.json()["job"]["enabled"] is False

            # 수동 실행 -> AgentMessage(source_type="RECIPE") 적재 확인
            async def fake_runner(_req):
                return JobRunResult(notify=True, title="새 장학 공지", body="· 국가장학금 추가 신청", status="ok")

            async with sm() as session:
                job_row = await session.get(AgentJob, job_id)
                out = await jobs_mod.execute_and_record_job(session, job_row, manual=True, adapters={}, runner_fn=fake_runner)
                assert out["job"]["lastStatus"] == "SENT"
                msgs = (
                    await session.execute(select(AgentMessage).where(AgentMessage.user_id == u1_id, AgentMessage.source_type == "RECIPE"))
                ).scalars().all()
                assert len(msgs) == 1

            # 15개 상한 검증 (현재 1개 + 14개 추가 -> 16번째 400)
            for i in range(14):
                assert client.post(
                    "/api/v1/agent/jobs",
                    json={"title": f"작업-{i}", "recipe": valid_recipe},
                    headers=h1,
                ).status_code == 200
            assert client.post(
                "/api/v1/agent/jobs",
                json={"title": "초과작업", "recipe": valid_recipe},
                headers=h1,
            ).status_code == 400

            # 삭제
            assert client.delete(f"/api/v1/agent/jobs/{job_id}", headers=h1).status_code == 200
    finally:
        await close_db()


def test_list_page_urls_and_titles_blocked():
    now = datetime(2026, 12, 25, 8, 0, tzinfo=KST)
    assert is_proactive_candidate("https://cse.inu.ac.kr/bbs/cse/200/artclList.do", "2026 장학 신청 안내", now, now) is False
    assert is_proactive_candidate("https://cse.inu.ac.kr/bbs/cse/200/rssList.do?row=100", "2026 장학 신청 안내", now, now) is False
    assert is_proactive_candidate("https://cse.inu.ac.kr/bbs/cse/200/", "2026 장학 신청 안내", now, now) is False
    assert is_proactive_candidate("https://cse.inu.ac.kr/bbs/cse/200/123/artclView.do", "게시글 리스트", now, now) is False
    assert is_proactive_candidate("https://cse.inu.ac.kr/bbs/cse/200/123/artclView.do", "게시글 목록", now, now) is False


def test_evaluate_delivery_match_reasons_and_briefing_coalescing():
    now_before_brief = datetime(2026, 12, 25, 7, 40, tzinfo=KST)
    profile = AgentProfile(
        user_id="u1",
        proactive_opt_in=True,
        briefing_enabled=True,
        briefing_time="08:00",
        department="컴퓨터공학부",
        admission_year=2023,
        interest_tags=["장학"],
    )

    non_urgent = NoticeStructuredCache(
        notice_key="k-nonurgent",
        title="컴퓨터공학부 장학금 모집",
        category="SCHOLARSHIP",
        target_departments=["컴퓨터공학부"],
        target_grades=[4],
        urgency="HIGH",
        actionable=True,
        deadline_at=now_before_brief + timedelta(days=14),
        summary="모집 안내",
    )
    dec_coalesced = evaluate_delivery_match(non_urgent, profile, now_before_brief)
    assert dec_coalesced.tier == "briefing"
    assert "컴퓨터공학부 대상" in dec_coalesced.reasons
    assert "4학년 대상" in dec_coalesced.reasons
    assert "관심 분야(장학)" in dec_coalesced.reasons

    dec_with_memory = evaluate_delivery_match(non_urgent, profile, now_before_brief, memory_hint="근로장학금 알아보는 중")
    assert dec_with_memory.tier == "immediate"
    assert dec_with_memory.memory_hint == "근로장학금 알아보는 중"

    urgent_near = NoticeStructuredCache(
        notice_key="k-near",
        title="컴퓨터공학부 장학금 신청",
        category="SCHOLARSHIP",
        target_departments=["컴퓨터공학부"],
        target_grades=[],
        urgency="MEDIUM",
        actionable=True,
        deadline_at=now_before_brief + timedelta(days=3),
        summary="마감 임박",
    )
    dec_near = evaluate_delivery_match(urgent_near, profile, now_before_brief)
    assert dec_near.tier == "immediate"
    assert any(r.startswith("마감 D-") for r in dec_near.reasons)

    base = ComposedProactive(
        title="[장학] 컴퓨터공학부 장학금 모집",
        body="모집 안내",
        cards=[{"card_type": "LIST_CARD", "title": "장학 맞춤 공지", "items": [{"title": "컴퓨터공학부 장학금 모집", "subtitle": "모집 안내"}]}],
        actions=[],
        topic_tags=["SCHOLARSHIP", "장학"],
    )
    personalized = personalize_notice_alert(base, non_urgent, dec_with_memory)
    assert base.body == "모집 안내"
    assert base.cards[0]["items"][0]["subtitle"] == "모집 안내"
    assert "지난번에 이야기하신 '근로장학금 알아보는 중'" in personalized.body
    assert "근거: 근로장학금 알아보는 중" in personalized.cards[0]["items"][0]["subtitle"]

