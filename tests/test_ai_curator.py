from __future__ import annotations

import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.community.ai_curator import (
    CuratableEvent,
    OFFICIAL_AI_BOT_CODE,
    build_reference_block,
    run_ai_curation_cycle,
)
from app.db.base import Base
from app.db.models import CommunityBotLog
from app.proactive.nudge_guard import KST


def _sample_events() -> list[CuratableEvent]:
    return [
        CuratableEvent(
            source_type="notice",
            source_id="2375",
            seed_key="ai:notice:2375",
            title="학·석사 연계과정 학점 인정 신청 안내",
            category_hint="학사",
            body="신청기간: 2027.1.7 ~ 1.13",
            writer="학사과",
            date_str="2026-12-24",
            internal_path="/home/notice/2375",
            external_url="https://www.inu.ac.kr/bbs/inu/246/435202/artclView",
        ),
        CuratableEvent(
            source_type="notice",
            source_id="2376",
            seed_key="ai:notice:2376",
            title="2027-1학기 국가장학금 마감 임박 연장 안내",
            category_hint="장학금",
            body="기존 12월 26일 마감이 12월 30일 18시로 연장됐습니다. 전교생 대상.",
            writer="학생지원과",
            date_str="2026-12-27",
            internal_path="/home/notice/2376",
            external_url="https://www.inu.ac.kr/bbs/inu/249/435299/artclView",
        ),
    ]


def test_build_reference_block_allows_internal_and_trusted_external_only():
    ev_trusted = _sample_events()[0]
    block = build_reference_block(ev_trusted)
    assert "/home/notice/2375" in block
    assert "https://www.inu.ac.kr/bbs/inu/246/435202/artclView" in block

    ev_evil = CuratableEvent(
        source_type="notice",
        source_id="999",
        seed_key="ai:notice:999",
        title="테스트",
        category_hint="일반",
        body="본문",
        writer="부서",
        date_str="2026-12-27",
        internal_path="/home/notice/999",
        external_url="https://evil.example.com/phish",
    )
    evil_block = build_reference_block(ev_evil)
    assert "/home/notice/999" in evil_block
    assert "evil.example.com" not in evil_block


@pytest.mark.asyncio
async def test_ai_curator_skips_when_feature_flag_disabled():
    fake_client = AsyncMock()
    fake_client.get_feature_flags.return_value = {"aiPostEnabled": False}
    llm_called = False

    async def fail_llm(*_args, **_kwargs):
        nonlocal llm_called
        llm_called = True
        return "{}"

    res = await run_ai_curation_cycle(
        None,
        now_kst=datetime(2026, 12, 28, 10, 0, tzinfo=KST),
        portal_client=fake_client,
        llm_fn=fail_llm,
        dry_run=False,
        force=False,
    )
    assert res["status"] == "skipped_feature_flag_disabled"
    assert llm_called is False


