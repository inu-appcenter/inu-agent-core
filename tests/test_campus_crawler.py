"""인천대학교 통합 검색 크롤러 단위·통합 테스트."""
from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.crawler.embedder import MockCrawlerEmbedder
from app.crawler.extractor import chunk_page, discover_k2web_rss_urls, extract_page
from app.crawler.fetcher import FetchResponse
from app.crawler.seeds import build_default_seeds, sync_seeds
from app.crawler.url_utils import (
    canonicalize_url,
    hash_url,
    is_globally_denied,
    match_site,
)
from app.crawler.worker import CrawlerWorker
from app.db.base import Base
from app.db.crawl_models import CrawlChunk, CrawlFrontier, CrawlPage, CrawlSite
from app.tools.campus_web_fetch import validate_inu_url


def test_canonicalize_url_normalizes_tracking_and_double_do():
    url = "HTTPS://www.inu.ac.kr/sites/dorm/index..do;jsessionid=ABC123?utm_source=x&b=2&a=1&layout=unknown#top"
    assert canonicalize_url(url) == "https://www.inu.ac.kr/sites/dorm/index.do?a=1&b=2"
    assert canonicalize_url("javascript:void(0)") is None
    assert canonicalize_url("#section") is None


def test_validate_inu_url_allows_inugbcenter_and_inucoop():
    assert validate_inu_url("https://www.inugbcenter.org/intro")[0] is True
    assert validate_inu_url("https://inugbcenter.org/")[0] is True
    assert validate_inu_url("https://inucoop.com/")[0] is True
    assert validate_inu_url("https://evil.example.com/")[0] is False


def test_is_globally_denied_blocks_login_opac_main_bbs_and_binary():
    assert is_globally_denied("https://portal.inu.ac.kr/enview/") is True
    assert is_globally_denied("https://lms.inu.ac.kr/login.do") is True
    assert is_globally_denied("https://www.inu.ac.kr/bbs/inu/246/1234/artclView.do") is True
    assert is_globally_denied("https://lib.inu.ac.kr/search/tot/result") is True
    assert is_globally_denied("https://cse.inu.ac.kr/files/guide.pdf") is True
    assert is_globally_denied("https://sports.inu.ac.kr/bbs/view_image.php?fn=test.jpg") is True
    assert is_globally_denied("https://cse.inu.ac.kr/bbs/cse/412/download.do?file=1") is True
    assert is_globally_denied("https://www.inu.ac.kr/bbs/inusports/1614/rssList?row=50") is True
    assert is_globally_denied("https://www.inu.ac.kr/bbs/inusports/1614/rssList.do?row=50") is True
    assert is_globally_denied("https://cse.inu.ac.kr/bbs/cse/101/rss.do") is True
    assert is_globally_denied("https://cse.inu.ac.kr/feed/rss.xml") is True
    assert is_globally_denied("https://cse.inu.ac.kr/bbs/cse/101/123/artclView.do") is False

    from app.crawler.rss_lane import normalize_rss_url
    assert normalize_rss_url("https://www.inu.ac.kr/bbs/inusports/1614/rssList.do?row=50") == (
        "https://www.inu.ac.kr/bbs/inusports/1614/rssList.do?row=30"
    )


def test_match_site_uses_longest_path_prefix():
    sites = [
        CrawlSite(site_id="www_root", site_name="본교", host="www.inu.ac.kr", path_prefix="", seed_url="https://www.inu.ac.kr/", enabled=True),
        CrawlSite(site_id="family_dorm", site_name="생활원", host="www.inu.ac.kr", path_prefix="/sites/dorm", seed_url="https://www.inu.ac.kr/sites/dorm/index.do", enabled=True),
        CrawlSite(site_id="family_global", site_name="국제교류과", host="www.inu.ac.kr", path_prefix="/sites/global", seed_url="https://www.inu.ac.kr/sites/global/index.do", enabled=True),
    ]
    assert match_site("https://www.inu.ac.kr/sites/dorm/notice.do", sites).site_id == "family_dorm"
    assert match_site("https://www.inu.ac.kr/sites/global/exchange.do", sites).site_id == "family_global"
    assert match_site("https://www.inu.ac.kr/other/page.do", sites).site_id == "www_root"


