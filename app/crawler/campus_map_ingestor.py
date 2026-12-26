"""인천대학교 공식 캠퍼스맵(/inu/739/subview.do) JSON API 수집·색인기.

/inu/739/subview.do는 JS 위젯(fnctId=campusMap)으로 건물·좌표·층별 호실 목록을 불러오므로,
정적 HTML 크롤러만으로는 빈 껍데기만 색인된다. 본 모듈이 공개 JSON API 두 개를 직접 호출해
건물 1개당 crawl_pages 1행으로 정제·임베딩 색인한다.
"""
from __future__ import annotations

import asyncio
import hashlib
import re
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

import httpx
from sqlalchemy import select

from app.core.logging import logger
from app.crawler.embedder import CrawlerEmbedder, default_embedder
from app.crawler.extractor import ExtractedPage
from app.crawler.indexer import index_html_page
from app.db.crawl_models import CrawlFrontier, CrawlSite

CAMPUS_MAP_PAGE_URL = "https://www.inu.ac.kr/inu/739/subview.do"
CAMPUS_MAP_HOST = "www.inu.ac.kr"
CAMPUS_MAP_API_BASE = "https://www.inu.ac.kr/campusMap/inu"
DEFAULT_CTGR_SEQS: Tuple[str, ...] = ("8", "10", "9")

_CTGR_SEQ_RE = re.compile(r'data-ctgr-seq=["\'](\d+)["\']')
_FLOOR_CODE_RE = re.compile(r"^(BF|FL)(\d+)$", re.I)
_WS_RE = re.compile(r"\s+")
_REQUEST_HEADERS = {
    "User-Agent": "INU-Agent-Core-Crawler/1.0 (+https://inuappcenter.kr)",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": CAMPUS_MAP_PAGE_URL,
}


