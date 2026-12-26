from __future__ import annotations

import json
import random
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.community.filters import cosine_similarity, inspect_post, inspect_reply
from app.community.schedule_plan import (
    MIN_POST_GAP_MINUTES,
    MIN_REPLY_DELAY_MINUTES,
    MAX_REPLY_DELAY_MINUTES,
    build_daily_post_slots,
    reply_delay_minutes_for_post,
)
from app.community.seed_picker import (
    CommunitySeed,
    build_everyday_seeds,
    build_schedule_seed_text,
    filter_available_seeds,
    pick_weighted_seed,
)
from app.community.worker import run_community_post_cycle, run_community_reply_cycle
from app.db.base import Base
from app.db.models import CommunityBotLog
from app.proactive.nudge_guard import KST


def test_filters_catch_ai_slop_profanity_and_parrot():
    assert inspect_post("자유게시판", "오늘 날씨", "안녕하세요 학우 여러분 참고하세요")
    assert inspect_post("자유게시판", "오늘 날씨", "송도 바람 존나 많이 부네")
    assert inspect_post("자유게시판", "복수전공 준비 시기", "2학년 때 시작하면 괜찮을까요")
    assert inspect_post("자유게시판", "오늘 좀 낫네", "구름 끼어서 걷기 괜찮더라") == []
    assert inspect_post("정보게시판", "복전 증원 요청", "필수과목 증원 잘 해주시나요?") == []
    assert inspect_post("새내기게시판", "1긱 3긱 차이", "새내기인데 어디가 더 무난한가요?") == []
    assert inspect_post("기숙사", "3긱 2학년 추합 대부분 얼마나 도나요?", "ㅈㄱㄴ") == []
    assert inspect_post("기숙사", "3긱 추합?", "ㅈㄱㄴ")
    assert inspect_post("수강신청", "다음 학기 시간표", "3연강이랑 공강 중 뭐가 더 나을까")
    assert inspect_post("장학금", "국가장학금 신청", "다들 신청 완료하셨나요?")
    assert inspect_post("학산도서관", "도서관 몇 시쯤 감", "오전 9시면 무난할까요?")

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


def test_daily_post_slots_respect_gap_and_day_type():
    weekday = datetime(2026, 12, 28, 9, 0, tzinfo=KST)
    weekend = datetime(2026, 12, 27, 9, 0, tzinfo=KST)

    wd_slots = build_daily_post_slots(weekday, 4, is_off_day=False, rng=random.Random(42))
    we_slots = build_daily_post_slots(weekend, 4, is_off_day=True, rng=random.Random(42))

    assert 2 <= len(wd_slots) <= 4
    assert 1 <= len(we_slots) <= 2

    mins = [int(s[:2]) * 60 + int(s[3:]) for s in wd_slots]
    for a, b in zip(mins, mins[1:]):
        assert b - a >= MIN_POST_GAP_MINUTES
    assert all(8 <= int(s[:2]) <= 23 for s in wd_slots + we_slots)


def test_reply_delay_is_deterministic_within_bounds():
    d1 = reply_delay_minutes_for_post(101)
    d2 = reply_delay_minutes_for_post(101)
    assert d1 == d2
    assert MIN_REPLY_DELAY_MINUTES <= d1 <= MAX_REPLY_DELAY_MINUTES


@pytest.mark.asyncio
async def test_post_cycle_dampens_on_organic_traffic():
    fake_client = AsyncMock()
    fake_client.get_candidates.return_value = [
        {"postId": 1, "authorIsBot": False},
        {"postId": 2, "authorIsBot": False},
        {"postId": 3, "authorIsBot": False},
    ]
    res = await run_community_post_cycle(
        None,
        now_kst=datetime(2026, 12, 28, 12, 15, tzinfo=KST),
        portal_client=fake_client,
        dry_run=True,
        force=False,
    )
    assert res["status"] == "skipped_organic_traffic"
    assert res["organic_count"] == 3
    fake_client.create_post.assert_not_called()


def test_everyday_seeds_gate_umbrella_time_weather_and_vacation():
    # 맑고 추운 방학 새벽 2시: 우산/점심/산책/통학 제외, 방학 시드 포함
    night_vac = datetime(2026, 12, 27, 2, 20, tzinfo=KST)
    seeds_night = build_everyday_seeds(night_vac, weather="맑음 -2도", cafeteria="일요일이라 쉽니다")
    keys_night = {s.seed_key for s in seeds_night}
    assert not any("umbrella" in k for k in keys_night)
    assert not any("daily_lunch_choice" in k for k in keys_night)
    assert not any("daily_walk" in k for k in keys_night)
    assert not any("daily_bus_wait" in k for k in keys_night)
    assert any("vac_dorm_wait" in k for k in keys_night)
    assert any("vac_freshman" in k for k in keys_night)

    # 비 오는 학기 중 평일 점심 12시: 우산/점심 포함, 산책 제외, 주말 제외
    rainy_lunch = datetime(2026, 10, 14, 12, 10, tzinfo=KST)
    seeds_lunch = build_everyday_seeds(rainy_lunch, weather="비 14도", cafeteria="제육볶음")
    keys_lunch = {s.seed_key for s in seeds_lunch}
    assert any("weather_umbrella" in k for k in keys_lunch)
    assert any("daily_lunch_choice" in k for k in keys_lunch)
    assert not any("daily_walk" in k for k in keys_lunch)
    assert not any("daily_weekend" in k for k in keys_lunch)


def test_schedule_seed_text_distinguishes_ongoing_and_upcoming():
    today = datetime(2026, 12, 27, 12, 0, tzinfo=KST).date()
    ongoing = build_schedule_seed_text("동계 계절학기", "2026-12-22", "2027-01-15", today)
    upcoming = build_schedule_seed_text("수강신청", "2027-02-01", "2027-02-05", today)
    assert "현재 진행 중" in ongoing
    assert "다가오는" in upcoming


def test_same_day_weather_cooldown_blocks_walk_and_umbrella():
    now = datetime(2026, 10, 14, 15, 0, tzinfo=KST)
    candidates = [
        CommunitySeed("weather", "weather:2026-10-14", "자유게시판", "오늘 날씨", "초단문 1줄"),
        CommunitySeed("weather", "weather_umbrella:2026-10-14", "자유게시판", "우산", "초단문 1줄"),
        CommunitySeed("everyday", "everyday:2026-W41:daily_walk", "자유게시판", "산책", "초단문 1줄"),
        CommunitySeed("everyday", "everyday:2026-W41:daily_assignment", "자유게시판", "할 일", "초단문 1줄"),
    ]
    pool = filter_available_seeds(candidates, {"weather:2026-10-14"}, now)
    assert [s.seed_key for s in pool] == ["everyday:2026-W41:daily_assignment"]
