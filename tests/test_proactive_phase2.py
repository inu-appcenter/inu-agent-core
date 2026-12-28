"""Phase 2 선톡 엔진 단위·통합 테스트: 캐시, Quiet Nudge, 매칭, 교차 조사, 브리핑, E2E 발송, 내부 API 인증."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.api.internal import proactive as proactive_api
from app.core.config import settings
from app.db.base import close_db, get_sessionmaker, init_db
from app.db.models import (
    AgentDeliveryChannel,
    AgentDeliveryLog,
    AgentMessage,
    AgentProfile,
    AgentUser,
    NoticeStructuredCache,
)
from app.proactive.composer import compose_morning_briefing, compose_notice_alert, matches_profile
from app.proactive.notice_extractor import RawNotice, extract_and_cache_notice
from app.proactive.nudge_guard import KST, evaluate_nudge, is_within_quiet_hours
from app.proactive.service import ingest_and_dispatch_notice, run_briefings_for_time


class FakePushAdapter:
    channel_type = "INTIP_PUSH"

    def __init__(self) -> None:
        self.sent = []

    async def send(self, external_target_id: str, title: str, body: str, message_id: int) -> bool:
        self.sent.append({
            "memberId": external_target_id,
            "title": title,
            "body": body,
            "messageId": message_id,
        })
        return True


def test_quiet_hours_boundary_values():
    # 자정 걸침 (22:00 ~ 07:30)
    assert is_within_quiet_hours(datetime(2026, 12, 24, 21, 59, tzinfo=KST), "22:00", "07:30") is False
    assert is_within_quiet_hours(datetime(2026, 12, 24, 22, 0, tzinfo=KST), "22:00", "07:30") is True
    assert is_within_quiet_hours(datetime(2026, 12, 24, 2, 0, tzinfo=KST), "22:00", "07:30") is True
    assert is_within_quiet_hours(datetime(2026, 12, 24, 7, 29, tzinfo=KST), "22:00", "07:30") is True
    assert is_within_quiet_hours(datetime(2026, 12, 24, 7, 30, tzinfo=KST), "22:00", "07:30") is False
    # 당일 구간 (13:00 ~ 15:00) 및 동일 시각(비활성)
    assert is_within_quiet_hours(datetime(2026, 12, 24, 13, 30, tzinfo=KST), "13:00", "15:00") is True
    assert is_within_quiet_hours(datetime(2026, 12, 24, 15, 0, tzinfo=KST), "13:00", "15:00") is False
    assert is_within_quiet_hours(datetime(2026, 12, 24, 10, 0, tzinfo=KST), "08:00", "08:00") is False


@pytest.mark.asyncio
async def test_notice_extract_cache_hit_and_fallback(monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    await init_db()
    try:
        sm = get_sessionmaker()
        assert sm is not None
        calls = 0

        async def fake_llm(prompt: str) -> str:
            nonlocal calls
            calls += 1
            return json.dumps({
                "category": "SCHOLARSHIP",
                "targetDepartments": ["컴퓨터공학부"],
                "targetGrades": [3, 4],
                "deadlineAt": "2026-12-30T18:00:00+09:00",
                "requiredDocs": ["성적증명서"],
                "urgency": "HIGH",
                "summary": "컴공 3·4학년 장학금 안내",
            }, ensure_ascii=False)

        raw = RawNotice(
            title="2026-2학기 컴퓨터공학부 장학금 신청 안내",
            url="https://cse.inu.ac.kr/bbs/123",
            body="대상: 컴퓨터공학부 3학년, 4학년. 12월 30일 18시 마감.",
            department="컴퓨터공학부",
        )
        async with sm() as session:
            n1, hit1 = await extract_and_cache_notice(session, raw, llm_fn=fake_llm)
            n2, hit2 = await extract_and_cache_notice(session, raw, llm_fn=fake_llm)
            assert hit1 is False
            assert hit2 is True
            assert calls == 1  # 공지 1건당 LLM 1회 보장
            assert n1.notice_key == n2.notice_key
            assert n1.category == "SCHOLARSHIP"
            assert n1.target_grades == [3, 4]
            assert n1.required_docs == ["성적증명서"]

        # 깨진 LLM 응답 -> 규칙 기반 폴백
        async def broken_llm(_prompt: str) -> str:
            return "not-json-at-all"

        raw2 = RawNotice(
            title="긴급 학사 일정 변경 안내 (2학년 필독)",
            url="https://www.inu.ac.kr/bbs/999",
            body="2학년 대상 학사 안내입니다.",
        )
        async with sm() as session:
            n3, hit3 = await extract_and_cache_notice(session, raw2, llm_fn=broken_llm)
            assert hit3 is False
            assert n3.category == "ACADEMIC"
            assert n3.urgency == "HIGH"
            assert n3.target_grades == [2]
    finally:
        await close_db()


@pytest.mark.asyncio
async def test_e2e_notice_dispatch_nudge_guards_and_briefing(monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    await init_db()
    try:
        sm = get_sessionmaker()
        assert sm is not None
        now = datetime(2026, 12, 24, 9, 0, tzinfo=KST)
        adapter = FakePushAdapter()

        async def fake_knowledge(_q: str) -> str:
            return "직전 학기 평점 3.0 이상 충족 필요"

        async with sm() as session:
            # u1: 컴공 2023학번(추정 4학년) Opt-in ON, 브리핑 09:00 ON
            u1 = AgentUser(status="ACTIVE")
            # u2: 컴공 2023학번 Opt-in OFF
            u2 = AgentUser(status="ACTIVE")
            # u3: 전자공학과 2023학번 Opt-in ON (학과 불일치)
            u3 = AgentUser(status="ACTIVE")
            # u4: 컴공 2023학번 Opt-in ON, 장학 뮤트
            u4 = AgentUser(status="ACTIVE")
            session.add_all([u1, u2, u3, u4])
            await session.flush()

            session.add_all([
                AgentProfile(
                    user_id=u1.id, proactive_opt_in=True, briefing_enabled=True, briefing_time="09:00",
                    department="컴퓨터공학부", admission_year=2023, interest_tags=["장학"], muted_topics=[],
                    max_daily_proactive=1,
                ),
                AgentProfile(
                    user_id=u2.id, proactive_opt_in=False, department="컴퓨터공학부", admission_year=2023,
                ),
                AgentProfile(
                    user_id=u3.id, proactive_opt_in=True, department="전자공학과", admission_year=2023,
                ),
                AgentProfile(
                    user_id=u4.id, proactive_opt_in=True, department="컴퓨터공학부", admission_year=2023,
                    muted_topics=["장학"],
                ),
                AgentDeliveryChannel(user_id=u1.id, channel_type="INTIP_PUSH", external_target_id="101", enabled=True),
            ])
            await session.commit()
            u1_id = u1.id

        # 1) 공지 유입 -> u1만 발송, u4는 muted_topic 차단, u2/u3는 미매칭
        raw_high = RawNotice(
            title="컴퓨터공학부 장학금 긴급 신청",
            url="https://cse.inu.ac.kr/notice/1",
            body="컴퓨터공학부 4학년 대상. 010-1234-5678 문의.",
            department="컴퓨터공학부",
        )
        async with sm() as session:
            r1 = await ingest_and_dispatch_notice(
                session, raw_high, now_kst=now, knowledge_fn=fake_knowledge, adapters={"INTIP_PUSH": adapter}
            )
            assert r1["matched"] == 2  # u1, u4
            assert r1["sent"] == 1
            assert r1["skipped"].get("muted_topic") == 1
            assert len(adapter.sent) == 1
            assert adapter.sent[0]["memberId"] == "101"
            assert "직전 학기 평점 3.0 이상" in adapter.sent[0]["body"]
            assert "010-1234-5678" not in adapter.sent[0]["body"]

            # 2) 동일 공지 재유입 -> cacheHit=True & duplicate_event 차단
            r2 = await ingest_and_dispatch_notice(
                session, raw_high, now_kst=now, knowledge_fn=fake_knowledge, adapters={"INTIP_PUSH": adapter}
            )
            assert r2["cacheHit"] is True
            assert r2["sent"] == 0
            assert r2["skipped"].get("duplicate_event") == 1

            # 3) 다른 공지 유입 -> u1은 max_daily_proactive=1 상한으로 daily_limit 차단, u4는 특강(비교과) 뮤트 아님이므로 1건 발송
            raw_second = RawNotice(
                title="컴퓨터공학부 긴급 특강 안내",
                url="https://cse.inu.ac.kr/notice/2",
                body="컴퓨터공학부 학생 대상",
                department="컴퓨터공학부",
            )
            r3 = await ingest_and_dispatch_notice(
                session, raw_second, now_kst=now, adapters={"INTIP_PUSH": adapter}
            )
            assert r3["matched"] == 2
            assert r3["sent"] == 1  # u4만 수신 (u1은 일일 상한 초과)
            assert r3["skipped"].get("daily_limit") == 1
            assert len(adapter.sent) == 1  # u4는 푸시 채널 미등록이라 adapter 추가 호출 없음

            # 4) 아침 브리핑은 긴급 선톡 일일 상한과 별개로 발송
            br = await run_briefings_for_time(
                session,
                now_kst=now,
                schedules_by_user={u1_id: [{"title": "10:30 알고리즘 (7호관)"}]},
                weather="맑음 2℃",
                adapters={"INTIP_PUSH": adapter},
            )
            assert br["targeted"] == 1
            assert br["sent"] == 1
            assert len(adapter.sent) == 2

            # 5) 빈 브리핑은 None 반환
            p_empty = AgentProfile(user_id="x", department="컴퓨터공학부", admission_year=2023)
            assert compose_morning_briefing(p_empty, [], [], None, now) is None

            # 6) 저장된 AgentMessage 확인 (u1: 장학 선톡 1 + 아침 브리핑 1)
            msgs = (
                await session.execute(select(AgentMessage).where(AgentMessage.user_id == u1_id))
            ).scalars().all()
            assert len(msgs) == 2
            assert {m.source_type for m in msgs} == {"NOTICE_ALERT", "MORNING_BRIEF"}
            assert all(m.role == "PROACTIVE" for m in msgs)

            logs = (await session.execute(select(AgentDeliveryLog))).scalars().all()
            assert len(logs) == 3  # u1 장학 + u4 특강 + u1 브리핑

            # 7) 마감 지난 공지는 매칭 제외
            expired = NoticeStructuredCache(
                notice_key="expired", title="지난 공지", url="", category="GENERAL",
                target_departments=[], target_grades=[], urgency="HIGH",
                deadline_at=now - timedelta(days=1), summary="",
            )
            assert matches_profile(expired, p_empty, now) is False
    finally:
        await close_db()


def test_internal_proactive_api_requires_secret(monkeypatch):
    monkeypatch.setattr(settings, "INU_INTERNAL_S2S_SECRET", "s2s-secret")
    monkeypatch.setattr(settings, "DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    app = FastAPI()
    app.include_router(proactive_api.router)
    with TestClient(app) as client:
        assert client.post("/internal/agent/proactive/ingest-notice", json={"title": "t"}).status_code == 401
        assert client.post(
            "/internal/agent/proactive/run-briefings",
            json={},
            headers={"X-Internal-Secret": "wrong"},
        ).status_code == 401


@pytest.mark.asyncio
async def test_quiet_hours_enabled_toggle_allows_nudge_and_preserves_times(monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    await init_db()
    try:
        sm = get_sessionmaker()
        assert sm is not None
        quiet_now = datetime(2026, 12, 24, 23, 30, tzinfo=KST)
        async with sm() as session:
            user = AgentUser(status="ACTIVE")
            session.add(user)
            await session.flush()

            prof = AgentProfile(
                user_id=user.id,
                proactive_opt_in=True,
                briefing_enabled=True,
                quiet_hours_enabled=True,
                quiet_start="22:00",
                quiet_end="07:30",
                max_daily_proactive=3,
            )
            session.add(prof)
            await session.commit()

            blocked = await evaluate_nudge(session, prof, "notice:q1", ["학사"], quiet_now, is_briefing=False)
            assert blocked.allowed is False
            assert blocked.reason == "quiet_hours"

            prof.quiet_hours_enabled = False
            await session.commit()
            allowed = await evaluate_nudge(session, prof, "notice:q2", ["학사"], quiet_now, is_briefing=False)
            assert allowed.allowed is True
            assert prof.quiet_start == "22:00"
            assert prof.quiet_end == "07:30"
            assert prof.to_public_dict()["quietHoursEnabled"] is False
    finally:
        await close_db()