class _TagStripper(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag.lower() in {"br", "p", "div", "li", "tr"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def text(self) -> str:
        lines = [_WS_RE.sub(" ", ln).strip() for ln in "".join(self.parts).splitlines()]
        return "\n".join(ln for ln in lines if ln)


def _strip_html(raw: str) -> str:
    if not raw:
        return ""
    stripper = _TagStripper()
    stripper.feed(raw)
    return stripper.text()


def _format_floor_label(raw_label: str) -> str:
    cleaned = _WS_RE.sub(" ", (raw_label or "")).strip()
    m = _FLOOR_CODE_RE.match(cleaned)
    if not m:
        return cleaned
    kind, num_s = m.group(1).upper(), m.group(2)
    num = int(num_s)
    return f"지하 {num}층" if kind == "BF" else f"{num}층"


class _FacilityHtmlParser(HTMLParser):
    """<dl><dt>FL01</dt><dd><ul><li><span>101</span>입학관리과</li></ul></dd></dl> 파서."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_dt = False
        self._in_li = False
        self._in_span = False
        self._dt_parts: List[str] = []
        self._room_parts: List[str] = []
        self._name_parts: List[str] = []
        self._current_floor = ""
        self._current_rooms: List[str] = []
        self.lines: List[str] = []

    def _flush_floor(self) -> None:
        if self._current_rooms:
            label = self._current_floor or "기타"
            self.lines.append(f"{label}: " + ", ".join(self._current_rooms))
            self._current_rooms = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t == "dt":
            self._flush_floor()
            self._in_dt = True
            self._dt_parts = []
        elif t == "li":
            self._in_li = True
            self._room_parts = []
            self._name_parts = []
        elif t == "span" and self._in_li:
            self._in_span = True

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "dt" and self._in_dt:
            self._in_dt = False
            self._current_floor = _format_floor_label("".join(self._dt_parts))
        elif t == "span" and self._in_span:
            self._in_span = False
        elif t == "li" and self._in_li:
            self._in_li = False
            room = _WS_RE.sub(" ", "".join(self._room_parts)).strip()
            name = _WS_RE.sub(" ", "".join(self._name_parts)).strip()
            if room and name:
                self._current_rooms.append(f"{room}호 {name}")
            elif name:
                self._current_rooms.append(name)
            elif room:
                self._current_rooms.append(room)

    def handle_data(self, data: str) -> None:
        if self._in_dt:
            self._dt_parts.append(data)
        elif self._in_span:
            self._room_parts.append(data)
        elif self._in_li:
            self._name_parts.append(data)

    def result(self) -> List[str]:
        self._flush_floor()
        return self.lines


def parse_facility_html(facility_html: str) -> List[str]:
    if not facility_html:
        return []
    parser = _FacilityHtmlParser()
    parser.feed(facility_html)
    parsed = parser.result()
    if parsed:
        return parsed
    # 비정형 마크업 폴백
    plain = _strip_html(facility_html)
    return [ln for ln in plain.splitlines() if ln]


def extract_ctgr_seqs(html: str) -> List[str]:
    seqs: List[str] = []
    seen = set()
    for seq in _CTGR_SEQ_RE.findall(html or ""):
        if seq not in seen:
            seen.add(seq)
            seqs.append(seq)
    return seqs or list(DEFAULT_CTGR_SEQS)


def format_campus_map_body(item: Dict[str, Any], detail: Dict[str, Any]) -> Tuple[str, str, str]:
    artcl_nm = _WS_RE.sub(" ", str(detail.get("artclNm") or item.get("artclNm") or "")).strip()
    ctgr_nm = _WS_RE.sub(" ", str(detail.get("ctgrNm") or "")).strip()
    title = f"[캠퍼스맵] {artcl_nm}" + (f" ({ctgr_nm})" if ctgr_nm else "")
    headings = " ".join(p for p in [artcl_nm, ctgr_nm, "캠퍼스맵", "건물 층별 안내"] if p)

    lines: List[str] = []
    if artcl_nm:
        lines.append(f"건물명: {artcl_nm}")
    if ctgr_nm:
        lines.append(f"캠퍼스: {ctgr_nm}")
    place = _WS_RE.sub(" ", str(detail.get("artclPlc") or "")).strip()
    if place:
        lines.append(f"위치: {place}")
    tel = _WS_RE.sub(" ", str(detail.get("telno") or "")).strip()
    if tel:
        lines.append(f"전화번호: {tel}")
    lat = str(item.get("latitude") or "").strip()
    lng = str(item.get("longitude") or "").strip()
    if lat and lng:
        lines.append(f"좌표: {lat}, {lng}")

    overview = _strip_html(str(detail.get("artclCn") or ""))
    if overview:
        lines.append(f"개요: {overview}")

    floor_lines = parse_facility_html(str(detail.get("facilityCn") or ""))
    if floor_lines:
        lines.append("층별 시설 및 학과:")
        lines.extend(floor_lines)

    details_arr = detail.get("details")
    if isinstance(details_arr, list) and details_arr:
        lines.append("세부 층별 안내:")
        for d in details_arr:
            if not isinstance(d, dict):
                continue
            ft = str(d.get("floorType") or "").strip()
            fl = str(d.get("floor") or "").strip()
            cn = _strip_html(str(d.get("cn") or ""))
            if cn:
                lines.append(f"{ft} {fl}층: {cn}".strip())

    return title, headings, "\n".join(lines)


def is_official_campus_map_url(url: str) -> bool:
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").rstrip("/").lower()
    return host == CAMPUS_MAP_HOST and path == "/inu/739/subview.do" and not parsed.query


async def _resolve_campus_site(session: Any) -> Optional[CrawlSite]:
    sites = (
        await session.execute(
            select(CrawlSite).where(CrawlSite.host == CAMPUS_MAP_HOST, CrawlSite.enabled.is_(True))
        )
    ).scalars().all()
    if not sites:
        return None
    for s in sites:
        if (s.site_id or "").lower() in {"www", "inu", "inu_main"}:
            return s
    for s in sites:
        if (getattr(s, "path_prefix", "") or "").strip().lower() in {"", "/", "/inu"}:
            return s
    return sites[0]


async def _fetch_campus_map_records(
    client: httpx.AsyncClient,
    ctgr_seqs: Optional[Sequence[str]] = None,
) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
    seqs = list(ctgr_seqs) if ctgr_seqs else None
    if not seqs:
        try:
            page_resp = await client.get(CAMPUS_MAP_PAGE_URL, headers={"User-Agent": _REQUEST_HEADERS["User-Agent"]})
            seqs = extract_ctgr_seqs(page_resp.text if page_resp.status_code == 200 else "")
        except Exception as exc:
            logger.warning(f"[CAMPUS_MAP_INGEST] failed to fetch main page for ctgrSeq: {type(exc).__name__}")
            seqs = list(DEFAULT_CTGR_SEQS)

    items: List[Dict[str, Any]] = []
    seen_seqs: set[str] = set()
    for ctgr_seq in seqs:
        try:
            resp = await client.post(
                f"{CAMPUS_MAP_API_BASE}/{ctgr_seq}/artclList.do",
                data={"findWord": ""},
                headers=_REQUEST_HEADERS,
            )
            if resp.status_code != 200:
                logger.warning(f"[CAMPUS_MAP_INGEST] artclList HTTP {resp.status_code} ctgrSeq={ctgr_seq}")
                continue
            rows = resp.json()
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                aseq = str(row.get("artclSeq") or "").strip()
                if not aseq or aseq in seen_seqs:
                    continue
                seen_seqs.add(aseq)
                items.append(row)
        except Exception as exc:
            logger.warning(f"[CAMPUS_MAP_INGEST] artclList failed ctgrSeq={ctgr_seq}: {type(exc).__name__}")

    sem = asyncio.Semaphore(4)

    async def _fetch_detail(item: Dict[str, Any]) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
        aseq = str(item.get("artclSeq") or "").strip()
        async with sem:
            try:
                resp = await client.post(
                    f"{CAMPUS_MAP_API_BASE}/{aseq}/artclDetailView.do",
                    data={},
                    headers=_REQUEST_HEADERS,
                )
                if resp.status_code != 200:
                    logger.warning(f"[CAMPUS_MAP_INGEST] detail HTTP {resp.status_code} artclSeq={aseq}")
                    return None
                det = resp.json()
                if not isinstance(det, dict):
                    return None
                await asyncio.sleep(0.05)
                return item, det
            except Exception as exc:
                logger.warning(f"[CAMPUS_MAP_INGEST] detail failed artclSeq={aseq}: {type(exc).__name__}")
                return None

    fetched = await asyncio.gather(*[_fetch_detail(it) for it in items])
    return [pair for pair in fetched if pair is not None]


async def ingest_official_campus_map(
    sessionmaker: Any,
    *,
    embedder: Optional[CrawlerEmbedder] = None,
    http_client: Optional[httpx.AsyncClient] = None,
    ctgr_seqs: Optional[Sequence[str]] = None,
    now: Optional[datetime] = None,
) -> Dict[str, int]:
    """공식 캠퍼스맵 JSON API 전체 건물·층별 시설을 crawl_pages/crawl_chunks에 색인한다."""
    ts = now or datetime.now(timezone.utc)
    emb = embedder or default_embedder()

    if http_client is not None:
        records = await _fetch_campus_map_records(http_client, ctgr_seqs=ctgr_seqs)
    else:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0), follow_redirects=False) as client:
            records = await _fetch_campus_map_records(client, ctgr_seqs=ctgr_seqs)

    stats = {"total": len(records), "indexed": 0, "unchanged": 0, "failed": 0}
    if not records:
        return stats

    async with sessionmaker() as session:
        site = await _resolve_campus_site(session)
        if site is None:
            logger.warning("[CAMPUS_MAP_INGEST] enabled CrawlSite for www.inu.ac.kr not found")
            stats["failed"] = len(records)
            return stats

        for item, detail in records:
            aseq = str(item.get("artclSeq") or "").strip()
            canonical_url = f"{CAMPUS_MAP_PAGE_URL}?artclSeq={aseq}"
            url_hash = hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()
            title, headings, body_text = format_campus_map_body(item, detail)
            if not body_text:
                stats["failed"] += 1
                continue

            content_hash = hashlib.sha256(f"{title}\n{headings}\n{body_text}".encode("utf-8")).hexdigest()
            extracted = ExtractedPage(
                title=title,
                headings=headings,
                body_text=body_text,
                content_hash=content_hash,
                published_at=None,
                attachments=[],
            )
            anchor_texts = [
                a
                for a in [
                    str(detail.get("artclNm") or item.get("artclNm") or "").strip(),
                    str(detail.get("ctgrNm") or "").strip(),
                    "캠퍼스맵",
                ]
                if a
            ]
            try:
                async with session.begin_nested():
                    frontier = (
                        await session.execute(
                            select(CrawlFrontier).where(CrawlFrontier.url_hash == url_hash)
                        )
                    ).scalar_one_or_none()
                    if frontier is None:
                        frontier = CrawlFrontier(
                            url_hash=url_hash,
                            canonical_url=canonical_url,
                            site_id=site.site_id,
                            host=CAMPUS_MAP_HOST,
                            depth=1,
                            status="fetched",
                            http_status=200,
                            anchor_texts=anchor_texts,
                            next_crawl_at=ts + timedelta(days=30),
                            last_crawled_at=ts,
                        )
                        session.add(frontier)
                        await session.flush()
                    else:
                        frontier.status = "fetched"
                        frontier.http_status = 200
                        frontier.anchor_texts = anchor_texts
                        frontier.next_crawl_at = ts + timedelta(days=30)
                        frontier.last_crawled_at = ts

                    res = await index_html_page(
                        session,
                        site=site,
                        frontier_item=frontier,
                        extracted=extracted,
                        embedder=emb,
                        now=ts,
                    )
                if res.changed:
                    stats["indexed"] += 1
                else:
                    stats["unchanged"] += 1
            except Exception as exc:
                logger.warning(f"[CAMPUS_MAP_INGEST] index failed artclSeq={aseq}: {type(exc).__name__}")
                stats["failed"] += 1

        await session.commit()

    logger.info(f"[CAMPUS_MAP_INGEST] finished: {stats}")
    return stats
