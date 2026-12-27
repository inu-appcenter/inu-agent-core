from __future__ import annotations

import json
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.community.ai_curator import CuratableEvent, run_ai_curation_cycle
from app.community.filters import inspect_post
from app.community.runtime_config import (
    CategorySpec,
    CommunityRuntimeConfig,
    RoundupThemeSpec,
    format_category_prompt_block,
    is_within_active_hours,
    load_runtime_config,
    parse_runtime_config_payload,
    resolve_roundup_themes,
)
from app.community.schedule_plan import build_daily_post_slots, clear_daily_slots_cache, get_or_create_daily_slots
from app.db.base import Base
from app.db.models import CommunityBotLog
from app.proactive.nudge_guard import KST


def test_is_within_active_hours_handles_overnight_normal_and_all_day():
    assert is_within_active_hours(8, 8, 2) is True
    assert is_within_active_hours(23, 8, 2) is True
    assert is_within_active_hours(1, 8, 2) is True
    assert is_within_active_hours(2, 8, 2) is False
    assert is_within_active_hours(7, 8, 2) is False

    assert is_within_active_hours(8, 8, 22) is True
    assert is_within_active_hours(21, 8, 22) is True
    assert is_within_active_hours(22, 8, 22) is False

    assert is_within_active_hours(3, 0, 0) is True


def test_inspect_post_respects_dynamic_allowed_categories():
    issues = inspect_post("동아리홍보", "이번 주 밴드 공연 보러 올 사람", "금요일 저녁 소극장에서 진행한다고 하던데 같이 갈 사람 있나", allowed_categories=("동아리홍보",))
    assert issues == []

    issues_blocked = inspect_post("자유게시판", "이번 주 밴드 공연 보러 올 사람", "금요일 저녁 소극장에서 진행한다고 하던데 같이 갈 사람 있나", allowed_categories=("동아리홍보",))
    assert any("비허용 카테고리" in i for i in issues_blocked)


def test_format_category_prompt_block_and_roundup_fallback():
    specs = (CategorySpec("정보게시판", "장학/학사 정보"), CategorySpec("동아리"))
    block = format_category_prompt_block(specs)
    assert "['정보게시판', '동아리']" in block
    assert "정보게시판: 장학/학사 정보" in block

    cfg = parse_runtime_config_payload(
        {
            "flags": {"postEnabled": True, "replyEnabled": False, "aiPostEnabled": True},
            "botCategories": [{"name": "자유게시판", "guide": "일상"}],
            "aiCategories": [{"name": "정보게시판", "guide": "학사"}],
            "policy": {
                "roundupThemes": [
                    {"theme": "기숙사", "boardCategory": "삭제된게시판", "keywords": ["기숙사"], "defaultRagQuery": ""}
                ]
            },
        }
    )
    resolved = resolve_roundup_themes(cfg)
    assert len(resolved) == 1
    assert resolved[0].board_category == "정보게시판"


@pytest.mark.asyncio
async def test_load_runtime_config_falls_back_to_flags_when_config_missing():
    fake_client = AsyncMock()
    fake_client.get_runtime_config.return_value = None
    fake_client.get_feature_flags.return_value = {"postEnabled": True, "replyEnabled": False, "aiPostEnabled": True}

    cfg = await load_runtime_config(fake_client)
    assert cfg.flags == {"postEnabled": True, "replyEnabled": False, "aiPostEnabled": True}
    assert len(cfg.bot_categories) == 4
    assert len(cfg.ai_categories) == 4


@pytest.mark.asyncio
async def test_ai_curator_skips_when_ai_categories_empty_and_dry_run_skips_log(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    fake_client = AsyncMock()
    fake_client.get_runtime_config.return_value = {
        "flags": {"postEnabled": True, "replyEnabled": True, "aiPostEnabled": True},
        "botCategories": [{"name": "자유게시판", "guide": ""}],
        "aiCategories": [],
        "policy": {},
    }
    async with sm() as session:
        res_empty = await run_ai_curation_cycle(
            session,
            now_kst=datetime(2026, 12, 28, 11, 0, tzinfo=KST),
            portal_client=fake_client,
            dry_run=False,
            force=False,
        )
        assert res_empty["status"] == "skipped_no_allowed_categories"

    # dry_run=True일 때 content를 반환하고 DB 로그를 남기지 않음
    fake_client.get_runtime_config.return_value = {
        "flags": {"postEnabled": True, "replyEnabled": True, "aiPostEnabled": True},
        "botCategories": [{"name": "자유게시판", "guide": ""}],
        "aiCategories": [{"name": "정보게시판", "guide": "공지 요약"}],
        "policy": {"aiPostScoreThreshold": 70, "aiPushScoreThreshold": 85},
    }

    async def fake_collect(_now):
        return [
            CuratableEvent("notice", "5001", "ai:notice:5001", "2027-1학기 전과 신청 기간 연장", "학사", "기존 12/26 -> 12/30 연장", "학사과", "2026-12-27", "/home/notice/5001")
        ]

    monkeypatch.setattr("app.community.ai_curator.collect_curatable_events", fake_collect)

    async def fake_llm(sys_prompt, _usr, _temp):
        if "채점" in sys_prompt:
            return json.dumps({"target_scope": 25, "urgency": 25, "student_benefit": 20, "novelty": 10, "category": "정보게시판", "reason": "전교생 공지", "rag_query": ""}, ensure_ascii=False)
        return json.dumps(
            {
                "category": "정보게시판",
                "title": "[일정 변경] 전과 신청 12/30 연장",
                "content": "2027-1학기 전과 신청 마감이 12월 26일에서 12월 30일로 연장됐어요.\n\n· 대상: 전교생\n· 마감: 12월 30일\n\n세부 기준과 서류는 아래 참고 자료에서 확인해 보세요.",
            },
            ensure_ascii=False,
        )

    async with sm() as session:
        res_dry = await run_ai_curation_cycle(
            session,
            now_kst=datetime(2026, 12, 28, 11, 0, tzinfo=KST),
            portal_client=fake_client,
            llm_fn=fake_llm,
            rag_fn=None,
            dry_run=True,
            force=True,
        )
        assert res_dry["status"] == "ok"
        assert res_dry["dry_run"] is True
        assert "12월 30일" in res_dry["content"]
        cnt = (await session.execute(select(func.count(CommunityBotLog.id)))).scalar_one()
        assert cnt == 0

    await engine.dispose()


@pytest.mark.asyncio
async def test_daily_slots_cache_separates_by_policy_params():
    clear_daily_slots_cache()
    day = datetime(2026, 12, 28, 10, 0, tzinfo=KST)
    slots_a = await get_or_create_daily_slots(day, 6, active_start_hour=9, active_end_hour=18)
    slots_b = await get_or_create_daily_slots(day, 12, active_start_hour=9, active_end_hour=18)
    assert len(slots_b) >= len(slots_a)
    for s in slots_a:
        hh = int(s.split(":")[0])
        assert 9 <= hh < 18
