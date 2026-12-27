from __future__ import annotations

import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.community.ai_curator import (
    CuratableEvent,
    OFFICIAL_AI_BOT_CODE,
    _is_narrow_audience,
    build_multi_reference_block,
    build_reference_block,
    collect_curatable_events,
    find_roundup_cluster,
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
            title="2027-1학기 전과 신청 기간 연장 안내",
            category_hint="학사",
            body="기존 12월 26일 마감이 12월 30일 18시로 연장됐습니다. 전교생 대상.",
            writer="학사과",
            date_str="2026-12-27",
            internal_path="/home/notice/2376",
            external_url="https://www.inu.ac.kr/bbs/inu/249/435299/artclView",
        ),
    ]


def test_narrow_audience_blocks_grad_and_single_dept_work_study():
    narrow_grad = _sample_events()[0]
    narrow_dept = CuratableEvent(
        source_type="notice",
        source_id="2374",
        seed_key="ai:notice:2374",
        title="[전기공학과]2026-2(겨울방학) 국가근로장학생 모집 안내",
        category_hint="장학금",
        body="모집인원 1명",
        writer="전기공학과",
        date_str="2026-12-24",
        internal_path="/home/notice/2374",
    )
    wide = CuratableEvent(
        source_type="notice",
        source_id="2373",
        seed_key="ai:notice:2373",
        title="[교외장학] 2027년 우양재단 신규장학생 모집 안내",
        category_hint="장학금",
        body="교외장학금 신규 선발",
        writer="학생지원과",
        date_str="2026-12-24",
        internal_path="/home/notice/2373",
    )
    assert _is_narrow_audience(narrow_grad) is True
    assert _is_narrow_audience(narrow_dept) is True
    assert _is_narrow_audience(wide) is False


def test_roundup_excludes_result_notices_and_preserves_long_ref_titles():
    events = [
        CuratableEvent(
            "notice",
            "2371",
            "ai:notice:2371",
            "[교외장학] 2027년 인천대학교 장학재단 선발 결과 안내",
            "장학금",
            "선발 결과 발표",
            "학생지원과",
            "2026-12-24",
            "/home/notice/2371",
        ),
        CuratableEvent(
            "notice",
            "2372",
            "ai:notice:2372",
            "[교외장학] 2027년 A재단 신규장학생 모집 안내",
            "장학금",
            "신규 선발",
            "학생지원과",
            "2026-12-24",
            "/home/notice/2372",
        ),
        CuratableEvent(
            "notice",
            "2373",
            "ai:notice:2373",
            "[교외장학] 2027년 우양재단 신규장학생 및 교육봉사자 통합 모집 안내",
            "장학금",
            "신규 선발",
            "학생지원과",
            "2026-12-24",
            "/home/notice/2373",
        ),
    ]
    cluster = find_roundup_cluster(events)
    assert cluster is not None
    _theme, _cat, _rag, items = cluster
    ids = [ev.source_id for ev in items]
    assert "2371" not in ids
    assert ids == ["2372", "2373"]

    block = build_multi_reference_block(items)
    assert "2027년 우양재단 신규장학생 및 교육봉사자 통합 모집 안내: /home/notice/2373" in block
    assert "[교외장학]" not in block

    multi_tag = [
        CuratableEvent(
            "notice",
            "2370",
            "ai:notice:2370",
            "[교외장학][인천공항공사 주최-사단법인점프 주관] 인천공항 가치점프 7기 대학생 교육봉사자 모집 홍보",
            "장학금",
            "교육봉사 모집",
            "학생지원과",
            "2026-12-24",
            "/home/notice/2370",
        ),
    ]
    multi_block = build_multi_reference_block(multi_tag)
    assert "- 인천공항 가치점프 7기 대학생 교육봉사자 모집 홍보: /home/notice/2370" in multi_block
    assert "[교외장학]" not in multi_block
    assert "[인천공항공사" not in multi_block


