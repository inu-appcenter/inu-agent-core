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