def test_build_default_seeds_contains_unique_hosts_and_prefixes():
    seeds = build_default_seeds()
    assert len(seeds) >= 75
    keys = [(s["host"], s["path_prefix"]) for s in seeds]
    assert len(keys) == len(set(keys))
    ids = {s["site_id"] for s in seeds}
    assert {"family_dorm", "family_global", "family_inucoop", "family_inugbcenter", "grad_main", "dept_cse"}.issubset(ids)
    server_blocked = {"family_ctl", "family_intern"}
    for s in seeds:
        assert s["approved"] is True
        if s["site_id"] in server_blocked:
            assert s["enabled"] is False
        else:
            assert s["enabled"] is True


def test_extract_page_and_chunking_and_rss_discovery():
    html = """
    <html>
      <head><title>컴퓨터공학부 졸업요건</title></head>
      <body>
        <nav><a href="/home">메뉴</a></nav>
        <main>
          <h1>2026학년도 졸업요건 안내</h1>
          <p>게시일: 2026-03-10</p>
          <p>컴퓨터공학부 졸업에 필요한 최소 이수학점은 130학점이며, 전공필수 및 캡스톤디자인을 이수해야 합니다.</p>
          <a href="/bbs/cse/412/artclList.do">학과 공지사항</a>
          <a href="/bbs/inu/246/artclList.do">본교 공지사항</a>
          <a href="/files/grad_2026.pdf">졸업요건_2026.pdf</a>
          <a href="https://newsub.inu.ac.kr/info">신규기관</a>
        </main>
      </body>
    </html>
    """
    extracted = extract_page(html, "https://cse.inu.ac.kr/grad")
    assert extracted.title == "컴퓨터공학부 졸업요건"
    assert "130학점" in extracted.body_text
    assert extracted.published_at is not None and extracted.published_at.year == 2026
    assert len(extracted.attachments) == 1
    assert extracted.attachments[0]["name"] == "졸업요건_2026.pdf"
    assert extracted.is_login_wall is False

    rss_urls = discover_k2web_rss_urls(html, "https://cse.inu.ac.kr/grad")
    assert rss_urls == ["https://cse.inu.ac.kr/bbs/cse/412/rssList.do?row=100"]

    chunks = chunk_page(
        "컴퓨터공학부",
        extracted.title,
        extracted.headings,
        extracted.body_text,
        ["졸업 안내"],
        extracted.attachments,
    )
    assert len(chunks) >= 1
    assert "[컴퓨터공학부] 컴퓨터공학부 졸업요건" in chunks[0]
    assert "졸업요건_2026.pdf" in chunks[0]


def test_extract_page_detects_login_wall():
    html = """
    <html><head><title>통합로그인</title></head>
    <body><form><input type="text" name="id"><input type="password" name="pw"></form></body></html>
    """
    assert extract_page(html, "https://job.inu.ac.kr/mypage").is_login_wall is True


def test_extract_page_discovers_onclick_links_and_detects_noise_pages():
    coop_html = """
    <html><head><title>인천대학교소비자생활협동조합</title></head>
    <body>
      <table>
        <td onclick="location.href='/main.php?mkey=1&w=1';">조합소개</td>
        <div onclick="window.location.href='/main.php?mkey=4&w=5'">매장안내</div>
      </table>
    </body></html>
    """
    extracted = extract_page(coop_html, "https://inucoop.com/")
    discovered = {u for u, _ in extracted.links}
    assert "https://inucoop.com/main.php?mkey=1&w=1" in discovered
    assert "https://inucoop.com/main.php?mkey=4&w=5" in discovered
    assert extracted.is_noise_page is False

    admin_noise = "<html><head><title>관리모드 > 알림메세지</title></head><body>권한이 없습니다.</body></html>"
    assert extract_page(admin_noise, "https://econ.inu.ac.kr/admin").is_noise_page is True

    rss_noise = '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>공지</title></channel></rss>'
    assert extract_page(rss_noise, "https://www.inu.ac.kr/bbs/dorm/1521/rssList.do").is_noise_page is True

    rss_title_noise = "<html><head><title>RSS 게시판 2.0 공지</title></head><body>내용</body></html>"
    assert extract_page(rss_title_noise, "https://www.inu.ac.kr/bbs/test/1/rssList").is_noise_page is True


