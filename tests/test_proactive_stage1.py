"""선톡 고도화 Stage 1 단위·통합 테스트."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

import pytest

from app.core.config import settings
from app.db.base import close_db, get_sessionmaker, init_db
from app.db.models import AgentMessage, AgentOpenLoop, AgentProfile, AgentUser
from app.proactive.briefing_synthesizer import build_shared_prefix, synthesize_morning_briefing
from app.proactive.campus_calendar import get_holiday_context, get_upcoming_milestones
from app.proactive.crawler_bridge import is_proactive_candidate, is_result_notice_title
from app.proactive.gpu_gate import get_batch_llm_concurrency, is_night_batch_window
from app.proactive.notice_extractor import RawNotice, extract_and_cache_notice
from app.proactive.nudge_guard import KST
from app.proactive.portal_public_feed import clear_memory_cache, get_songdo_weather
from app.proactive.service import (
    dispatch_scheduled_messages,
    ingest_and_dispatch_notice,
    precompute_morning_briefings,
)


@pytest.fixture()
def stage1_db(monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setattr(settings, "PROACTIVE_BRIEFING_JITTER_MINUTES", 10)
    clear_memory_cache()
    asyncio.run(close_db())
    asyncio.run(init_db())
    yield
    asyncio.run(close_db())


def test_holiday_context_and_milestones():
    # 2026-12-24(목) -> 내일 성탄절(금) + 토 + 일 = 3일 연휴 전 마지막 평일
    ctx = get_holiday_context(datetime(2026, 12, 24, 8, 0, tzinfo=KST))
    assert ctx.is_holiday is False
    assert ctx.is_last_weekday_before_break is True
    assert ctx.upcoming_break_days >= 3
    assert "성탄절" in ctx.note

    # 2026-12-25(금) -> 성탄절 당일
    hday = get_holiday_context(datetime(2026, 12, 25, 8, 0, tzinfo=KST))
    assert hday.is_holiday is True
    assert hday.holiday_name == "성탄절"

    # 5월 장학 관심 태그 우선
    ms = get_upcoming_milestones(datetime(2026, 5, 1, 9, 0, tzinfo=KST), ["장학"])
    assert ms and "국가장학금" in ms[0].title


def test_gpu_gate_day_and_night_windows():
    night = datetime(2026, 12, 25, 4, 0, tzinfo=KST)
    day = datetime(2026, 12, 25, 15, 0, tzinfo=KST)
    assert is_night_batch_window(night) is True
    assert is_night_batch_window(day) is False
    assert get_batch_llm_concurrency(night) >= get_batch_llm_concurrency(day)


def test_result_notice_passes_crawler_candidate_filter():
    url = "https://cse.inu.ac.kr/isis/1234/artclView.do"
    assert is_proactive_candidate(url, "2026 동계 장학금 합격자 발표", None) is True
    assert is_result_notice_title("2026 동계 장학금 합격자 발표") is True
    assert is_proactive_candidate(url, "2026 강의 만족도 설문조사", None) is False


def test_portal_weather_cache_and_fallback(monkeypatch):
    calls = {"n": 0}

    async def fake_fetch(path, params=None, http_client=None):
        calls["n"] += 1
        return {"sky": "맑음", "temperature": "2", "pm10Grade": "보통"}

    monkeypatch.setattr("app.proactive.portal_public_feed._fetch_json", fake_fetch)

    async def _run():
        w1 = await get_songdo_weather()
        w2 = await get_songdo_weather()
        assert w1 == "2°C · 맑음 · 미세먼지 보통"
        assert w2 == w1
        assert calls["n"] == 1  # 캐시 적중

    asyncio.run(_run())


def test_notice_diff_updates_open_loop_and_precompute_schedule(stage1_db):
    async def fake_llm(prompt: str) -> str:
        deadline = "2026-12-28T16:00:00+09:00" if "연장" not in prompt else "2027-01-03T16:00:00+09:00"
        return json.dumps(
            {
                "category": "SCHOLARSHIP",
                "targetDepartments": ["컴퓨터공학부"],
                "targetGrades": [],
                "deadlineAt": deadline,
                "requiredDocs": ["신청서"],
                "events": [
                    {"kind": "APPLY_END", "at": deadline, "label": "신청 마감"},
                    {"kind": "RESULT", "at": "2027-01-10T10:00:00+09:00", "label": "결과 발표"},
                ],
                "eligibility": {"minGpa": 3.0, "raw": "평점 3.0 이상"},
                "applyUrl": "https://www.inu.ac.kr/apply",
                "isResultNotice": False,
                "urgency": "HIGH",
                "actionable": True,
                "summary": "컴공 장학 신청 안내",
            },
            ensure_ascii=False,
        )

    async def fake_briefing_llm(system_prompt: str, user_prompt: str) -> str:
        assert "[공통 캠퍼스 컨텍스트" in user_prompt
        return json.dumps(
            {
                "body": "오늘 송도 날씨는 맑고, 컴공 장학 신청 마감일이 다가오고 있어요.",
                "actions": [
                    {"type": "PROMPT", "label": "자격 확인", "prompt": "컴공 장학 자격 알려줘"},
                    {"type": "PROMPT", "label": "일정 확인", "prompt": "이번 주 학사일정 알려줘"},
                ],
            },
            ensure_ascii=False,
        )

    async def _run():
        sm = get_sessionmaker()
        assert sm is not None
        now = datetime(2026, 12, 24, 10, 0, tzinfo=KST)
        async with sm() as session:
            user = AgentUser(identity_hash="hash-stage1-1", status="ACTIVE")
            session.add(user)
            await session.flush()
            profile = AgentProfile(
                user_id=user.id,
                proactive_opt_in=True,
                briefing_enabled=True,
                briefing_time="08:00",
                department="컴퓨터공학부",
                interest_tags=["장학"],
                max_daily_proactive=5,
            )
            session.add(profile)
            await session.commit()

            # 1) 최초 공지 수집
            raw1 = RawNotice(
                title="컴퓨터공학부 장학 신청",
                url="https://cse.inu.ac.kr/notice/100",
                body="12/28 마감",
                source="department",
                department="컴퓨터공학부",
                content_hash="hash_v1",
            )
            res1 = await ingest_and_dispatch_notice(session, raw1, now_kst=now, llm_fn=fake_llm, adapters={})
            assert res1["cacheHit"] is False
            assert res1["sent"] == 1

            # 2) 동일 URL, 본문 hash 변경(기한 연장) -> 캐시 갱신 & OpenLoop 마감일 업데이트
            raw2 = RawNotice(
                title="[연장] 컴퓨터공학부 장학 신청",
                url="https://cse.inu.ac.kr/notice/100",
                body="기한 연장 1/3 마감",
                source="department",
                department="컴퓨터공학부",
                content_hash="hash_v2",
            )
            notice2, cache_hit2 = await extract_and_cache_notice(session, raw2, llm_fn=fake_llm)
            assert cache_hit2 is False
            assert len(notice2.events_json) == 2

            res2 = await ingest_and_dispatch_notice(
                session,
                RawNotice(
                    title="[연장] 컴퓨터공학부 장학 신청",
                    url="https://cse.inu.ac.kr/notice/100",
                    body="기한 연장 1/3 마감",
                    source="department",
                    department="컴퓨터공학부",
                    content_hash="hash_v3",
                ),
                now_kst=now,
                llm_fn=fake_llm,
                adapters={},
            )
            assert res2["isUpdate"] is True

            from sqlalchemy import select
            loop = (await session.execute(select(AgentOpenLoop).where(AgentOpenLoop.user_id == user.id))).scalar_one()
            assert loop.deadline_at is not None
            dl_kst = loop.deadline_at.astimezone(KST) if loop.deadline_at.tzinfo else loop.deadline_at.replace(tzinfo=KST)
            assert dl_kst.year == 2027 and dl_kst.month == 1 and dl_kst.day == 3

            # 3) 새벽 사전 생성 배치 (04:00 KST) -> SCHEDULED 적재
            pre_now = datetime(2026, 12, 25, 4, 0, tzinfo=KST)
            pre = await precompute_morning_briefings(
                session,
                now_kst=pre_now,
                llm_fn=fake_briefing_llm,
                weather="2°C · 맑음",
                cafeteria="제육덮밥",
                schedules_all=[{"title": "성탄절", "start": "2026-12-25", "end": "2026-12-25"}],
                adapters={},
            )
            assert pre["scheduled"] == 1

            sched_msg = (
                await session.execute(
                    select(AgentMessage).where(
                        AgentMessage.user_id == user.id,
                        AgentMessage.delivery_status == "SCHEDULED",
                    )
                )
            ).scalar_one()
            assert "송도 날씨" in sched_msg.content
            assert len(sched_msg.actions_json or []) == 2

            # 4) 발송 시각 도래 시 DELIVERED 전환
            disp = await dispatch_scheduled_messages(
                session,
                now_kst=datetime(2026, 12, 25, 8, 10, tzinfo=KST),
                adapters={},
            )
            assert disp["delivered"] == 1
            await session.refresh(sched_msg)
            assert sched_msg.delivery_status == "DELIVERED"

            # 5) Prefix caching 공통 블록 바이트 동일성
            p1 = build_shared_prefix(pre_now, "2°C · 맑음", [], "제육덮밥")
            p2 = build_shared_prefix(pre_now, "2°C · 맑음", [], "제육덮밥")
            assert p1 == p2

            # 6) LLM 오류 시 템플릿 폴백
            async def boom_llm(_s, _u):
                raise RuntimeError("llm down")

            fb = await synthesize_morning_briefing(
                profile, [], [], "2°C · 맑음", pre_now, cafeteria="제육덮밥", llm_fn=boom_llm
            )
            assert fb is not None and "2°C" in fb.body

    asyncio.run(_run())
