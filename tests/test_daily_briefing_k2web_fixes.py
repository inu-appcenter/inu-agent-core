"""데일리 브리핑 파이프라인 일원화 및 K2Web 교차 호스트 중복·스코핑 회귀 테스트."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.crawler.extractor import clean_notice_title, discover_k2web_rss_urls, extract_page
from app.crawler.k2web_registry import (
    is_grad_or_ipsi_url,
    is_k2web_slug_owned_by_host,
    resolve_k2web_department,
)
from app.crawler.rss_lane import normalize_rss_url
from app.crawler.url_utils import canonicalize_url, match_site
from app.db.base import close_db, get_sessionmaker, init_db
from app.db.crawl_models import CrawlFrontier, CrawlRssFeed, CrawlSite
from app.db.models import AgentMemory, AgentMessage, AgentOpenLoop, AgentProfile, AgentUser, NoticeStructuredCache
from app.proactive import service as proactive_service
from app.proactive.composer import compose_morning_briefing, evaluate_delivery_match
from app.proactive.crawler_bridge import is_proactive_candidate
from app.proactive.notice_extractor import RawNotice, compute_notice_key, extract_and_cache_notice
from app.proactive.nudge_guard import KST
from scripts.cleanup_k2web_duplicates import cleanup_k2web_data


def test_k2web_canonical_host_rewrite_and_ownership():
    # 교차 호스트 URL은 표준 소유 호스트로 재작성된다.
    assert (
        canonicalize_url("https://eduethics.inu.ac.kr/bbs/trade/334/434920/artclView.do")
        == "https://trade.inu.ac.kr/bbs/trade/334/434920/artclView.do"
    )
    assert (
        canonicalize_url("https://politics.inu.ac.kr/bbs/global/1412/435161/artclView.do")
        == "https://www.inu.ac.kr/bbs/global/1412/435161/artclView.do"
    )
    assert (
        canonicalize_url("https://chem.inu.ac.kr/inu/index.do")
        == "https://www.inu.ac.kr/inu/index.do"
    )

    # 호스트명과 K2Web 슬러그가 다른 학과는 정상 소유로 인정한다.
    assert is_k2web_slug_owned_by_host("isis", "cse.inu.ac.kr") is True
    assert is_k2web_slug_owned_by_host("shinbang", "newdays.inu.ac.kr") is True
    assert is_k2web_slug_owned_by_host("edumath", "mathedu.inu.ac.kr") is True
    assert is_k2web_slug_owned_by_host("electron", "ee.inu.ac.kr") is True
    assert is_k2web_slug_owned_by_host("gradpadm", "eduethics.inu.ac.kr") is False

    # 학과·대학원 역매핑
    assert resolve_k2web_department("https://cse.inu.ac.kr/bbs/isis/412/1/artclView.do") == "컴퓨터공학부"
    assert resolve_k2web_department("https://cls.inu.ac.kr/bbs/cls/319/434687/artclView.do") == "문헌정보학과"
    assert is_grad_or_ipsi_url("https://grad.inu.ac.kr/bbs/grad/1348/435149/artclView.do") == "grad"
    assert is_grad_or_ipsi_url("https://eduethics.inu.ac.kr/bbs/gradpadm/10/20/artclView.do") == "grad"
    assert is_grad_or_ipsi_url("https://www.inu.ac.kr/ipsi/main.do") == "ipsi"


def test_match_site_and_rss_block_foreign_k2web_slugs():
    sites = [
        CrawlSite(
            site_id="dept_eduethics",
            site_name="윤리교육과",
            host="eduethics.inu.ac.kr",
            path_prefix="",
            seed_url="https://eduethics.inu.ac.kr/",
            category="dept",
            enabled=True,
        ),
        CrawlSite(
            site_id="dept_trade",
            site_name="Global Trade & Service 학부",
            host="trade.inu.ac.kr",
            path_prefix="",
            seed_url="https://trade.inu.ac.kr/",
            category="dept",
            enabled=True,
        ),
    ]
    assert match_site("https://eduethics.inu.ac.kr/bbs/gradpadm/123/456/artclView.do", sites) is None
    assert match_site("https://eduethics.inu.ac.kr/bbs/trade/334/434920/artclView.do", sites) is None
    assert match_site("https://trade.inu.ac.kr/bbs/trade/334/434920/artclView.do", sites).site_id == "dept_trade"

    html = """
    <a href="/bbs/eduethics/100/artclList.do">윤리교육과 공지</a>
    <a href="/bbs/gradpadm/200/artclList.do">행정대학원 공지</a>
    <a href="/bbs/trade/334/artclList.do">무역학부 공지</a>
    """
    rss_urls = discover_k2web_rss_urls(html, "https://eduethics.inu.ac.kr/")
    assert rss_urls == ["https://eduethics.inu.ac.kr/bbs/eduethics/100/rssList.do?row=100"]
    assert normalize_rss_url("https://eduethics.inu.ac.kr/bbs/trade/334/rssList.do?row=50") == (
        "https://trade.inu.ac.kr/bbs/trade/334/rssList.do?row=30"
    )


def test_gnuboard_list_filtering_and_title_cleaning():
    list_url = "https://sports.inu.ac.kr:53034/bbs/board.php?bo_table=sub5_1&page=3&sod=asc&sop=and&sst=wr_hit"
    detail_url = "https://sports.inu.ac.kr:53034/bbs/board.php?bo_table=sub5_1&wr_id=123&page=3"

    assert canonicalize_url(list_url) == "https://sports.inu.ac.kr:53034/bbs/board.php?bo_table=sub5_1&page=3"
    assert canonicalize_url(detail_url) == "https://sports.inu.ac.kr:53034/bbs/board.php?bo_table=sub5_1&wr_id=123"
    assert is_proactive_candidate(list_url, "스포츠과학부 공지", None) is False
    assert is_proactive_candidate(detail_url, "공지사항 3 페이지 | 인천대학교 스포츠과학부", None) is False
    assert is_proactive_candidate(detail_url, "2027학년도 스포츠과학부 신청 안내", None) is True

    raw_title = "[학사]\n \n \n [학사]\n  2027-1학기 조기졸업 희망자 신청 안내"
    assert clean_notice_title(raw_title) == "[학사] 2027-1학기 조기졸업 희망자 신청 안내"

    html = "<html><head><title>게시글</title></head><body><h1 class='view-title'>[학사]\n\n\n2027-1학기 조기졸업 안내</h1></body></html>"
    extracted = extract_page(html, "https://cls.inu.ac.kr/bbs/cls/319/434687/artclView.do")
    assert "\n" not in extracted.title
    assert extracted.title == "[학사] 2027-1학기 조기졸업 안내"


def test_notice_key_dedup_across_hosts_and_department_preservation(monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", "sqlite+aiosqlite:///:memory:")

    k1 = compute_notice_key("https://eduethics.inu.ac.kr/bbs/trade/334/434920/artclView.do", "RISE 안내")
    k2 = compute_notice_key("https://grad.inu.ac.kr/bbs/trade/334/434920/artclView.do", "RISE 안내")
    k3 = compute_notice_key("https://trade.inu.ac.kr/bbs/trade/334/434920/artclView.do", "RISE 안내")
    assert k1 == k2 == k3

    async def empty_depts_llm(_prompt: str) -> str:
        return json.dumps(
            {
                "category": "ACADEMIC",
                "targetDepartments": [],
                "targetGrades": [],
                "urgency": "MEDIUM",
                "actionable": True,
                "summary": "조기졸업 안내",
            },
            ensure_ascii=False,
        )

    async def _run():
        await close_db()
        await init_db()
        try:
            sm = get_sessionmaker()
            assert sm is not None
            async with sm() as session:
                notice, _hit = await extract_and_cache_notice(
                    session,
                    RawNotice(
                        title="[학사]\n \n \n 2027-1학기 조기졸업 희망자 신청 안내",
                        url="https://cls.inu.ac.kr/bbs/cls/319/434687/artclView.do",
                        body="문헌정보학과 학생 대상",
                        source="dept",
                        department="문헌정보학과",
                    ),
                    llm_fn=empty_depts_llm,
                )
                assert "\n" not in notice.title
                assert notice.title == "[학사] 2027-1학기 조기졸업 희망자 신청 안내"
                assert notice.target_departments == ["문헌정보학과"]

                now = datetime(2026, 12, 28, 8, 0, tzinfo=KST)
                cse_student = AgentProfile(
                    user_id="cse-1",
                    proactive_opt_in=True,
                    department="컴퓨터공학부",
                    admission_year=2023,
                    interest_tags=["학사", "장학"],
                )
                assert evaluate_delivery_match(notice, cse_student, now).tier == "ignore"

                grad_notice = NoticeStructuredCache(
                    notice_key="grad-1",
                    source="grad",
                    title="2027학년도 1학기 대학원 재입학 신청 안내",
                    url="https://grad.inu.ac.kr/bbs/grad/1348/435149/artclView.do",
                    category="ACADEMIC",
                    target_departments=[],
                    target_grades=[],
                    urgency="MEDIUM",
                    actionable=True,
                    summary="대학원 재입학",
                )
                assert evaluate_delivery_match(grad_notice, cse_student, now).tier == "ignore"
                assert evaluate_delivery_match(grad_notice, cse_student, now, memory_hint="일반대학원 진학 준비").tier == "immediate"
        finally:
            await close_db()

    asyncio.run(_run())


def test_compose_briefing_dedups_and_removes_memory_footer_and_unifies_runner(monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setattr(settings, "INU_PORTAL_SERVER_URL", "")
    now = datetime(2026, 12, 28, 8, 0, tzinfo=KST)
    profile = AgentProfile(
        user_id="u-brief",
        proactive_opt_in=True,
        briefing_enabled=True,
        briefing_time="08:00",
        department="컴퓨터공학부",
        interest_tags=["장학", "학사"],
    )
    loops = [
        AgentOpenLoop(user_id="u-brief", source_key="a", title="2027-1학기 RISE 교과목 신청 안내", deadline_at=now + timedelta(days=2)),
        AgentOpenLoop(user_id="u-brief", source_key="b", title="2027-1학기 RISE 교과목 신청 안내", deadline_at=now + timedelta(days=2)),
        AgentOpenLoop(user_id="u-brief", source_key="c", title="2027-1학기 RISE 교과목 신청 안내", deadline_at=now + timedelta(days=2)),
    ]
    notices = [
        NoticeStructuredCache(
            notice_key="n1",
            source="inu_main",
            title="[학사]\n \n 2026-2학기 기말강의평가 안내",
            category="ACADEMIC",
            url="https://www.inu.ac.kr/bbs/inu/1/1/artclView.do",
            summary="기말강의평가 실시 안내",
        ),
        NoticeStructuredCache(
            notice_key="n2",
            source="inu_main",
            title="[안내] 2026-2학기 기말강의평가 안내",
            category="ACADEMIC",
            url="https://www.inu.ac.kr/bbs/inu/1/2/artclView.do",
            summary="중복 안내",
        ),
    ]

    composed = compose_morning_briefing(
        profile, notices, [], "2°C · 맑음", now, memories=["취업 관련 공지에 관심이 많음"], open_loops=loops
    )
    assert composed is not None
    assert composed.body.count("RISE 교과목 신청 안내") == 1
    assert "[학사] [학사]" not in composed.body
    assert "[학사] [안내]" not in composed.body
    assert "참고 메모:" not in composed.body

    async def fake_briefing_llm(_sys: str, user_prompt: str) -> str:
        assert "2°C · 맑음" in user_prompt
        assert "제육덮밥" in user_prompt
        return json.dumps(
            {
                "body": "오늘 송도는 맑고 학생식당 중식은 제육덮밥이에요. RISE 신청 마감이 이틀 남았으니 확인해 주세요.",
                "actions": [{"type": "PROMPT", "label": "RISE 확인", "prompt": "RISE 신청 안내 보여줘"}],
            },
            ensure_ascii=False,
        )

    async def _run():
        await close_db()
        await init_db()
        try:
            sm = get_sessionmaker()
            assert sm is not None
            async with sm() as session:
                u = AgentUser(identity_hash="hash-brief-unify", status="ACTIVE")
                session.add(u)
                await session.flush()
                session.add(
                    AgentProfile(
                        user_id=u.id,
                        proactive_opt_in=True,
                        briefing_enabled=True,
                        briefing_time="08:00",
                        department="컴퓨터공학부",
                        interest_tags=["학사"],
                    )
                )
                session.add(AgentMemory(user_id=u.id, fact_text="취업 관련 공지에 관심이 많음", source="AUTO_CHAT"))
                session.add_all([
                    AgentOpenLoop(user_id=u.id, source_key="l1", title="2027-1학기 RISE 교과목 신청 안내", deadline_at=now + timedelta(days=2), status="OPEN"),
                    AgentOpenLoop(user_id=u.id, source_key="l2", title="2027-1학기 RISE 교과목 신청 안내", deadline_at=now + timedelta(days=2), status="OPEN"),
                ])
                await session.commit()

                res = await proactive_service.run_briefings_for_time(
                    session,
                    now_kst=now,
                    weather="2°C · 맑음",
                    cafeteria="제육덮밥",
                    adapters={},
                    llm_fn=fake_briefing_llm,
                )
                assert res["sent"] == 1

                msg = (await session.execute(select(AgentMessage).where(AgentMessage.user_id == u.id))).scalar_one()
                assert "제육덮밥" in msg.content
                assert "참고 메모:" not in msg.content
                assert any(c.get("card_type") == "METRIC_CARD" for c in (msg.cards_json or []))
        finally:
            await close_db()

    asyncio.run(_run())


def test_cleanup_k2web_duplicates_script(monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", "sqlite+aiosqlite:///:memory:")

    async def _run():
        await close_db()
        await init_db()
        try:
            sm = get_sessionmaker()
            assert sm is not None
            async with sm() as session:
                session.add(
                    CrawlSite(
                        site_id="dept_eduethics",
                        site_name="윤리교육과",
                        host="eduethics.inu.ac.kr",
                        path_prefix="",
                        seed_url="https://eduethics.inu.ac.kr/",
                        category="dept",
                        enabled=True,
                    )
                )
                await session.flush()
                session.add_all([
                    CrawlRssFeed(
                        feed_url_hash="r_good",
                        feed_url="https://eduethics.inu.ac.kr/bbs/eduethics/1/rssList.do?row=30",
                        site_id="dept_eduethics",
                    ),
                    CrawlRssFeed(
                        feed_url_hash="r_bad",
                        feed_url="https://eduethics.inu.ac.kr/bbs/gradpadm/2/rssList.do?row=30",
                        site_id="dept_eduethics",
                    ),
                ])
                session.add_all([
                    CrawlFrontier(
                        url_hash="f_good",
                        canonical_url="https://eduethics.inu.ac.kr/bbs/eduethics/1/10/artclView.do",
                        site_id="dept_eduethics",
                        host="eduethics.inu.ac.kr",
                    ),
                    CrawlFrontier(
                        url_hash="f_cross",
                        canonical_url="https://eduethics.inu.ac.kr/bbs/trade/334/434920/artclView.do",
                        site_id="dept_eduethics",
                        host="eduethics.inu.ac.kr",
                    ),
                    CrawlFrontier(
                        url_hash="f_gnu",
                        canonical_url="https://sports.inu.ac.kr:53034/bbs/board.php?bo_table=sub5_1&page=2&sst=wr_hit",
                        site_id="dept_eduethics",
                        host="sports.inu.ac.kr:53034",
                    ),
                ])
                session.add_all([
                    NoticeStructuredCache(
                        notice_key="n_gnu",
                        source="dept",
                        title="공지사항 2 페이지 | 인천대학교 스포츠과학부",
                        url="https://sports.inu.ac.kr:53034/bbs/board.php?bo_table=sub5_1&page=2",
                        category="GENERAL",
                    ),
                    NoticeStructuredCache(
                        notice_key="n_cross",
                        source="dept",
                        title="[학사]\n \n RISE 안내",
                        url="https://eduethics.inu.ac.kr/bbs/trade/334/434920/artclView.do",
                        category="ACADEMIC",
                        target_departments=[],
                    ),
                    NoticeStructuredCache(
                        notice_key="n_owner",
                        source="dept",
                        title="[학사]\n \n RISE 안내",
                        url="https://trade.inu.ac.kr/bbs/trade/334/434920/artclView.do",
                        category="ACADEMIC",
                        target_departments=[],
                    ),
                    NoticeStructuredCache(
                        notice_key="n_grad",
                        source="dept",
                        title="[학사] 대학원 재입학",
                        url="https://grad.inu.ac.kr/bbs/grad/1348/435149/artclView.do",
                        category="ACADEMIC",
                        target_departments=[],
                    ),
                ])
                u = AgentUser(identity_hash="hash-clean-1", status="ACTIVE")
                session.add(u)
                await session.flush()
                session.add_all([
                    AgentOpenLoop(
                        user_id=u.id,
                        source_key="s1",
                        title="[학사]\nRISE 안내",
                        source_url="https://eduethics.inu.ac.kr/bbs/trade/334/434920/artclView.do",
                        status="OPEN",
                    ),
                    AgentOpenLoop(
                        user_id=u.id,
                        source_key="s2",
                        title="RISE 안내",
                        source_url="https://trade.inu.ac.kr/bbs/trade/334/434920/artclView.do",
                        status="OPEN",
                    ),
                ])
                await session.commit()

                stats = await cleanup_k2web_data(session, apply=True)
                assert stats["rss_deleted"] == 1
                assert stats["frontier_deleted_cross_host"] == 1
                assert stats["frontier_deleted_gnuboard_list"] == 1
                assert stats["notices_deleted_noise"] == 1
                assert stats["notices_deleted_dup"] == 1
                assert stats["open_loops_deleted_dup"] == 1

                owner = await session.get(NoticeStructuredCache, "n_owner")
                assert owner is not None
                assert owner.title == "[학사] RISE 안내"
                assert owner.target_departments == ["Global Trade & Service 학부"]

                grad = await session.get(NoticeStructuredCache, "n_grad")
                assert grad is not None
                assert grad.source == "grad"

                loops_left = (await session.execute(select(AgentOpenLoop).where(AgentOpenLoop.user_id == u.id))).scalars().all()
                assert len(loops_left) == 1
                assert "trade.inu.ac.kr" in (loops_left[0].source_url or "")
        finally:
            await close_db()

    asyncio.run(_run())
