from __future__ import annotations

import json
import random
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.community.campus_briefing import LiveCampusBriefing, _schedule_tense_label
from app.community.campus_season import get_campus_season_context
from app.community.filters import cosine_similarity, inspect_post, inspect_reply
from app.community.generator import generate_post, generate_reply, plan_community_post
from app.community.schedule_plan import (
    MAX_REPLY_DELAY_MINUTES,
    MIN_POST_GAP_MINUTES,
    MIN_REPLY_DELAY_MINUTES,
    build_daily_post_slots,
    reply_delay_minutes_for_post,
    target_reply_count_for_post,
)
from app.community.worker import _select_reply_targets, run_community_post_cycle, run_community_reply_cycle
from app.db.base import Base
from app.db.models import CommunityBotLog
from app.proactive.nudge_guard import KST
from app.proactive.portal_public_feed import clear_memory_cache, get_recent_portal_notices


def _sample_briefing(now: datetime) -> LiveCampusBriefing:
    return LiveCampusBriefing(
        now_kst=now,
        time_slot_ko="오후",
        is_vacation=True,
        weather="맑음 2도",
        cafeteria=None,
        schedules=[{"title": "동계 계절학기", "start": "2026-12-22", "end": "2027-01-13"}],
        portal_notices=[{"id": "101", "category": "장학금", "title": "2026-2 겨울방학 국가근로장학생 모집", "createDate": "2026-12-24"}],
        council_notices=[],
        structured_notices=[],
        recent_post_titles=["어제 늦게 잤더니 죽겠다"],
    )


def test_filters_catch_ai_slop_profanity_nonexistent_facility_and_redundancy():
    assert inspect_post("자유게시판", "오늘 날씨", "안녕하세요 학우 여러분 참고하세요")
    assert inspect_post("자유게시판", "오늘 날씨", "송도 바람 존나 많이 부네")
    assert inspect_post("자유게시판", "복수전공 준비 시기", "2학년 때 시작하면 괜찮을까요")
    assert inspect_post("기숙사", "4긱 추합 질문", "이번에 4긱 신청했는데 추합 얼마나 도나요?")
    assert inspect_post("기숙사", "10긱 추합 질문", "이번에 10긱 신청했는데 추합 얼마나 도나요?")
    assert inspect_post("기숙사", "제4기숙사 입사", "내년 학기부터 제4기숙사 들어갈 수 있나요?")
    assert inspect_post("기숙사", "제10기숙사 입사", "내년 학기부터 제10기숙사 들어갈 수 있나요?")
    assert inspect_post("자유게시판", "본가 내려오니까 잠만 자게 됨", "본가 내려오니까 잠만 자게 되네 진짜")
    assert inspect_post("자유게시판", "오늘 좀 낫네", "구름 끼어서 걷기 괜찮더라") == []
    assert inspect_post("정보게시판", "복전 증원 요청", "필수과목 증원 잘 해주시나요?") == []
    assert inspect_post("새내기게시판", "1긱 3긱 차이", "새내기인데 어디가 더 무난한가요?") == []
    assert inspect_post("기숙사", "3긱 2학년 추합 대부분 얼마나 도나요?", "ㅈㄱㄴ") == []
    assert inspect_post("기숙사", "3긱 추합?", "ㅈㄱㄴ")
    assert inspect_post("수강신청", "다음 학기 시간표", "3연강이랑 공강 중 뭐가 더 나을까")

    assert inspect_reply(True, "진짜 중간고사라 그런지 자리 없네")
    assert inspect_reply(True, "평일은 9시부터 21시까지 운영함")
    assert inspect_reply(True, "4긱은 내년에도 안 열릴 듯")
    assert inspect_reply(True, "오늘 제육 먹는데 줄 좀 길더라", check_field_hallucination=True)
    assert inspect_reply(True, "평일에는 밤 9시까지 한대") == []