class _FakeFetcher:
    def __init__(self, pages: dict[str, FetchResponse]) -> None:
        self.pages = pages

    async def fetch(self, client, url: str, *, etag=None, last_modified=None, max_bytes=1_000_000):
        resp = self.pages.get(url)
        if resp is None:
            return FetchResponse(404, url, "text/html", None, None, "")
        return resp


@pytest.mark.asyncio
async def test_worker_once_indexes_skips_unchanged_replaces_changed_and_records_discovered():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessionmaker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    cse_url = "https://cse.inu.ac.kr/"
    rss_url = "https://cse.inu.ac.kr/bbs/cse/412/rssList.do?row=100"
    post_url = "https://cse.inu.ac.kr/bbs/cse/412/1001/artclView.do"

    pages = {
        cse_url: FetchResponse(
            200,
            cse_url,
            "text/html",
            "etag-1",
            None,
            """
            <html><head><title>컴퓨터공학부 메인</title></head>
            <body>
              <p>컴퓨터공학부 홈페이지입니다. 2026-03-01</p>
              <a href="/bbs/cse/412/artclList.do">공지</a>
              <a href="https://mystery.inu.ac.kr/">미등록기관</a>
            </body></html>
            """,
        ),
        rss_url: FetchResponse(
            200,
            rss_url,
            "application/xml",
            None,
            None,
            f"""<rss><channel><item><title>졸업요건 변경 안내</title><link>{post_url}</link></item></channel></rss>""",
        ),
        post_url: FetchResponse(
            200,
            post_url,
            "text/html",
            None,
            None,
            "<html><head><title>졸업요건 변경 안내</title></head><body><p>졸업학점은 130학점입니다.</p></body></html>",
        ),
    }

    worker = CrawlerWorker(sessionmaker, fetcher=_FakeFetcher(pages), embedder=MockCrawlerEmbedder(), batch_size=10)
    await worker.bootstrap()
    # 첫 실행: cse_url 수집 + RSS의 post_url 큐 적재 + mystery.inu.ac.kr discovered 기록
    async with sessionmaker() as s:
        assert await sync_seeds(s) == 0  # idempotent
    import httpx
    async with httpx.AsyncClient() as client:
        n1 = await worker.process_batch(client, site_id="dept_cse", limit=10)
        assert n1 == 1
        n2 = await worker.process_batch(client, site_id="dept_cse", limit=10)
        assert n2 == 2  # artclList.do + RSS post_url

    async with sessionmaker() as s:
        page = (await s.execute(select(CrawlPage).where(CrawlPage.url_hash == hash_url(post_url)))).scalar_one()
        assert "130학점" in page.body_text
        chunks_before = (await s.execute(select(CrawlChunk).where(CrawlChunk.page_id == page.id))).scalars().all()
        assert len(chunks_before) == 1
        assert len(chunks_before[0].embedding) == 1024

        disc = await s.get(CrawlSite, "disc_mystery")
        assert disc is not None
        assert disc.enabled is False and disc.approved is False

        # 강제 재수집 예약 후 본문 변경 → 기존 청크 교체 확인
        fr = await s.get(CrawlFrontier, hash_url(post_url))
        from datetime import datetime, timezone
        fr.next_crawl_at = datetime(2020, 1, 1, tzinfo=timezone.utc)
        await s.commit()

    pages[post_url] = FetchResponse(
        200,
        post_url,
        "text/html",
        None,
        None,
        "<html><head><title>졸업요건 변경 안내</title></head><body><p>졸업학점이 135학점으로 상향되었습니다.</p></body></html>",
    )
    async with httpx.AsyncClient() as client:
        await worker.process_batch(client, site_id="dept_cse", limit=10)

    async with sessionmaker() as s:
        page = (await s.execute(select(CrawlPage).where(CrawlPage.url_hash == hash_url(post_url)))).scalar_one()
        assert "135학점" in page.body_text
        chunks_after = (await s.execute(select(CrawlChunk).where(CrawlChunk.page_id == page.id))).scalars().all()
        assert len(chunks_after) == 1
        assert "135학점" in chunks_after[0].chunk_text

    await engine.dispose()