@pytest.mark.asyncio
async def test_ai_curator_scores_skips_low_and_publishes_high_with_refs(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def fake_collect(_now):
        return _sample_events()

    monkeypatch.setattr("app.community.ai_curator.collect_curatable_events", fake_collect)

    fake_client = AsyncMock()
    fake_client.get_feature_flags.return_value = {"aiPostEnabled": True}
    fake_client.create_post.return_value = 777

    async def fake_llm(sys_prompt, usr_prompt, _temp):
        if "채점" in sys_prompt:
            if "학·석사" in usr_prompt:
                return json.dumps(
                    {"target_scope": 8, "urgency": 15, "student_benefit": 12, "novelty": 12, "category": "정보게시판", "reason": "일부 학생 대상", "rag_query": ""},
                    ensure_ascii=False,
                )
            return json.dumps(
                {"target_scope": 30, "urgency": 30, "student_benefit": 25, "novelty": 14, "category": "정보게시판", "reason": "전교생 장학 마감 연장", "rag_query": "국가장학금 가구원 동의"},
                ensure_ascii=False,
            )
        assert "가구원 동의 필수" in usr_prompt
        return json.dumps(
            {
                "category": "정보게시판",
                "title": "[일정 변경] 국가장학금 신청 마감 12/30 연장",
                "content": "2027-1학기 국가장학금 신청 마감이 12월 26일에서 12월 30일 18시로 연장됐어요.\n\n· 대상: 전교생\n· 참고: 가구원 정보제공 동의도 함께 챙겨 주세요.\n\n세부 기준과 서류는 아래 참고 자료에서 확인해 보세요.",
            },
            ensure_ascii=False,
        )

    async def fake_rag(_q):
        return "한국장학재단 가구원 동의 필수"

    now = datetime(2026, 12, 28, 10, 30, tzinfo=KST)
    async with sm() as session:
        res = await run_ai_curation_cycle(
            session,
            now_kst=now,
            portal_client=fake_client,
            llm_fn=fake_llm,
            rag_fn=fake_rag,
            dry_run=False,
            force=False,
        )
        assert res["status"] == "ok"
        assert res["decision"] == "POST_AND_PUSH_READY"
        assert res["score"] == 99
        assert res["post_id"] == 777
        kwargs = fake_client.create_post.call_args.kwargs
        assert kwargs["persona_code"] == OFFICIAL_AI_BOT_CODE
        assert kwargs["anonymous"] is False
        assert "/home/notice/2376" in kwargs["content"]
        assert "https://www.inu.ac.kr/bbs/inu/249/435299/artclView" in kwargs["content"]

        # 같은 이벤트는 영구 중복 차단
        res2 = await run_ai_curation_cycle(
            session,
            now_kst=now + timedelta(minutes=30),
            portal_client=fake_client,
            llm_fn=fake_llm,
            rag_fn=fake_rag,
            dry_run=False,
            force=False,
        )
        assert res2["status"] == "skipped_no_new_events"

    await engine.dispose()


@pytest.mark.asyncio
async def test_ai_curator_respects_min_gap_and_urgent_bypass(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    now = datetime(2026, 12, 28, 11, 0, tzinfo=KST)
    async with sm() as session:
        session.add(
            CommunityBotLog(
                action_type="ai_post",
                persona_code=OFFICIAL_AI_BOT_CODE,
                seed_type="POST_ONLY",
                seed_key="ai:notice:1",
                title="직전 글",
                content="내용",
                dry_run=True,
                created_at=now - timedelta(minutes=30),
            )
        )
        await session.commit()

    async def fake_collect(_now):
        return [_sample_events()[0]]

    monkeypatch.setattr("app.community.ai_curator.collect_curatable_events", fake_collect)
    fake_client = AsyncMock()
    fake_client.get_feature_flags.return_value = {"aiPostEnabled": True}

    # 75점: 2시간 간격 가드에 걸려 skipped_min_gap
    async def llm_75(sys_prompt, _usr, _temp):
        if "채점" in sys_prompt:
            return json.dumps({"target_scope": 20, "urgency": 20, "student_benefit": 20, "novelty": 15, "category": "정보게시판", "reason": "보통", "rag_query": ""}, ensure_ascii=False)
        return "{}"

    async with sm() as session:
        res = await run_ai_curation_cycle(
            session,
            now_kst=now,
            portal_client=fake_client,
            llm_fn=llm_75,
            rag_fn=None,
            dry_run=True,
            force=False,
        )
        assert res["status"] == "skipped_min_gap"

    # 92점: 긴급 예외 통과
    async def llm_92(sys_prompt, _usr, _temp):
        if "채점" in sys_prompt:
            return json.dumps({"target_scope": 28, "urgency": 28, "student_benefit": 22, "novelty": 14, "category": "정보게시판", "reason": "긴급", "rag_query": ""}, ensure_ascii=False)
        return json.dumps({"category": "정보게시판", "title": "[일정 변경] 학사 일정 긴급 변경", "content": "학사 일정이 긴급하게 변경됐어요.\n\n· 변경 내용: 마감 기한 조정\n· 대상: 전교생\n\n세부 기준과 서류는 아래 참고 자료에서 확인해 보세요."}, ensure_ascii=False)

    async with sm() as session:
        res_urgent = await run_ai_curation_cycle(
            session,
            now_kst=now,
            portal_client=fake_client,
            llm_fn=llm_92,
            rag_fn=None,
            dry_run=True,
            force=False,
        )
        assert res_urgent["status"] == "ok"
        assert res_urgent["score"] == 92

    await engine.dispose()