def test_cosine_similarity_basic():
    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_two_stage_post_cycle_calls_rag_and_logs(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    now = datetime(2026, 12, 27, 13, 20, tzinfo=KST)
    fake_client = AsyncMock()
    fake_client.get_feature_flags.return_value = {"postEnabled": True, "replyEnabled": True}
    fake_client.get_candidates.return_value = []
    fake_client.get_active_bots.return_value = [
        {
            "code": "persona_005",
            "displayName": "고학년",
            "personaRole": "고학년/복학생",
            "tonePrompt": "담백한 구어체",
            "preferredCategories": "정보게시판,자유게시판",
            "dailyPostLimit": 2,
            "dailyReplyLimit": 3,
            "allowBotSeedReply": True,
            "todayPostCount": 0,
            "todayReplyCount": 0,
        }
    ]

    async def fake_briefing(_session, _now, recent_post_titles=(), cooldown_keys=()):
        return _sample_briefing(_now)

    monkeypatch.setattr("app.community.worker.gather_live_campus_briefing", fake_briefing)

    calls = {"llm": 0, "rag": []}

    async def fake_llm(sys_prompt, usr_prompt, _temp):
        calls["llm"] += 1
        if "주제 기획 에이전트" in sys_prompt:
            return json.dumps(
                {
                    "mode": "campus_fact",
                    "topic_key": "notice:101",
                    "category": "정보게시판",
                    "style_slot": "존댓말 질문형",
                    "angle": "겨울방학 국가근로장학생 신청 경험 묻기",
                    "rag_query": "인천대 동계방학 국가근로장학생 신청 자격",
                },
                ensure_ascii=False,
            )
        assert "공식 RAG 근거: 재학생 우선 선발" in usr_prompt
        return json.dumps(
            {
                "category": "정보게시판",
                "title": "동계 국가근로 모집 떴던데",
                "content": "재학생 기준으로 선발한다던데 방학 때 해보신 분 분위기 어떤지 알려주세요",
            },
            ensure_ascii=False,
        )

    async def fake_rag(q):
        calls["rag"].append(q)
        return "공식 RAG 근거: 재학생 우선 선발"

    async def fake_embed(_text):
        return [0.1, 0.2, 0.3]

    async with sm() as session:
        res = await run_community_post_cycle(
            session,
            now_kst=now,
            portal_client=fake_client,
            llm_fn=fake_llm,
            embed_fn=fake_embed,
            rag_fn=fake_rag,
            dry_run=True,
            rng=random.Random(1),
        )
        assert res["status"] == "ok"
        assert res["mode"] == "campus_fact"
        assert res["topic_key"] == "notice:101"
        assert res["rag_used"] is True
        assert calls["rag"] == ["인천대 동계방학 국가근로장학생 신청 자격"]
        assert calls["llm"] == 2
        fake_client.create_post.assert_not_called()

    await engine.dispose()


@pytest.mark.asyncio
async def test_force_post_keeps_24h_cooldown_keys(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    now = datetime(2026, 12, 27, 2, 0, tzinfo=KST)
    async with sm() as session:
        session.add(
            CommunityBotLog(
                action_type="post",
                persona_code="persona_002",
                seed_type="campus_fact",
                seed_key="notice:101",
                title="기존 공지 글",
                content="이미 올린 글 내용입니다 테스트",
                dry_run=True,
                created_at=now - timedelta(hours=2),
            )
        )
        await session.commit()

    fake_client = AsyncMock()
    fake_client.get_feature_flags.return_value = {"postEnabled": True, "replyEnabled": True}
    fake_client.get_candidates.return_value = []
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

    async def fake_briefing(_session, _now, recent_post_titles=(), cooldown_keys=()):
        return _sample_briefing(_now)

    monkeypatch.setattr("app.community.worker.gather_live_campus_briefing", fake_briefing)

    captured = {"planner_prompt": ""}

    async def fake_llm(sys_prompt, usr_prompt, _temp):
        if "주제 기획 에이전트" in sys_prompt:
            captured["planner_prompt"] = usr_prompt
            return json.dumps(
                {
                    "mode": "timely_everyday",
                    "topic_key": "everyday:late_night_ramen",
                    "category": "자유게시판",
                    "style_slot": "초단문 1줄",
                    "angle": "새벽에 출출해서 야식 참을지 고민",
                    "rag_query": "",
                },
                ensure_ascii=False,
            )
        return json.dumps(
            {"category": "자유게시판", "title": "이 시간에 배고프네", "content": "참아야 하는데 라면 물 올릴지 고민된다"},
            ensure_ascii=False,
        )

    async def fake_embed(_text):
        return None

    async with sm() as session:
        res = await run_community_post_cycle(
            session,
            now_kst=now,
            portal_client=fake_client,
            llm_fn=fake_llm,
            embed_fn=fake_embed,
            rag_fn=None,
            dry_run=True,
            force=True,
            rng=random.Random(1),
        )
        assert res["status"] == "ok"
        assert "notice:101" in captured["planner_prompt"]

    await engine.dispose()


@pytest.mark.asyncio
async def test_reply_cycle_falls_back_to_next_candidate_and_uses_rag(monkeypatch):
    now = datetime(2026, 12, 27, 14, 0, tzinfo=KST)
    fake_client = AsyncMock()
    fake_client.get_active_bots.return_value = [
        {
            "code": "persona_003",
            "displayName": "기숙사생",
            "personaRole": "기숙사생",
            "tonePrompt": "담백한 구어체",
            "preferredCategories": "기숙사,자유게시판",
            "dailyPostLimit": 2,
            "dailyReplyLimit": 3,
            "allowBotSeedReply": True,
            "todayPostCount": 0,
            "todayReplyCount": 0,
        }
    ]
    fake_client.get_candidates.return_value = [
        {
            "postId": 100,
            "category": "자유게시판",
            "title": "분쟁 글 테스트",
            "content": "저격성 내용 테스트입니다",
            "createdAt": (now - timedelta(minutes=20)).isoformat(),
            "replyCount": 0,
            "authorIsBot": False,
            "authorBotCode": None,
            "botReplyCount": 0,
        },
        {
            "postId": 101,
            "category": "기숙사",
            "title": "1긱 통금 규정 어떻게 되나요?",
            "content": "외박 신청 안 하면 벌점 받는지 알고 싶어요",
            "createdAt": (now - timedelta(minutes=25)).isoformat(),
            "replyCount": 0,
            "authorIsBot": False,
            "authorBotCode": None,
            "botReplyCount": 0,
        },
    ]

    async def fake_briefing(_session, _now, recent_post_titles=(), cooldown_keys=()):
        return _sample_briefing(_now)

    monkeypatch.setattr("app.community.worker.gather_live_campus_briefing", fake_briefing)

    rag_calls = []

    async def fake_rag(q):
        rag_calls.append(q)
        return "생활원 규정상 무단외박은 벌점 부과 대상"

    async def fake_llm(_sys, usr_prompt, _temp):
        if "분쟁 글 테스트" in usr_prompt:
            return json.dumps({"should_reply": False, "reason": "저격성", "reply": ""}, ensure_ascii=False)
        assert "생활원 규정상 무단외박은 벌점 부과 대상" in usr_prompt
        return json.dumps({"should_reply": True, "reason": "규정 질문", "reply": "무단외박하면 벌점 나온대요 미리 신청하는 게 좋아요"}, ensure_ascii=False)

    res = await run_community_reply_cycle(
        None,
        now_kst=now,
        portal_client=fake_client,
        llm_fn=fake_llm,
        rag_fn=fake_rag,
        dry_run=True,
        force=True,
        rng=random.Random(0),
    )
    assert res["status"] == "ok"
    assert res["target_post_id"] == 101
    assert res["tried_post_ids"] == [100, 101]
    assert len(rag_calls) == 1


def test_daily_post_slots_respect_gap_and_day_type():
    weekday = datetime(2026, 12, 28, 9, 0, tzinfo=KST)
    weekend = datetime(2026, 12, 27, 9, 0, tzinfo=KST)

    wd_slots = build_daily_post_slots(weekday, 20, is_off_day=False, rng=random.Random(42))
    we_slots = build_daily_post_slots(weekend, 20, is_off_day=True, rng=random.Random(42))

    assert 15 <= len(wd_slots) <= 20
    assert 10 <= len(we_slots) <= 14

    mins = [int(s[:2]) * 60 + int(s[3:]) for s in wd_slots]
    for a, b in zip(mins, mins[1:]):
        assert b - a >= MIN_POST_GAP_MINUTES
    assert all((0 <= int(s[:2]) <= 1 or 8 <= int(s[:2]) <= 23) for s in wd_slots + we_slots)


@pytest.mark.asyncio
async def test_quiet_hours_allow_midnight_to_1am_and_skip_3am():
    fake_client = AsyncMock()
    fake_client.get_runtime_config.return_value = None
    fake_client.get_feature_flags.return_value = {"postEnabled": True, "replyEnabled": True, "aiPostEnabled": True}
    fake_client.get_active_bots.return_value = []

    res_late = await run_community_post_cycle(
        None,
        now_kst=datetime(2026, 12, 28, 0, 30, tzinfo=KST),
        portal_client=fake_client,
        dry_run=True,
        force=False,
    )
    assert res_late["status"] == "skipped_no_active_bots"

    res_quiet = await run_community_post_cycle(
        None,
        now_kst=datetime(2026, 12, 28, 3, 0, tzinfo=KST),
        portal_client=fake_client,
        dry_run=True,
        force=False,
    )
    assert res_quiet["status"] == "skipped_quiet_hours"


def test_reply_delay_is_deterministic_within_bounds():
    d1 = reply_delay_minutes_for_post(101)
    d2 = reply_delay_minutes_for_post(101)
    assert d1 == d2
    assert MIN_REPLY_DELAY_MINUTES <= d1 <= MAX_REPLY_DELAY_MINUTES


@pytest.mark.asyncio
async def test_post_cycle_dampens_on_organic_traffic():
    fake_client = AsyncMock()
    fake_client.get_feature_flags.return_value = {"postEnabled": True, "replyEnabled": True}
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


@pytest.mark.asyncio
async def test_cycles_skip_without_llm_when_feature_flag_disabled():
    fake_client = AsyncMock()
    fake_client.get_feature_flags.return_value = {"postEnabled": False, "replyEnabled": False}
    llm_called = False

    async def fail_if_called(*_args, **_kwargs):
        nonlocal llm_called
        llm_called = True
        return "{}"

    post_res = await run_community_post_cycle(
        None,
        now_kst=datetime(2026, 12, 28, 12, 15, tzinfo=KST),
        portal_client=fake_client,
        llm_fn=fail_if_called,
        dry_run=False,
        force=False,
    )
    reply_res = await run_community_reply_cycle(
        None,
        now_kst=datetime(2026, 12, 28, 12, 15, tzinfo=KST),
        portal_client=fake_client,
        llm_fn=fail_if_called,
        dry_run=False,
        force=False,
    )
    assert post_res["status"] == "skipped_feature_flag_disabled"
    assert reply_res["status"] == "skipped_feature_flag_disabled"
    assert llm_called is False
    fake_client.get_candidates.assert_not_called()


def test_schedule_tense_label_distinguishes_ongoing_and_upcoming():
    assert _schedule_tense_label("2026-12-22", "2027-01-15", "2026-12-27") == "진행 중"
    assert _schedule_tense_label("2027-02-01", "2027-02-05", "2026-12-27") == "예정"


@pytest.mark.asyncio
async def test_recent_portal_notices_parses_formats_and_respects_days_and_cache(monkeypatch):
    clear_memory_cache()
    fetch_calls = {"count": 0}

    async def fake_fetch(path, params=None, http_client=None):
        fetch_calls["count"] += 1
        return {
            "contents": [
                {"id": 1, "category": "학사", "title": "최신 공지 점형", "createDate": "2026. 12. 25."},
                {"id": 2, "category": "장학", "title": "최신 공지 슬래시", "createDate": "2026/12/20"},
                {"id": 3, "category": "일반", "title": "오래된 공지", "createDate": "2026-11-01"},
                {"id": 4, "category": "일반", "title": "날짜 없는 공지", "createDate": "미상"},
            ]
        }

    monkeypatch.setattr("app.proactive.portal_public_feed._fetch_json", fake_fetch)
    now = datetime(2026, 12, 27, 10, 0, tzinfo=KST)
    res1 = await get_recent_portal_notices(limit=10, days=10, now_kst=now)
    res2 = await get_recent_portal_notices(limit=10, days=3, now_kst=now)

    assert [r["title"] for r in res1] == ["최신 공지 점형", "최신 공지 슬래시"]
    assert [r["title"] for r in res2] == ["최신 공지 점형"]
    assert fetch_calls["count"] == 1
    clear_memory_cache()


@pytest.mark.asyncio
async def test_planner_retries_on_cooldown_collision():
    now = datetime(2026, 12, 27, 10, 0, tzinfo=KST)
    briefing = _sample_briefing(now)
    attempts = {"n": 0}

    async def fake_llm(_sys, usr, _temp):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return json.dumps(
                {"mode": "campus_fact", "topic_key": "notice:101", "category": "정보게시판", "style_slot": "구어체 2줄", "angle": "중복", "rag_query": ""},
                ensure_ascii=False,
            )
        assert "notice:101" in usr
        return json.dumps(
            {"mode": "timely_everyday", "topic_key": "everyday:morning_coffee", "category": "자유게시판", "style_slot": "초단문 1줄", "angle": "커피 고민", "rag_query": ""},
            ensure_ascii=False,
        )

    plan = await plan_community_post(
        bot={"displayName": "봇", "personaRole": "학생", "tonePrompt": "반말"},
        briefing=briefing,
        cooldown_keys={"notice:101"},
        target_mode="campus_fact",
        llm_fn=fake_llm,
    )
    assert plan is not None and plan["topic_key"] == "everyday:morning_coffee"
    assert attempts["n"] == 2


@pytest.mark.asyncio
async def test_generate_post_retries_on_embedding_similarity():
    now = datetime(2026, 12, 27, 10, 0, tzinfo=KST)
    briefing = _sample_briefing(now)
    plan = {"mode": "timely_everyday", "topic_key": "everyday:test", "category": "자유게시판", "style_slot": "초단문 1줄", "angle": "일상"}
    attempts = {"n": 0}

    async def fake_llm(_sys, usr, _temp):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return json.dumps({"category": "자유게시판", "title": "너무 비슷한 글", "content": "아침에 일어나기 정말 힘들어 죽겠다"}, ensure_ascii=False)
        assert "유사도 과다" in usr
        return json.dumps({"category": "자유게시판", "title": "산책하기 딱 좋네", "content": "햇빛 잘 들어서 잠깐 나갔다 왔어"}, ensure_ascii=False)

    async def fake_embed(text):
        return [1.0, 0.0] if "비슷한" in text else [0.0, 1.0]

    res = await generate_post(
        bot={"displayName": "봇", "personaRole": "학생", "tonePrompt": "반말"},
        briefing=briefing,
        plan=plan,
        recent_embeddings=[[1.0, 0.0]],
        llm_fn=fake_llm,
        embed_fn=fake_embed,
    )
    assert res is not None and res[1] == "산책하기 딱 좋네"
    assert attempts["n"] == 2


@pytest.mark.asyncio
async def test_generate_reply_skips_rag_for_non_question_post():
    rag_called = False

    async def fake_rag(_q):
        nonlocal rag_called
        rag_called = True
        return "unused"

    async def fake_llm(_sys, _usr, _temp):
        return json.dumps({"should_reply": True, "reason": "공감", "reply": "주말에는 그냥 푹 쉬는 게 최고지"}, ensure_ascii=False)

    reply = await generate_reply(
        bot={"displayName": "봇", "personaRole": "학생", "tonePrompt": "반말"},
        post_category="자유게시판",
        post_title="주말이라 너무 좋다",
        post_content="아무것도 안 하고 누워만 있는 중",
        llm_fn=fake_llm,
        rag_fn=fake_rag,
    )
    assert reply == "주말에는 그냥 푹 쉬는 게 최고지"
    assert rag_called is False


@pytest.mark.asyncio
async def test_reply_cycle_handles_llm_error_and_returns_skipped_when_all_fail(monkeypatch):
    now = datetime(2026, 12, 27, 14, 0, tzinfo=KST)
    fake_client = AsyncMock()
    fake_client.get_active_bots.return_value = [
        {"code": "persona_002", "displayName": "통학", "personaRole": "학생", "tonePrompt": "반말", "dailyReplyLimit": 3, "todayReplyCount": 0, "allowBotSeedReply": True}
    ]
    fake_client.get_candidates.return_value = [
        {"postId": 201, "category": "자유게시판", "title": "첫 글", "content": "첫 번째 테스트 본문입니다", "createdAt": (now - timedelta(minutes=20)).isoformat(), "authorIsBot": False, "botReplyCount": 0},
        {"postId": 202, "category": "자유게시판", "title": "둘째 글", "content": "두 번째 테스트 본문입니다", "createdAt": (now - timedelta(minutes=20)).isoformat(), "authorIsBot": False, "botReplyCount": 0},
    ]

    async def fake_briefing(_session, _now, recent_post_titles=(), cooldown_keys=()):
        return _sample_briefing(_now)

    monkeypatch.setattr("app.community.worker.gather_live_campus_briefing", fake_briefing)

    async def failing_llm(_sys, _usr, _temp):
        raise RuntimeError("timeout")

    res = await run_community_reply_cycle(
        None,
        now_kst=now,
        portal_client=fake_client,
        llm_fn=failing_llm,
        rag_fn=None,
        dry_run=True,
        force=True,
        rng=random.Random(0),
    )
    assert res["status"] == "skipped_by_policy"
    assert res["tried_post_ids"] == [201, 202]


@pytest.mark.asyncio
async def test_non_force_post_cycle_uses_14_day_cooldown(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    now = datetime(2026, 12, 27, 13, 0, tzinfo=KST)
    async with sm() as session:
        session.add(
            CommunityBotLog(
                action_type="post",
                persona_code="persona_002",
                seed_type="campus_fact",
                seed_key="notice:old10",
                title="10일 전 글",
                content="10일 전에 올린 공지 글 내용입니다",
                dry_run=True,
                created_at=now - timedelta(days=10),
            )
        )
        await session.commit()

    fake_client = AsyncMock()
    fake_client.get_feature_flags.return_value = {"postEnabled": True, "replyEnabled": True}
    fake_client.get_candidates.return_value = []
    fake_client.get_active_bots.return_value = [
        {"code": "persona_002", "displayName": "통학", "personaRole": "학생", "tonePrompt": "반말", "dailyPostLimit": 2, "todayPostCount": 0}
    ]
    seen_cooldown = {}

    async def fake_briefing(_session, _now, recent_post_titles=(), cooldown_keys=()):
        seen_cooldown["keys"] = set(cooldown_keys)
        return _sample_briefing(_now)

    monkeypatch.setattr("app.community.worker.gather_live_campus_briefing", fake_briefing)

    async def fake_llm(sys_prompt, _usr, _temp):
        if "주제 기획 에이전트" in sys_prompt:
            return json.dumps({"mode": "timely_everyday", "topic_key": "everyday:lunch", "category": "자유게시판", "style_slot": "초단문 1줄", "angle": "점심 고민", "rag_query": ""}, ensure_ascii=False)
        return json.dumps({"category": "자유게시판", "title": "점심 뭐 먹을까", "content": "밖에 나가기 귀찮아서 집에 있는 거 먹을까 고민중"}, ensure_ascii=False)

    async def fake_embed(_text):
        return None

    async with sm() as session:
        res = await run_community_post_cycle(
            session,
            now_kst=now,
            portal_client=fake_client,
            llm_fn=fake_llm,
            embed_fn=fake_embed,
            rag_fn=None,
            dry_run=True,
            force=False,
            rng=random.Random(1),
        )
        assert res["status"] == "ok"
        assert "notice:old10" in seen_cooldown["keys"]

    await engine.dispose()


def test_target_reply_count_distribution_and_determinism():
    assert target_reply_count_for_post(12345, True) == target_reply_count_for_post(12345, True)
    assert target_reply_count_for_post(12345, False) == target_reply_count_for_post(12345, False)

    bot_counts = [target_reply_count_for_post(i, True) for i in range(1, 1001)]
    zero_ratio = bot_counts.count(0) / len(bot_counts)
    multi_ratio = sum(1 for c in bot_counts if c >= 2) / len(bot_counts)
    assert 0.38 <= zero_ratio <= 0.52
    assert 0.12 <= multi_ratio <= 0.28

    student_counts = [target_reply_count_for_post(i, False) for i in range(1, 1001)]
    assert student_counts.count(0) / len(student_counts) < zero_ratio


def test_reply_delay_increases_with_reply_index():
    d0 = reply_delay_minutes_for_post(42, 0)
    d1 = reply_delay_minutes_for_post(42, 1)
    d2 = reply_delay_minutes_for_post(42, 2)
    assert MIN_REPLY_DELAY_MINUTES <= d0 <= MAX_REPLY_DELAY_MINUTES
    assert d0 < d1 < d2 <= 165


def test_campus_season_context_covers_all_24_periods_and_prompt():
    keys = set()
    for month in range(1, 13):
        for day in (5, 20):
            ctx = get_campus_season_context(datetime(2027, month, day, 12, 0, tzinfo=KST))
            assert ctx.season_label
            assert len(ctx.themes) >= 4
            assert len(ctx.board_hints) == 4
            keys.add(ctx.period_key)
    assert len(keys) == 24

    now = datetime(2027, 1, 5, 14, 0, tzinfo=KST)
    briefing = LiveCampusBriefing(
        now_kst=now,
        time_slot_ko="오후",
        is_vacation=True,
        portal_notices=[{"id": str(i), "category": "공지", "title": f"공지 {i}", "createDate": "2027-01-01"} for i in range(1, 8)],
        season_context=get_campus_season_context(now),
    )
    block = briefing.to_prompt_block()
    assert "[현재 캠퍼스 시즌 맥락]" in block
    assert "01-early" in block
    assert "공지 4" in block
    assert "공지 5" not in block


def test_select_reply_targets_respects_target_count_and_excludes_prior_bots():
    now = datetime(2027, 1, 1, 15, 0, tzinfo=KST)
    zero_id = next(i for i in range(1, 500) if target_reply_count_for_post(i, True) == 0)
    multi_id = next(i for i in range(1, 500) if target_reply_count_for_post(i, True) >= 2)

    bots = [
        {"code": "persona_001", "dailyReplyLimit": 5, "todayReplyCount": 0, "allowBotSeedReply": True},
        {"code": "persona_002", "dailyReplyLimit": 5, "todayReplyCount": 0, "allowBotSeedReply": True},
        {"code": "persona_003", "dailyReplyLimit": 5, "todayReplyCount": 0, "allowBotSeedReply": True},
    ]
    candidates = [
        {
            "postId": zero_id,
            "createdAt": (now - timedelta(minutes=120)).isoformat(),
            "authorIsBot": True,
            "authorBotCode": "persona_001",
            "botReplyCount": 0,
        },
        {
            "postId": multi_id,
            "createdAt": (now - timedelta(minutes=170)).isoformat(),
            "authorIsBot": True,
            "authorBotCode": "persona_001",
            "botReplyCount": 1,
        },
    ]
    targets = _select_reply_targets(
        candidates,
        bots,
        now,
        random.Random(1),
        force=False,
        replied_bots_by_post={multi_id: {"persona_002"}},
    )
    assert len(targets) == 1
    cand, chosen = targets[0]
    assert cand["postId"] == multi_id
    assert chosen["code"] == "persona_003"