@pytest.mark.asyncio
async def test_rss_fast_lane_queues_only_new_urls_at_depth_zero_and_backs_off():
    from app.crawler.rss_lane import RssFastLane, register_rss_feeds
    from app.db.crawl_models import CrawlRssFeed

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessionmaker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    existing_post = "https://cse.inu.ac.kr/bbs/cse/412/1001/artclView.do"
    new_post = "https://cse.inu.ac.kr/bbs/cse/412/1002/artclView.do"
    rss_url = "https://cse.inu.ac.kr/bbs/cse/412/rssList.do?row=30"
    fail_rss = "https://cse.inu.ac.kr/bbs/cse/999/rssList.do?row=30"

    async with sessionmaker() as s:
        await sync_seeds(s)
        s.add(
            CrawlFrontier(
                url_hash=hash_url(existing_post),
                canonical_url=existing_post,
                site_id="dept_cse",
                host="cse.inu.ac.kr",
                depth=2,
                status="fetched",
                anchor_texts=["기존 공지"],
            )
        )
        added = await register_rss_feeds(s, "dept_cse", [
            "https://cse.inu.ac.kr/bbs/cse/412/rssList.do?row=100",
            fail_rss,
        ])
        assert added == 2
        # 중복 등록 방지
        assert await register_rss_feeds(s, "dept_cse", [rss_url]) == 0
        await s.commit()

    fetcher = _FakeFetcher({
        rss_url: FetchResponse(
            200,
            rss_url,
            "application/xml",
            None,
            None,
            (
                "<rss><channel>"
                f"<item><title>기존 공지</title><link>{existing_post}</link></item>"
                f"<item><title>긴급 장학 공지</title><link>{new_post}</link></item>"
                "</channel></rss>"
            ),
        ),
    })
    lane = RssFastLane(fetcher, interval_minutes=20)
    import httpx
    async with httpx.AsyncClient() as client:
        async with sessionmaker() as s:
            stats = await lane.poll_due_feeds(client, s, site_id="dept_cse")
            assert stats == {"feeds_checked": 2, "new_urls": 1}

    async with sessionmaker() as s:
        fr_new = await s.get(CrawlFrontier, hash_url(new_post))
        assert fr_new is not None
        assert fr_new.depth == 0
        assert fr_new.status == "pending"
        assert "긴급 장학 공지" in fr_new.anchor_texts

        fr_old = await s.get(CrawlFrontier, hash_url(existing_post))
        assert fr_old.depth == 2  # 기존 항목 유지

        failed_feed = await s.get(CrawlRssFeed, hash_url(fail_rss))
        assert failed_feed is not None and failed_feed.fail_count == 1

    await engine.dispose()


@pytest.mark.asyncio
async def test_piggyback_indexer_indexes_public_html_and_filters_noise(monkeypatch):
    from app.crawler.piggyback import PiggybackIndexer

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessionmaker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with sessionmaker() as s:
        await sync_seeds(s)

    monkeypatch.setattr("app.crawler.piggyback.is_db_enabled", lambda: True)
    monkeypatch.setattr("app.crawler.piggyback.get_sessionmaker", lambda: sessionmaker)
    from app.core.config import settings
    monkeypatch.setattr(settings, "CAMPUS_SEARCH_PIGGYBACK_ENABLED", True)

    piggy = PiggybackIndexer(embedder=MockCrawlerEmbedder(), recent_ttl_sec=600)
    url = "https://cse.inu.ac.kr/bbs/cse/412/2026/artclView.do"
    html = (
        "<html><head><title>2026학년도 캡스톤디자인 안내</title></head>"
        "<body><h1>캡스톤디자인 신청 일정</h1>"
        "<p>2026년 3월 10일부터 컴퓨터공학부 캡스톤디자인 팀 모집을 시작합니다. "
        "졸업요건 필수 과목으로 4학년 학생은 반드시 신청해야 합니다.</p>"
        "<a href='/bbs/cse/412/artclList.do'>목록</a></body></html>"
    )
    assert piggy.schedule_html(url, html, anchor_text="캡스톤 안내") is True
    # 10분 내 동일 URL 중복 스케줄 차단
    assert piggy.schedule_html(url, html) is False
    # 짧은 HTML, 로그인/차단 URL 무시
    assert piggy.schedule_html(url + "?x=1", "<html>short</html>") is False
    assert piggy.schedule_html("https://portal.inu.ac.kr/enview/", html) is False

    await piggy.flush(timeout=5.0)

    async with sessionmaker() as s:
        page = (await s.execute(select(CrawlPage).where(CrawlPage.url_hash == hash_url(url)))).scalar_one()
        assert "캡스톤디자인" in page.body_text
        chunks = (await s.execute(select(CrawlChunk).where(CrawlChunk.page_id == page.id))).scalars().all()
        assert len(chunks) >= 1
        assert len(chunks[0].embedding) == 1024

    await engine.dispose()


