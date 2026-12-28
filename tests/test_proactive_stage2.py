"""선톡 고도화 Stage 2 테스트: 자동 기억 추출·중복 갱신·벡터 역매칭·D+1~D+7 드립."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from app.core.config import settings
from app.crawler.embedder import MockCrawlerEmbedder
from app.db.base import close_db, get_sessionmaker, init_db
from app.db.models import AgentMemory, AgentMessage, AgentProfile, AgentUser
from app.proactive.drip_tips import run_drip_tips
from app.proactive.memory_extractor import (
    consolidate_all_memories,
    extract_memories_from_turn,
    should_extract_memory,
)
from app.proactive.notice_extractor import RawNotice
from app.proactive.nudge_guard import KST
from app.proactive.service import ingest_and_dispatch_notice


@pytest.fixture()
def stage2_db(monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    asyncio.run(close_db())
    asyncio.run(init_db())
    yield
    asyncio.run(close_db())


def test_should_extract_memory_filters_short_greetings():
    assert should_extract_memory("안녕") is False
    assert should_extract_memory("감사합니다!") is False
    assert should_extract_memory("내년 1학기 SW중심대학 해외연수 지원 조건 알려줘") is True


def test_auto_memory_vector_match_result_notice_and_drip_tips(stage2_db):
    class _SemanticTestEmbedder:
        """단위 테스트용: 'SW중심대학' 또는 '해외연수' 포함 텍스트에 동일 방향 벡터 반환."""

        async def embed(self, texts):
            out = []
            for t in texts:
                vec = [0.0] * 1024
                if "SW중심대학" in t or "해외연수" in t:
                    vec[0] = 1.0
                else:
                    vec[1] = 1.0
                out.append(vec)
            return out

    embedder = _SemanticTestEmbedder()

    async def fake_mem_llm(_prompt: str) -> str:
        return json.dumps(
            {
                "memories": [
                    {
                        "factText": "SW중심대학 해외연수 모집 일정에 관심 있음",
                        "memoryType": "OPEN_INTENT",
                        "category": "academic",
                        "ttlDays": 30,
                    }
                ]
            },
            ensure_ascii=False,
        )

    async def fake_notice_llm(_prompt: str) -> str:
        return json.dumps(
            {
                "category": "EXTRACURRICULAR",
                "targetDepartments": ["전체"],
                "targetGrades": [],
                "deadlineAt": None,
                "requiredDocs": [],
                "isResultNotice": True,
                "urgency": "LOW",
                "actionable": False,
                "summary": "SW중심대학 해외연수 합격자 결과 발표",
            },
            ensure_ascii=False,
        )

    async def _run():
        sm = get_sessionmaker()
        assert sm is not None
        now = datetime(2026, 12, 25, 14, 0, tzinfo=KST)

        async with sm() as session:
            user = AgentUser(identity_hash="hash-stage2-1", status="ACTIVE")
            session.add(user)
            await session.flush()
            profile = AgentProfile(
                user_id=user.id,
                proactive_opt_in=True,
                briefing_enabled=True,
                max_daily_proactive=5,
                consented_at=now.astimezone(timezone.utc) - timedelta(days=2),
            )
            session.add(profile)
            await session.commit()
            uid = user.id

        # 1) 자동 기억 추출 + 중복 갱신
        r1 = await extract_memories_from_turn(
            sm,
            uid,
            "SW중심대학 해외연수 지원 조건이 궁금해요",
            "평점 3.0 이상 지원 가능합니다.",
            llm_fn=fake_mem_llm,
            embedder=embedder,
        )
        assert r1["created"] == 1
        r2 = await extract_memories_from_turn(
            sm,
            uid,
            "SW중심대학 해외연수 일정 다시 알려줘",
            "확인해 드릴게요.",
            llm_fn=fake_mem_llm,
            embedder=embedder,
        )
        assert r2["updated"] == 1 and r2["created"] == 0

        # 2) 결과발표 공지 벡터 역매칭 선톡
        async with sm() as session:
            res = await ingest_and_dispatch_notice(
                session,
                RawNotice(
                    title="SW중심대학 해외연수 모집 합격자 발표",
                    url="https://www.inu.ac.kr/result/999",
                    body="SW중심대학 해외연수 모집 결과 발표 안내입니다.",
                    is_result_notice=True,
                ),
                now_kst=now,
                llm_fn=fake_notice_llm,
                adapters={},
                embedder=embedder,
            )
            assert res["sent"] >= 1

            # 3) D+2 활용법 드립 카드 1회 발송 및 중복 차단
            tip1 = await run_drip_tips(session, now_kst=now, adapters={})
            tip2 = await run_drip_tips(session, now_kst=now, adapters={})
            assert tip1["sent"] == 1
            assert tip2["sent"] == 0

            # 4) 만료 기억 정리
            session.add(
                AgentMemory(
                    user_id=uid,
                    fact_text="이미 만료된 관심사",
                    category="general",
                    source="AUTO_CHAT",
                    memory_type="OPEN_INTENT",
                    expires_at=datetime.now(timezone.utc) - timedelta(days=1),
                )
            )
            await session.commit()
            cons = await consolidate_all_memories(session)
            assert cons["expired_deleted"] == 1

            from sqlalchemy import select
            msgs = (await session.execute(select(AgentMessage).where(AgentMessage.user_id == uid))).scalars().all()
            source_types = {m.source_type for m in msgs}
            assert "RESULT_ALERT" in source_types
            assert "TIP" in source_types

    asyncio.run(_run())


def test_crawler_hook_and_council_poller_pass_embedder(stage2_db, monkeypatch):
    class _FixedEmbedder:
        def __init__(self):
            self.calls = 0

        async def embed(self, texts):
            self.calls += 1
            return [[1.0] + [0.0] * 1023 for _ in texts]

    fake_embedder = _FixedEmbedder()

    async def fake_notice_llm(_prompt: str) -> str:
        return json.dumps(
            {
                "category": "EXTRACURRICULAR",
                "targetDepartments": ["전체"],
                "targetGrades": [],
                "deadlineAt": None,
                "requiredDocs": [],
                "isResultNotice": False,
                "urgency": "MEDIUM",
                "actionable": True,
                "summary": "인천대 AI 경진대회 참가자 모집",
            },
            ensure_ascii=False,
        )

    async def fake_council_notices(limit: int = 10):
        return [
            RawNotice(
                title="총학생회 AI 경진대회 안내",
                url="https://council.inu.ac.kr/notice/777",
                body="총학생회 주관 AI 경진대회 안내입니다.",
                source="council",
            )
        ]

    from sqlalchemy import select
    from app.db.models import NoticeStructuredCache
    from app.proactive import crawler_bridge, service as proactive_service

    monkeypatch.setattr(proactive_service, "get_recent_council_notices", fake_council_notices)
    monkeypatch.setattr(proactive_service, "default_llm_extract", fake_notice_llm)

    async def _run():
        sm = get_sessionmaker()
        assert sm is not None
        now = datetime(2026, 12, 25, 14, 0, tzinfo=KST)

        async with sm() as session:
            user = AgentUser(identity_hash="hash-stage2-emb", status="ACTIVE")
            session.add(user)
            await session.flush()
            session.add(
                AgentProfile(
                    user_id=user.id,
                    proactive_opt_in=True,
                    briefing_enabled=True,
                    max_daily_proactive=5,
                )
            )
            session.add(
                AgentMemory(
                    user_id=user.id,
                    fact_text="AI 경진대회 관심",
                    category="extracurricular",
                    source="AUTO_CHAT",
                    memory_type="OPEN_INTENT",
                    embedding=[1.0] + [0.0] * 1023,
                )
            )
            await session.commit()
            uid = user.id

        dispatch_res = await crawler_bridge.dispatch_crawled_notices(
            sm,
            [
                RawNotice(
                    title="인천대 AI 경진대회 참가자 모집",
                    url="https://www.inu.ac.kr/bbs/1234",
                    body="AI 경진대회 신청 안내입니다.",
                    source="inu_main",
                )
            ],
            llm_fn=fake_notice_llm,
            force_enabled=True,
            embedder=fake_embedder,
        )
        assert dispatch_res["processed"] == 1
        assert dispatch_res["errors"] == 0
        assert fake_embedder.calls == 1

        async with sm() as session:
            cached = (
                await session.execute(
                    select(NoticeStructuredCache).where(
                        NoticeStructuredCache.url == "https://www.inu.ac.kr/bbs/1234"
                    )
                )
            ).scalar_one()
            assert cached.embedding is not None and len(cached.embedding) == 1024

            # 현재 시각이 방해금지 시간대(23~07시)여도 벡터 역매칭 대상자 탐지가 되는지 직접 검증
            from app.proactive.vector_matcher import match_memories_for_notice

            matched = await match_memories_for_notice(session, cached)
            assert uid in {m.user_id for m in matched}

            council_res = await proactive_service.poll_council_notices(
                session, now_kst=now, embedder=fake_embedder
            )
            assert council_res["processed"] == 1
            assert fake_embedder.calls == 2

            council_cached = (
                await session.execute(
                    select(NoticeStructuredCache).where(
                        NoticeStructuredCache.url == "https://council.inu.ac.kr/notice/777"
                    )
                )
            ).scalar_one()
            assert council_cached.embedding is not None and len(council_cached.embedding) == 1024
            council_msgs = (
                await session.execute(select(AgentMessage).where(AgentMessage.user_id == uid))
            ).scalars().all()
            assert len(council_msgs) >= 1

            # embedder=None 경로가 app.crawler.embedder.default_embedder를 올바르게 import하는지 검증
            import app.crawler.embedder as crawler_embedder

            monkeypatch.setattr(crawler_embedder, "default_embedder", lambda: fake_embedder)
            monkeypatch.setattr(settings, "CRAWLER_EMBEDDING_BASE_URL", "http://embed-test.local")
            council_res_auto = await proactive_service.poll_council_notices(
                session, now_kst=now, embedder=None
            )
            assert council_res_auto["processed"] == 1

    asyncio.run(_run())


def test_memory_extractor_filters_notice_summary_and_sets_temporal_ttl(stage2_db):
    async def _run():
        from sqlalchemy import select

        sm = get_sessionmaker()
        assert sm is not None
        async with sm() as session:
            user = AgentUser(identity_hash="hash-memfilter-1", status="ACTIVE")
            session.add(user)
            await session.flush()
            uid = user.id
            await session.commit()

        # 1) 공지 본문 요약 FACT는 저장되지 않아야 함
        async def notice_summary_llm(_prompt: str) -> str:
            return json.dumps(
                {
                    "memories": [
                        {
                            "factText": "2027-1학기 RISE 교과목은 교수님마다 신청 기간과 방법이 다르므로 개별 확인이 필요함",
                            "memoryType": "FACT",
                            "category": "academic",
                            "ttlDays": None,
                        }
                    ]
                },
                ensure_ascii=False,
            )

        res_blocked = await extract_memories_from_turn(
            sm,
            uid,
            '"[학사공지] 2027-1학기 RISE 교과목 수강 사전 신청 안내" 일정과 신청 방법 자세히 알려줘',
            "2027학년도 1학기 정보통신공학과 RISE 교과목 수강생 모집 안내예요.",
            llm_fn=notice_summary_llm,
        )
        assert res_blocked["created"] == 0

        # 2) 학생 관심 의도(OPEN_INTENT)와 학생 지속 속성(FACT)은 정상 저장됨
        async def personal_llm(_prompt: str) -> str:
            return json.dumps(
                {
                    "memories": [
                        {
                            "factText": "2027-1학기 RISE 교과목 신청에 관심 있음",
                            "memoryType": "OPEN_INTENT",
                            "category": "academic",
                            "ttlDays": None,
                        },
                        {
                            "factText": "컴퓨터공학부 4학년임",
                            "memoryType": "FACT",
                            "category": "general",
                            "ttlDays": None,
                        },
                    ]
                },
                ensure_ascii=False,
            )

        res_saved = await extract_memories_from_turn(
            sm,
            uid,
            "컴퓨터공학부 4학년인데 2027-1학기 RISE 교과목 신청해볼까 해",
            "관련 안내입니다.",
            llm_fn=personal_llm,
        )
        assert res_saved["created"] == 2

        # 3) 시한성(특정 학기) FACT에 ttlDays가 None이어도 약 45일 만료가 자동 부여됨
        async def temporal_fact_llm(_prompt: str) -> str:
            return json.dumps(
                {
                    "memories": [
                        {
                            "factText": "2027-1학기 복수전공을 준비 중임",
                            "memoryType": "FACT",
                            "category": "academic",
                            "ttlDays": None,
                        }
                    ]
                },
                ensure_ascii=False,
            )

        res_temporal = await extract_memories_from_turn(
            sm,
            uid,
            "2027-1학기에 복수전공 신청하려고 준비 중이야",
            "일정을 알려드릴게요.",
            llm_fn=temporal_fact_llm,
        )
        assert res_temporal["created"] == 1

        async with sm() as session:
            rows = (
                await session.execute(
                    select(AgentMemory).where(AgentMemory.user_id == uid).order_by(AgentMemory.id.asc())
                )
            ).scalars().all()
            by_text = {r.fact_text: r for r in rows}
            assert "2027-1학기 RISE 교과목은 교수님마다 신청 기간과 방법이 다르므로 개별 확인이 필요함" not in by_text
            assert by_text["컴퓨터공학부 4학년임"].expires_at is None
            assert by_text["2027-1학기 RISE 교과목 신청에 관심 있음"].expires_at is not None
            temporal_exp = by_text["2027-1학기 복수전공을 준비 중임"].expires_at
            assert temporal_exp is not None
            temporal_utc = temporal_exp if temporal_exp.tzinfo else temporal_exp.replace(tzinfo=timezone.utc)
            delta_days = (temporal_utc - datetime.now(timezone.utc)).total_seconds() / 86400
            assert 43 <= delta_days <= 46

    asyncio.run(_run())