@pytest.mark.asyncio
async def test_collect_curatable_events_skips_already_started_schedules(monkeypatch):
    async def fake_notices(**_kwargs):
        return []

    async def fake_council(**_kwargs):
        return []

    async def fake_schedules(_now, days_ahead=5):
        return [
            {"title": "동계 계절학기", "start": "2026-12-22", "end": "2027-01-15"},
            {"title": "전과 신청 시작", "start": "2026-12-28", "end": "2026-12-30"},
            {"title": "새해 학사 일정", "start": "2026-12-31", "end": "2027-01-02"},
        ]

    monkeypatch.setattr("app.community.ai_curator.get_recent_portal_notices", fake_notices)
    monkeypatch.setattr("app.community.ai_curator.get_recent_council_notice_items", fake_council)
    monkeypatch.setattr("app.community.ai_curator.get_upcoming_campus_schedules", fake_schedules)

    events = await collect_curatable_events(datetime(2026, 12, 28, 10, 0, tzinfo=KST))
    titles = [ev.title for ev in events]
    assert "동계 계절학기" not in titles
    assert titles == ["전과 신청 시작", "새해 학사 일정"]
    assert "시작일: 2026-12-28" in events[0].body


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
async def test_ai_curator_creates_roundup_and_blocks_all_included_keys(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    scholarship_events = [
        CuratableEvent("notice", "2373", "ai:notice:2373", "[교외장학] 2027년 우양재단 신규장학생 모집", "장학금", "신규 선발", "학생지원과", "2026-12-24", "/home/notice/2373"),
        CuratableEvent("notice", "2369", "ai:notice:2369", "[교외장학] 2027년도 유한재단 신규장학생 선발", "장학금", "등록금 지원", "학생지원과", "2026-12-24", "/home/notice/2369"),
        CuratableEvent("notice", "2370", "ai:notice:2370", "[교외장학] 인천공항 가치점프 7기 교육봉사자 모집", "장학금", "교육봉사 모집", "학생지원과", "2026-12-24", "/home/notice/2370"),
    ]

    assert find_roundup_cluster(scholarship_events) is not None

    async def fake_collect(_now):
        return scholarship_events

    monkeypatch.setattr("app.community.ai_curator.collect_curatable_events", fake_collect)

    fake_client = AsyncMock()
    fake_client.get_feature_flags.return_value = {"aiPostEnabled": True}
    fake_client.create_post.return_value = 888

    rag_calls = []

    async def fake_rag(q):
        rag_calls.append(q)
        return "교외장학금은 중복 수혜 여부를 사전 확인해야 함"

    async def fake_llm(sys_prompt, usr_prompt, _temp):
        assert "묶음 정리 글" in sys_prompt
        assert "중복 수혜 여부" in usr_prompt
        return json.dumps(
            {
                "category": "정보게시판",
                "title": "[장학 모음] 교외장학·교육봉사 3건 비교",
                "content": "겨울방학에 지원 가능한 교외장학·교육봉사 공지 3건을 한눈에 정리했어요.\n\n1) 우양재단 신규장학생\n· 핵심: 교외장학 신규 선발\n2) 유한재단 신규장학생\n· 핵심: 등록금 지원 후보자 선발\n3) 인천공항 가치점프 7기\n· 핵심: 교육봉사자 모집\n\n· 공통 체크: 중복 수혜 제한 여부를 지원 전 확인해 보세요.\n\n세부 자격과 제출 서류는 아래 참고 자료에서 각 공지를 바로 열어 확인해 보세요.",
            },
            ensure_ascii=False,
        )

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
        assert res["decision"] == "ROUNDUP"
        assert res["theme"] == "장학/근로"
        assert len(rag_calls) == 1
        content = fake_client.create_post.call_args.kwargs["content"]
        assert "/home/notice/2373" in content
        assert "/home/notice/2369" in content
        assert "/home/notice/2370" in content

        # 3건 모두 영구 기록되어 다음 사이클은 skipped_no_new_events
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
async def test_single_post_auto_triggers_rag_and_skips_narrow(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def fake_collect(_now):
        return _sample_events()

    monkeypatch.setattr("app.community.ai_curator.collect_curatable_events", fake_collect)
    fake_client = AsyncMock()
    fake_client.get_feature_flags.return_value = {"aiPostEnabled": True}
    fake_client.create_post.return_value = 901

    rag_calls = []

    async def fake_rag(q):
        rag_calls.append(q)
        return "2개 학기 이상 이수 및 평점 기준 충족 필요"

    async def fake_llm(sys_prompt, usr_prompt, _temp):
        if "채점" in sys_prompt:
            assert "학·석사" not in usr_prompt
            return json.dumps(
                {"target_scope": 28, "urgency": 28, "student_benefit": 22, "novelty": 14, "category": "정보게시판", "reason": "전교생 전과 연장", "rag_query": ""},
                ensure_ascii=False,
            )
        assert "2개 학기 이상 이수" in usr_prompt
        return json.dumps(
            {
                "category": "정보게시판",
                "title": "[일정 변경] 전과 신청 기간 12/30 연장",
                "content": "2027-1학기 전과 신청 마감이 12월 26일에서 12월 30일 18시로 연장됐어요.\n\n· 대상: 전교생\n· 규정 체크: 2개 학기 이상 이수 및 평점 기준 충족이 필요해요.\n\n세부 기준과 서류는 아래 참고 자료에서 확인해 보세요.",
            },
            ensure_ascii=False,
        )

    now = datetime(2026, 12, 28, 11, 0, tzinfo=KST)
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
        assert res["score"] == 92
        assert len(rag_calls) == 1
        assert "전과" in rag_calls[0]

    await engine.dispose()


def test_roundup_classifies_freshman_theme_to_freshman_board():
    events = [
        CuratableEvent(
            source_type="notice",
            source_id="3001",
            seed_key="ai:notice:3001",
            title="2027학년도 신입생 수강신청 안내",
            category_hint="학사",
            body="신입생 수강신청 일정 안내",
            writer="학사과",
            date_str="2027-02-10",
            internal_path="/home/notice/3001",
        ),
        CuratableEvent(
            source_type="notice",
            source_id="3002",
            seed_key="ai:notice:3002",
            title="2027학년도 신입생 오리엔테이션 모집 안내",
            category_hint="일반",
            body="신입생 오리엔테이션 참가 신청 안내",
            writer="학생지원과",
            date_str="2027-02-11",
            internal_path="/home/notice/3002",
        ),
        CuratableEvent(
            source_type="notice",
            source_id="3003",
            seed_key="ai:notice:3003",
            title="2027학년도 대학원생 신입생 오리엔테이션 안내",
            category_hint="일반",
            body="대학원 신입생 오리엔테이션",
            writer="대학원",
            date_str="2027-02-11",
            internal_path="/home/notice/3003",
        ),
    ]
    cluster = find_roundup_cluster(events)
    assert cluster is not None
    theme, board_cat, _rag, items = cluster
    assert theme == "새내기/신입생"
    assert board_cat == "새내기게시판"
    assert [ev.source_id for ev in items] == ["3001", "3002"]

    english_ot_events = [
        CuratableEvent(
            source_type="notice",
            source_id="4001",
            seed_key="ai:notice:4001",
            title="notice board photo upload guide",
            category_hint="일반",
            body="photo upload notice",
            writer="정보전산원",
            date_str="2027-02-12",
            internal_path="/home/notice/4001",
        ),
        CuratableEvent(
            source_type="notice",
            source_id="4002",
            seed_key="ai:notice:4002",
            title="total system notice update",
            category_hint="일반",
            body="total update",
            writer="정보전산원",
            date_str="2027-02-12",
            internal_path="/home/notice/4002",
        ),
    ]
    assert find_roundup_cluster(english_ot_events) is None