def test_extract_page_meta_refresh_redirect():
    html = (
        '<html><head><title>site move</title>'
        '<meta http-equiv="refresh" content="0;url=https://cse.inu.ac.kr:443/isis/index.do">'
        '</head><body></body></html>'
    )
    extracted = extract_page(html, "https://cse.inu.ac.kr/")
    assert extracted.redirect_url == "https://cse.inu.ac.kr/isis/index.do"
    assert extracted.links[0][0] == "https://cse.inu.ac.kr/isis/index.do"


def test_extract_page_prefers_k2web_view_title_over_generic_title():
    html = (
        '<html><head><title>인천대학교</title></head><body>'
        '<div class="view-info">'
        '<h2 class="view-title"><span class="hidden">분류</span><span>2026학년도 생활원 택배실 운영 안내</span></h2>'
        '</div>'
        '<p>택배실은 평일 오전 9시부터 오후 6시까지 운영합니다.</p>'
        '</body></html>'
    )
    extracted = extract_page(html, "https://www.inu.ac.kr/bbs/dorm/1521/433156/artclView.do")
    assert extracted.title == "2026학년도 생활원 택배실 운영 안내"


def test_match_site_handles_k2web_sites_slug_and_bbs():
    sites = [
        CrawlSite(site_id="family_dorm", site_name="생활원", host="www.inu.ac.kr", path_prefix="/sites/dorm", seed_url="https://www.inu.ac.kr/sites/dorm/index.do", enabled=True),
        CrawlSite(site_id="family_global", site_name="국제교류과", host="www.inu.ac.kr", path_prefix="/sites/global", seed_url="https://www.inu.ac.kr/sites/global/index.do", enabled=True),
    ]
    assert match_site("https://www.inu.ac.kr/sites/dorm/index.do", sites).site_id == "family_dorm"
    assert match_site("https://www.inu.ac.kr/dorm/6521/subview.do", sites).site_id == "family_dorm"
    assert match_site("https://www.inu.ac.kr/bbs/dorm/2003/artclView.do", sites).site_id == "family_dorm"
    assert match_site("https://www.inu.ac.kr/global/123/subview.do", sites).site_id == "family_global"


@pytest.mark.asyncio
async def test_worker_follows_meta_refresh_without_indexing_stub():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessionmaker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    root_url = "https://cse.inu.ac.kr/"
    real_url = "https://cse.inu.ac.kr/isis/index.do"
    pages = {
        root_url: FetchResponse(
            200,
            root_url,
            "text/html",
            None,
            None,
            '<html><head><title>site move</title><meta http-equiv="refresh" content="0;url=https://cse.inu.ac.kr:443/isis/index.do"></head><body></body></html>',
        ),
        real_url: FetchResponse(
            200,
            real_url,
            "text/html",
            None,
            None,
            "<html><head><title>인천대학교 컴퓨터공학부</title></head><body><h1>컴퓨터공학부</h1><p>졸업요건은 130학점 이상입니다.</p></body></html>",
        ),
    }

    worker = CrawlerWorker(sessionmaker, fetcher=_FakeFetcher(pages), embedder=MockCrawlerEmbedder(), batch_size=10)
    await worker.bootstrap()
    import httpx
    async with httpx.AsyncClient() as client:
        assert await worker.process_batch(client, site_id="dept_cse", limit=10) == 1
        assert await worker.process_batch(client, site_id="dept_cse", limit=10) == 1

    async with sessionmaker() as s:
        stub = (await s.execute(select(CrawlPage).where(CrawlPage.url_hash == hash_url(root_url)))).scalar_one_or_none()
        assert stub is None
        real_page = (await s.execute(select(CrawlPage).where(CrawlPage.url_hash == hash_url(real_url)))).scalar_one()
        assert "130학점" in real_page.body_text
        fr_real = await s.get(CrawlFrontier, hash_url(real_url))
        assert fr_real is not None and fr_real.depth == 0

    await engine.dispose()
