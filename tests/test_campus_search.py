"""하이브리드 검색(search_campus_web) 및 운영자 내부 크롤러 API 테스트."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.agent.campus_search import SEARCH_CAMPUS_WEB, campus_search_enabled, search_campus_web
from app.agent.output_guard import sanitize_user_facing_text
from app.api.internal.crawler import router as crawler_router
from app.core.config import settings
from app.crawler.embedder import CrawlerEmbedder, MockCrawlerEmbedder
from app.crawler.search import hybrid_search
from app.db.base import Base, get_db_session
from app.db.crawl_models import CrawlChunk, CrawlFrontier, CrawlPage, CrawlSite


class _FailingEmbedder(CrawlerEmbedder):
    def __init__(self) -> None:
        pass

    async def embed(self, texts):
        raise RuntimeError("AI server down")


async def _seed_search_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessionmaker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    embedder = MockCrawlerEmbedder()
    now = datetime.now(timezone.utc)

    async with sessionmaker() as s:
        s.add_all([
            CrawlSite(
                site_id="dept_cse",
                site_name="컴퓨터공학부",
                host="cse.inu.ac.kr",
                path_prefix="",
                seed_url="https://cse.inu.ac.kr/",
                category="dept",
                enabled=True,
                approved=True,
            ),
            CrawlSite(
                site_id="family_dorm",
                site_name="생활원(기숙사)",
                host="www.inu.ac.kr",
                path_prefix="/sites/dorm",
                seed_url="https://www.inu.ac.kr/sites/dorm/index.do",
                category="family",
                enabled=True,
                approved=True,
            ),
            CrawlSite(
                site_id="disc_pending",
                site_name="pending.inu.ac.kr",
                host="pending.inu.ac.kr",
                path_prefix="",
                seed_url="https://pending.inu.ac.kr/",
                category="discovered",
                enabled=False,
                approved=False,
            ),
        ])
        s.add_all([
            CrawlFrontier(
                url_hash="h1", canonical_url="https://cse.inu.ac.kr/grad", site_id="dept_cse",
                host="cse.inu.ac.kr", status="fetched", next_crawl_at=now + timedelta(days=2),
            ),
            CrawlFrontier(
                url_hash="h2", canonical_url="https://www.inu.ac.kr/sites/dorm/parcel", site_id="family_dorm",
                host="www.inu.ac.kr", status="fetched", next_crawl_at=now + timedelta(days=2),
            ),
        ])
        await s.flush()

        p1 = CrawlPage(
            url_hash="h1", site_id="dept_cse", canonical_url="https://cse.inu.ac.kr/grad",
            host="cse.inu.ac.kr", title="컴퓨터공학부 졸업요건 안내",
            body_text="최소 130학점 이수, 캡스톤디자인 필수.", content_hash="c1",
            published_at=now - timedelta(days=10),
        )
        p2 = CrawlPage(
            url_hash="h2", site_id="family_dorm", canonical_url="https://www.inu.ac.kr/sites/dorm/parcel",
            host="www.inu.ac.kr", title="생활원 택배실 운영 안내",
            body_text="평일 오전 9시부터 오후 6시까지 제1기숙사 택배실 운영.", content_hash="c2",
            published_at=now - timedelta(days=30),
        )
        s.add_all([p1, p2])
        await s.flush()

        t1 = "[컴퓨터공학부] 컴퓨터공학부 졸업요건 안내\n최소 130학점 이수, 캡스톤디자인 필수."
        t2 = "[생활원(기숙사)] 생활원 택배실 운영 안내\n평일 오전 9시부터 오후 6시까지 제1기숙사 택배실 운영."
        vecs = await embedder.embed([t1, t2])
        s.add_all([
            CrawlChunk(page_id=p1.id, chunk_index=0, chunk_text=t1, embedding=vecs[0]),
            CrawlChunk(page_id=p2.id, chunk_index=0, chunk_text=t2, embedding=vecs[1]),
        ])
        await s.commit()

    return engine, sessionmaker, embedder


@pytest.mark.asyncio
async def test_hybrid_search_rrf_and_site_hint_and_fallback():
    engine, sessionmaker, embedder = await _seed_search_db()
    async with sessionmaker() as s:
        res = await hybrid_search(s, ["컴공 졸업요건"], site_hint="컴공", limit=5, embedder=embedder)
        assert res["degraded_keyword_only"] is False
        assert res["count"] >= 1
        assert res["results"][0]["site_id"] == "dept_cse"

        # AI 서버 임베딩 실패 시 키워드 검색으로 자동 폴백
        fb = await hybrid_search(s, ["택배실 운영"], limit=5, embedder=_FailingEmbedder())
        assert fb["degraded_keyword_only"] is True
        assert fb["count"] >= 1
        assert fb["results"][0]["site_id"] == "family_dorm"

    await engine.dispose()


def test_campus_search_flag_and_output_guard(monkeypatch):
    monkeypatch.setattr(settings, "CAMPUS_SEARCH_ENABLED", False)
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    assert campus_search_enabled() is False

    monkeypatch.setattr(settings, "CAMPUS_SEARCH_ENABLED", True)
    monkeypatch.setattr(settings, "DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    assert campus_search_enabled() is True

    cleaned = sanitize_user_facing_text("<thought>내부 생각</thought>검색 결과입니다.")
    assert "<thought>" not in cleaned
    assert "검색 결과입니다." in cleaned


@pytest.mark.asyncio
async def test_search_campus_web_wrapper_returns_json(monkeypatch):
    engine, sessionmaker, embedder = await _seed_search_db()
    monkeypatch.setattr("app.agent.campus_search.get_sessionmaker", lambda: sessionmaker)
    raw = await search_campus_web({"queries": ["졸업요건"], "site_hint": "컴퓨터공학부"}, embedder=embedder)
    parsed = json.loads(raw)
    assert parsed["count"] >= 1
    assert parsed["results"][0]["url"] == "https://cse.inu.ac.kr/grad"
    assert "browser_open" in parsed["hint"]
    await engine.dispose()


@pytest.mark.asyncio
async def test_internal_crawler_admin_api(monkeypatch):
    engine, sessionmaker, _ = await _seed_search_db()
    monkeypatch.setattr(settings, "AGENT_ADMIN_API_KEY", "test-admin-secret")

    app = FastAPI()
    app.include_router(crawler_router)

    async def _override_session():
        async with sessionmaker() as s:
            yield s

    app.dependency_overrides[get_db_session] = _override_session
    client = TestClient(app)

    # 인증 누락 → 401
    assert client.get("/internal/crawler/stats").status_code == 401

    headers = {"X-Admin-Key": "test-admin-secret"}
    stats = client.get("/internal/crawler/stats", headers=headers)
    assert stats.status_code == 200
    body = stats.json()
    assert body["total_sites"] == 3
    assert body["total_pages"] == 2
    assert body["total_chunks"] == 2

    disc = client.get("/internal/crawler/discovered", headers=headers)
    assert disc.status_code == 200
    assert disc.json()["count"] == 1
    assert disc.json()["hosts"][0]["site_id"] == "disc_pending"

    toggled = client.post("/internal/crawler/sites/disc_pending/toggle", json={"enabled": True}, headers=headers)
    assert toggled.status_code == 200
    assert toggled.json()["enabled"] is True
    assert toggled.json()["approved"] is True

    recrawl = client.post("/internal/crawler/sites/dept_cse/recrawl", headers=headers)
    assert recrawl.status_code == 200
    assert recrawl.json()["queued_count"] == 1

    await engine.dispose()


@pytest.mark.asyncio
async def test_public_campus_search_api(monkeypatch):
    from app.api.v1.campus_search import router as public_search_router

    engine, sessionmaker, embedder = await _seed_search_db()
    monkeypatch.setattr("app.crawler.search.default_embedder", lambda: embedder)

    app = FastAPI()
    app.include_router(public_search_router, prefix="/api/v1")

    async def _override_session():
        async with sessionmaker() as s:
            yield s

    app.dependency_overrides[get_db_session] = _override_session
    client = TestClient(app)

    empty = client.get("/api/v1/campus-search?q=")
    assert empty.status_code == 200
    assert empty.json()["count"] == 0

    res = client.get("/api/v1/campus-search?q=졸업요건&site=컴공&limit=5")
    assert res.status_code == 200
    body = res.json()
    assert body["count"] >= 1
    assert body["results"][0]["site_id"] == "dept_cse"
    assert "took_ms" in body

    sites_res = client.get("/api/v1/campus-search/sites")
    assert sites_res.status_code == 200
    site_ids = {s["site_id"] for s in sites_res.json()["sites"]}
    assert {"dept_cse", "family_dorm"}.issubset(site_ids)
    assert "disc_pending" not in site_ids

    await engine.dispose()


def test_synonyms_expand_and_infer_site_hint():
    from app.crawler.synonyms import expand_query, infer_site_hint

    expanded, terms = expand_query("국장 신청")
    assert "국가장학금" in expanded
    assert "국가장학금" in terms

    expanded2, _ = expand_query("1긱 택배")
    assert "생활원" in expanded2
    assert infer_site_hint("1긱 택배") == "생활원"
    assert infer_site_hint("컴공 졸업요건") == "컴퓨터공학부"


def test_snippet_strips_k2web_boilerplate_and_centers_on_match():
    from app.crawler.search import _build_snippet

    raw = (
        "[생활원(기숙사)] 기숙사 안내 | 풀팝업(1 개)\n"
        "본문 바로가기\n"
        "주메뉴 바로가기\n"
        "/WEB-INF/jsp/k2web/com/cop/site/layout.jsp\n"
        + ("일반 안내 문장입니다. " * 10)
        + "제1기숙사 택배실은 평일 오전 9시부터 오후 6시까지 운영합니다."
    )
    snippet = _build_snippet(raw, ["택배실"])
    assert "본문 바로가기" not in snippet
    assert "/WEB-INF/jsp" not in snippet
    assert "풀팝업" not in snippet
    assert "택배실" in snippet


@pytest.mark.asyncio
async def test_hybrid_search_synonyms_and_recency_ranking():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessionmaker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    embedder = MockCrawlerEmbedder()
    now = datetime.now(timezone.utc)

    async with sessionmaker() as s:
        s.add(CrawlSite(site_id="family_dorm", site_name="생활원(기숙사)", host="www.inu.ac.kr", path_prefix="/sites/dorm", seed_url="https://www.inu.ac.kr/sites/dorm/index.do", category="family", enabled=True, approved=True))
        s.add_all([
            CrawlFrontier(url_hash="old1", canonical_url="https://www.inu.ac.kr/bbs/dorm/1521/1/artclView.do", site_id="family_dorm", host="www.inu.ac.kr", status="fetched", next_crawl_at=now),
            CrawlFrontier(url_hash="new1", canonical_url="https://www.inu.ac.kr/bbs/dorm/1521/2/artclView.do", site_id="family_dorm", host="www.inu.ac.kr", status="fetched", next_crawl_at=now),
        ])
        await s.flush()

        p_old = CrawlPage(url_hash="old1", site_id="family_dorm", canonical_url="https://www.inu.ac.kr/bbs/dorm/1521/1/artclView.do", host="www.inu.ac.kr", title="생활원 택배실 운영 안내", body_text="생활원 택배실 운영", content_hash="co", published_at=now - timedelta(days=900))
        p_new = CrawlPage(url_hash="new1", site_id="family_dorm", canonical_url="https://www.inu.ac.kr/bbs/dorm/1521/2/artclView.do", host="www.inu.ac.kr", title="생활원 택배실 운영 안내", body_text="생활원 택배실 운영", content_hash="cn", published_at=now - timedelta(days=15))
        s.add_all([p_old, p_new])
        await s.flush()

        text_body = "[생활원(기숙사)] 생활원 택배실 운영 안내\n생활원 택배실 운영"
        vec = (await embedder.embed([text_body]))[0]
        s.add_all([
            CrawlChunk(page_id=p_old.id, chunk_index=0, chunk_text=text_body, embedding=vec),
            CrawlChunk(page_id=p_new.id, chunk_index=0, chunk_text=text_body, embedding=vec),
        ])
        await s.commit()

    async with sessionmaker() as s:
        res = await hybrid_search(s, ["1긱 택배실"], limit=2, embedder=embedder)
        assert res["count"] == 2
        assert res["results"][0]["url"].endswith("/2/artclView.do")  # 최신 공지 우선
        assert "생활원" in res["highlight_terms"]

    await engine.dispose()


@pytest.mark.asyncio
async def test_hybrid_search_word_boundary_and_zero_results():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessionmaker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    embedder = MockCrawlerEmbedder()
    now = datetime.now(timezone.utc)

    async with sessionmaker() as s:
        s.add(CrawlSite(site_id="dept_cse", site_name="컴퓨터공학부", host="cse.inu.ac.kr", path_prefix="", seed_url="https://cse.inu.ac.kr/", category="dept", enabled=True, approved=True))
        s.add_all([
            CrawlFrontier(url_hash="u1", canonical_url="https://cse.inu.ac.kr/gtep", site_id="dept_cse", host="cse.inu.ac.kr", status="fetched", next_crawl_at=now),
            CrawlFrontier(url_hash="u2", canonical_url="https://cse.inu.ac.kr/welfare", site_id="dept_cse", host="cse.inu.ac.kr", status="fetched", next_crawl_at=now),
        ])
        await s.flush()

        p_gtep = CrawlPage(url_hash="u1", site_id="dept_cse", canonical_url="https://cse.inu.ac.kr/gtep", host="cse.inu.ac.kr", title="제21기 GTEP 사업단 참여학생 모집", body_text="바이오헬스 분야 참여학생을 모집합니다.", content_hash="cg", published_at=now - timedelta(days=2))
        p_wel = CrawlPage(url_hash="u2", site_id="dept_cse", canonical_url="https://cse.inu.ac.kr/welfare", host="cse.inu.ac.kr", title="편의/복지", body_text="복지회관 바비와따 영업시간 안내.", content_hash="cw", published_at=None)
        s.add_all([p_gtep, p_wel])
        await s.flush()

        t_gtep = "[컴퓨터공학부] 제21기 GTEP 사업단 참여학생 모집\n바이오헬스 분야 참여학생을 모집합니다."
        t_wel = "[컴퓨터공학부] 편의/복지\n복지회관 바비와따 영업시간 안내."
        vecs = await embedder.embed([t_gtep, t_wel])
        s.add_all([
            CrawlChunk(page_id=p_gtep.id, chunk_index=0, chunk_text=t_gtep, embedding=vecs[0]),
            CrawlChunk(page_id=p_wel.id, chunk_index=0, chunk_text=t_wel, embedding=vecs[1]),
        ])
        await s.commit()

    async with sessionmaker() as s:
        # '여학생'이 '참여학생'의 부분 문자열로만 걸리는 오매칭은 0건 처리
        r_false = await hybrid_search(s, ["여학생 휴게실"], limit=5, embedder=embedder)
        assert r_false["count"] == 0

        # DB에 없는 질의('쉐푸드')는 벡터 거리 컷오프로 0건 처리
        r_missing = await hybrid_search(s, ["쉐푸드"], limit=5, embedder=embedder)
        assert r_missing["count"] == 0

        # '바비와따'는 날짜 없는 편의/복지 페이지라도 키워드 정확 일치로 1위 반환
        r_exact = await hybrid_search(s, ["바비와따"], limit=5, embedder=embedder)
        assert r_exact["count"] == 1
        assert r_exact["results"][0]["title"] == "편의/복지"

    await engine.dispose()


def test_expand_query_strips_stopwords_and_korean_suffixes():
    from app.crawler.synonyms import expand_query

    _, terms1 = expand_query("휴학하고 싶은데 어떻게 신청해?")
    assert "휴학" in terms1
    assert "신청" in terms1
    assert "어떻게" not in terms1
    assert "싶은데" not in terms1

    _, terms2 = expand_query("컴공 졸업하려면 몇 학점 들어야 해?")
    assert "컴공" in terms2
    assert "컴퓨터공학부" in terms2
    assert "졸업" in terms2
    assert "학점" in terms2
    assert "들어야" not in terms2


@pytest.mark.asyncio
async def test_hybrid_search_two_stage_reranker_and_fallback():
    from app.crawler.reranker import CrawlerReranker, MockCrawlerReranker

    class _FailingReranker(CrawlerReranker):
        def __init__(self) -> None:
            pass

        async def rerank(self, query, documents):
            raise RuntimeError("reranker down")

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessionmaker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    embedder = MockCrawlerEmbedder()
    now = datetime.now(timezone.utc)

    async with sessionmaker() as s:
        s.add(CrawlSite(site_id="dept_cse", site_name="컴퓨터공학부", host="cse.inu.ac.kr", path_prefix="", seed_url="https://cse.inu.ac.kr/", category="dept", enabled=True, approved=True))
        s.add_all([
            CrawlFrontier(url_hash="r1", canonical_url="https://cse.inu.ac.kr/ai", site_id="dept_cse", host="cse.inu.ac.kr", status="fetched", next_crawl_at=now),
            CrawlFrontier(url_hash="r2", canonical_url="https://cse.inu.ac.kr/leave", site_id="dept_cse", host="cse.inu.ac.kr", status="fetched", next_crawl_at=now),
        ])
        await s.flush()

        p_ai = CrawlPage(url_hash="r1", site_id="dept_cse", canonical_url="https://cse.inu.ac.kr/ai", host="cse.inu.ac.kr", title="AI 시대, 우리는 어떻게 공부해야 할까?", body_text="특강 신청 안내", content_hash="ca", published_at=now - timedelta(days=1))
        p_leave = CrawlPage(url_hash="r2", site_id="dept_cse", canonical_url="https://cse.inu.ac.kr/leave", host="cse.inu.ac.kr", title="휴학 및 복학", body_text="일반휴학은 포털에서 온라인으로 신청합니다.", content_hash="cl", published_at=None)
        s.add_all([p_ai, p_leave])
        await s.flush()

        t_ai = "[컴퓨터공학부] AI 시대, 우리는 어떻게 공부해야 할까?\n특강 신청 안내"
        t_leave = "[컴퓨터공학부] 휴학 및 복학\n일반휴학은 포털에서 온라인으로 신청합니다."
        vecs = await embedder.embed([t_ai, t_leave])
        s.add_all([
            CrawlChunk(page_id=p_ai.id, chunk_index=0, chunk_text=t_ai, embedding=vecs[0]),
            CrawlChunk(page_id=p_leave.id, chunk_index=0, chunk_text=t_leave, embedding=vecs[1]),
        ])
        await s.commit()

    good_reranker = MockCrawlerReranker(lambda q, doc: 0.72 if "휴학 및 복학" in doc else 0.001)
    low_reranker = MockCrawlerReranker(lambda q, doc: 0.001)

    async with sessionmaker() as s:
        res = await hybrid_search(
            s, ["휴학하고 싶은데 어떻게 신청해?"], limit=2, embedder=embedder, reranker=good_reranker
        )
        assert res["count"] == 1
        assert res["results"][0]["title"] == "휴학 및 복학"

        # 모든 후보가 최소 점수 미만이면 억지 결과 대신 0건 반환
        res_zero = await hybrid_search(
            s, ["휴학하고 싶은데 어떻게 신청해?"], limit=2, embedder=embedder, reranker=low_reranker
        )
        assert res_zero["count"] == 0

        # 리랭커 장애 시 1차 RRF 결과로 폴백
        res_fb = await hybrid_search(
            s, ["휴학하고 싶은데 어떻게 신청해?"], limit=2, embedder=embedder, reranker=_FailingReranker()
        )
        assert res_fb["count"] >= 1

    await engine.dispose()
