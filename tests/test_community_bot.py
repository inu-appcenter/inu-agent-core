from __future__ import annotations

import json
import random
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.community.filters import cosine_similarity, inspect_post, inspect_reply
from app.community.seed_picker import CommunitySeed, filter_available_seeds, pick_weighted_seed
from app.community.worker import run_community_post_cycle, run_community_reply_cycle
from app.db.base import Base
from app.db.models import CommunityBotLog
from app.proactive.nudge_guard import KST


def test_filters_catch_ai_slop_profanity_and_parrot():
    assert inspect_post("자유게시판", "오늘 날씨", "안녕하세요 학우 여러분 참고하세요")
    assert inspect_post("자유게시판", "오늘 날씨", "송도 바람 존나 많이 부네")
    assert inspect_post("자유게시판", "복수전공 준비 시기", "2학년 때 시작하면 괜찮을까요")
    assert inspect_post("자유게시판", "오늘 좀 낫네", "구름 끼어서 걷기 괜찮더라") == []

    assert inspect_reply(True, "진짜 중간고사라 그런지 자리 없네")
    assert inspect_reply(True, "평일은 9시부터 21시까지 운영함")
    assert inspect_reply(True, "오늘 제육 먹는데 줄 좀 길더라", check_field_hallucination=True)
    assert inspect_reply(True, "평일에는 밤 9시까지 한대") == []


def test_cosine_similarity_basic():
    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)


def test_seed_picker_cooldown_excludes_used_keys():
    now = datetime(2026, 12, 27, 12, 0, tzinfo=KST)
    candidates = [
        CommunitySeed("cafeteria", "cafeteria:2026-12-27", "자유게시판", "오늘 학식", "초단문 1줄"),
        CommunitySeed("weather", "weather:2026-12-27", "자유게시판", "오늘 날씨", "초단문 1줄"),
    ]
    pool = filter_available_seeds(candidates, {"cafeteria:2026-12-27"}, now)
    assert [s.seed_key for s in pool] == ["weather:2026-12-27"]
    picked = pick_weighted_seed(candidates, {"cafeteria:2026-12-27"}, now, rng=random.Random(1))
    assert picked is not None and picked.seed_key == "weather:2026-12-27"


@pytest.mark.asyncio
async def test_worker_dry_run_logs_without_publishing(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    fake_client = AsyncMock()
    fake_client.get_active_bots.return_value = [
        {
            "code": "persona_002",
            "displayName": "통학러",
            "personaRole": "통학 학생",
            "tonePrompt": "털털한 반말",
            "preferredCategories": "자유게시판",
            "dailyPostLimit": 2,
            "dailyReplyLimit": 3,
            "allowBotSeedReply": True,
            "todayPostCount": 0,
            "todayReplyCount": 0,
        }
    ]
    now = datetime(2026, 12, 27, 13, 20, tzinfo=KST)

    async def fake_collect(_session, _now):
        return [CommunitySeed("weather", "weather:2026-12-27", "자유게시판", "송도 6도 구름", "초단문 1줄")]

    monkeypatch.setattr("app.community.worker.collect_live_seeds", fake_collect)

    async def fake_llm(_sys, _usr, _temp):
        return json.dumps({"category": "자유게시판", "title": "오늘 송도 좀 낫네", "content": "구름 끼어서 걷기 괜찮더라"}, ensure_ascii=False)

    async def fake_embed(_text):
        return [0.1, 0.2, 0.3]

    async with sm() as session:
        res = await run_community_post_cycle(
            session,
            now_kst=now,
            portal_client=fake_client,
            llm_fn=fake_llm,
            embed_fn=fake_embed,
            dry_run=True,
            rng=random.Random(1),
        )
        assert res["status"] == "ok"
        assert res["dry_run"] is True
        fake_client.create_post.assert_not_called()

    # reply cycle: authorIsBot=True, same bot excluded -> skip
    fake_client.get_candidates.return_value = [
        {
            "postId": 10,
            "category": "자유게시판",
            "title": "오늘 송도 좀 낫네",
            "content": "구름 끼어서 걷기 괜찮더라",
            "createdAt": (now - timedelta(minutes=20)).isoformat(),
            "replyCount": 0,
            "authorIsBot": True,
            "authorBotCode": "persona_002",
            "botReplyCount": 0,
        }
    ]
    async with sm() as session:
        r_res = await run_community_reply_cycle(
            session,
            now_kst=now,
            portal_client=fake_client,
            llm_fn=fake_llm,
            dry_run=True,
            rng=random.Random(0),
        )
        assert r_res["status"] == "skipped_no_eligible_target"
        fake_client.create_reply.assert_not_called()

    await engine.dispose()


@pytest.mark.asyncio
async def test_worker_force_bypasses_quiet_hours_without_db(monkeypatch):
    fake_client = AsyncMock()
    fake_client.get_active_bots.return_value = [
        {
            "code": "persona_002",
            "displayName": "통학러",
            "personaRole": "통학 학생",
            "tonePrompt": "털털한 반말",
            "preferredCategories": "자유게시판",
            "dailyPostLimit": 0,
            "dailyReplyLimit": 0,
            "allowBotSeedReply": True,
            "todayPostCount": 9,
            "todayReplyCount": 9,
        }
    ]
    quiet_now = datetime(2026, 12, 27, 2, 0, tzinfo=KST)

    async def fake_collect(_session, _now):
        return [CommunitySeed("weather", "weather:2026-12-27", "자유게시판", "송도 6도 구름", "초단문 1줄")]

    monkeypatch.setattr("app.community.worker.collect_live_seeds", fake_collect)

    async def fake_llm(_sys, _usr, _temp):
        return json.dumps({"category": "자유게시판", "title": "새벽에 춥네", "content": "바람 많이 불어서 창문 닫아야겠다"}, ensure_ascii=False)

    async def fake_embed(_text):
        return None

    res = await run_community_post_cycle(
        None,
        now_kst=quiet_now,
        portal_client=fake_client,
        llm_fn=fake_llm,
        embed_fn=fake_embed,
        dry_run=True,
        force=True,
        rng=random.Random(1),
    )
    assert res["status"] == "ok"
    assert res["title"] == "새벽에 춥네"
