"""인천대학교 패밀리 사이트 + DEPT_SITES 64곳 초기 시드 정의 및 동기화."""
from __future__ import annotations

import re
from typing import Any, Dict, List
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.campus_sites import DEPT_SITES
from app.crawler.url_utils import canonicalize_url
from app.db.crawl_models import CrawlSite


def _dept_slug(host: str, index: int) -> str:
    label = host.lower().replace(".inu.ac.kr", "")
    slug = re.sub(r"[^a-z0-9]+", "_", label).strip("_")
    return slug[:40] or f"site_{index}"


# www.inu.ac.kr/inu/index.do 하단 패밀리 사이트 중 학생 질문 빈도 높은 선별 19곳 + 일반대학원
_FAMILY_AND_GRAD_SEEDS: List[Dict[str, Any]] = [
    # 서브도메인 패밀리 사이트 (8곳)
    {
        "site_id": "family_job",
        "site_name": "취업경력개발원",
        "seed_url": "https://job.inu.ac.kr/",
        "host": "job.inu.ac.kr",
        "path_prefix": "",
        "category": "family",
        "tier": 1,
        "crawl_interval_hours": 24,
        "max_pages": 2500,
    },
    {
        "site_id": "family_ctl",
        "site_name": "교육혁신본부",
        "seed_url": "https://ctl.inu.ac.kr/",
        "host": "ctl.inu.ac.kr",
        "path_prefix": "",
        "category": "family",
        "tier": 1,
        "crawl_interval_hours": 48,
        "max_pages": 2000,
        "enabled": False,  # 서버 IP/WAF HTTP 403 차단 — 에이전트 단말기 브라우저로 조회
    },
    {
        "site_id": "family_intern",
        "site_name": "현장실습지원센터",
        "seed_url": "https://intern.inu.ac.kr/",
        "host": "intern.inu.ac.kr",
        "path_prefix": "",
        "category": "family",
        "tier": 1,
        "crawl_interval_hours": 48,
        "max_pages": 1500,
        "enabled": False,  # 서버 IP/WAF HTTP 403 차단 — 에이전트 단말기 브라우저로 조회
    },
    {
        "site_id": "family_service",
        "site_name": "대학생활상담센터·INU인권센터",
        "seed_url": "https://service.inu.ac.kr/",
        "host": "service.inu.ac.kr",
        "path_prefix": "",
        "category": "family",
        "tier": 2,
        "crawl_interval_hours": 168,
        "max_pages": 1500,
    },
    {
        "site_id": "family_isc",
        "site_name": "국제지원과",
        "seed_url": "https://isc.inu.ac.kr/",
        "host": "isc.inu.ac.kr",
        "path_prefix": "",
        "category": "family",
        "tier": 1,
        "crawl_interval_hours": 48,
        "max_pages": 1500,
    },
    {
        "site_id": "family_icee",
        "site_name": "공학교육혁신센터",
        "seed_url": "https://icee.inu.ac.kr/",
        "host": "icee.inu.ac.kr",
        "path_prefix": "",
        "category": "family",
        "tier": 2,
        "crawl_interval_hours": 168,
        "max_pages": 1500,
    },
    {
        "site_id": "family_lib",
        "site_name": "학산도서관",
        "seed_url": "https://lib.inu.ac.kr/",
        "host": "lib.inu.ac.kr",
        "path_prefix": "",
        "category": "family",
        "tier": 1,
        "crawl_interval_hours": 48,
        "max_pages": 1000,
        "deny_patterns": ["/search/tot", "/pyxis-api/", "/relation/seat"],
    },
    {
        "site_id": "family_safetylabs",
        "site_name": "연구실안전관리시스템",
        "seed_url": "https://safetylabs.inu.ac.kr/",
        "host": "safetylabs.inu.ac.kr",
        "path_prefix": "",
        "category": "family",
        "tier": 2,
        "crawl_interval_hours": 168,
        "max_pages": 1000,
    },
    # www.inu.ac.kr 하위 경로형 패밀리 사이트 (9곳)
    {
        "site_id": "family_ipsi",
        "site_name": "입학안내",
        "seed_url": "https://www.inu.ac.kr/ipsi/main.do",
        "host": "www.inu.ac.kr",
        "path_prefix": "/ipsi",
        "category": "family",
        "tier": 1,
        "crawl_interval_hours": 24,
        "max_pages": 2000,
    },
    {
        "site_id": "family_dorm",
        "site_name": "생활원(기숙사)",
        "seed_url": "https://www.inu.ac.kr/sites/dorm/index.do",
        "host": "www.inu.ac.kr",
        "path_prefix": "/sites/dorm",
        "category": "family",
        "tier": 1,
        "crawl_interval_hours": 24,
        "max_pages": 2000,
    },
    {
        "site_id": "family_global",
        "site_name": "국제교류과",
        "seed_url": "https://www.inu.ac.kr/sites/global/index.do",
        "host": "www.inu.ac.kr",
        "path_prefix": "/sites/global",
        "category": "family",
        "tier": 1,
        "crawl_interval_hours": 24,
        "max_pages": 2000,
    },
    {
        "site_id": "family_liberaledu",
        "site_name": "기초교육원",
        "seed_url": "https://www.inu.ac.kr/sites/liberaledu/index.do",
        "host": "www.inu.ac.kr",
        "path_prefix": "/sites/liberaledu",
        "category": "family",
        "tier": 2,
        "crawl_interval_hours": 168,
        "max_pages": 1500,
    },
    {
        "site_id": "family_lang",
        "site_name": "외국어교육센터",
        "seed_url": "https://www.inu.ac.kr/sites/lang/index.do",
        "host": "www.inu.ac.kr",
        "path_prefix": "/sites/lang",
        "category": "family",
        "tier": 2,
        "crawl_interval_hours": 168,
        "max_pages": 1000,
    },
    {
        "site_id": "family_itcenter",
        "site_name": "정보전산원",
        "seed_url": "https://www.inu.ac.kr/sites/itcenter/index.do",
        "host": "www.inu.ac.kr",
        "path_prefix": "/sites/itcenter",
        "category": "family",
        "tier": 1,
        "crawl_interval_hours": 48,
        "max_pages": 1500,
    },
    {
        "site_id": "family_startup",
        "site_name": "창업지원단",
        "seed_url": "https://www.inu.ac.kr/sites/startup/index.do",
        "host": "www.inu.ac.kr",
        "path_prefix": "/sites/startup",
        "category": "family",
        "tier": 2,
        "crawl_interval_hours": 168,
        "max_pages": 1500,
    },
    {
        "site_id": "family_serve",
        "site_name": "사회봉사센터",
        "seed_url": "https://www.inu.ac.kr/sites/serve/index.do",
        "host": "www.inu.ac.kr",
        "path_prefix": "/sites/serve",
        "category": "family",
        "tier": 2,
        "crawl_interval_hours": 168,
        "max_pages": 1000,
    },
    {
        "site_id": "family_inusports",
        "site_name": "체육진흥원",
        "seed_url": "https://www.inu.ac.kr/sites/inusports/index.do",
        "host": "www.inu.ac.kr",
        "path_prefix": "/sites/inusports",
        "category": "family",
        "tier": 2,
        "crawl_interval_hours": 168,
        "max_pages": 1000,
    },
    # 예외 허용 공식 외부 도메인 (2곳)
    {
        "site_id": "family_inucoop",
        "site_name": "소비자생활협동조합(생협)",
        "seed_url": "https://inucoop.com/",
        "host": "inucoop.com",
        "path_prefix": "",
        "category": "family",
        "tier": 1,
        "crawl_interval_hours": 48,
        "max_pages": 1000,
    },
    {
        "site_id": "family_inugbcenter",
        "site_name": "INU그레이트북스센터",
        "seed_url": "https://www.inugbcenter.org/",
        "host": "www.inugbcenter.org",
        "path_prefix": "",
        "category": "family",
        "tier": 2,
        "crawl_interval_hours": 168,
        "max_pages": 1000,
    },
    # 일반대학원
    {
        "site_id": "grad_main",
        "site_name": "일반대학원",
        "seed_url": "https://grad.inu.ac.kr/",
        "host": "grad.inu.ac.kr",
        "path_prefix": "",
        "category": "grad",
        "tier": 1,
        "crawl_interval_hours": 48,
        "max_pages": 2500,
    },
]


def build_default_seeds() -> List[Dict[str, Any]]:
    """DEPT_SITES 64곳 + 패밀리 사이트 19곳 + 일반대학원 시드 목록을 생성한다."""
    seeds: List[Dict[str, Any]] = []
    seen_host_prefix: set[tuple[str, str]] = set()
    seen_site_ids: set[str] = set()

    for entry in _FAMILY_AND_GRAD_SEEDS:
        key = (entry["host"].lower(), entry["path_prefix"].rstrip("/"))
        seen_host_prefix.add(key)
        seen_site_ids.add(entry["site_id"])
        seeds.append({
            "site_id": entry["site_id"],
            "site_name": entry["site_name"],
            "host": key[0],
            "path_prefix": key[1],
            "seed_url": canonicalize_url(entry["seed_url"]) or entry["seed_url"],
            "category": entry["category"],
            "tier": entry["tier"],
            "crawl_interval_hours": entry["crawl_interval_hours"],
            "max_pages": entry["max_pages"],
            "allow_patterns": list(entry.get("allow_patterns") or []),
            "deny_patterns": list(entry.get("deny_patterns") or []),
            "enabled": bool(entry.get("enabled", True)),
            "approved": bool(entry.get("approved", True)),
        })

    for idx, (name, raw_url) in enumerate(DEPT_SITES):
        parsed = urlparse(raw_url)
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        if not host:
            continue

        # www.inu.ac.kr/nas 처럼 본교 도메인 하위 경로로 붙은 학과는 path_prefix를 유지
        if host == "www.inu.ac.kr":
            parts = [p for p in (parsed.path or "").split("/") if p]
            path_prefix = f"/{parts[0]}" if parts else ""
            seed_url = canonicalize_url(raw_url) or raw_url
            site_id = f"dept_{parts[0].lower()}" if parts else f"dept_{idx}"
        else:
            # archi.inu.ac.kr/archi/4803/... 와 4807/... 는 호스트 단위로 통합
            path_prefix = ""
            scheme = "https" if parsed.scheme.lower() == "https" else parsed.scheme.lower()
            seed_url = f"{scheme}://{host}/"
            site_id = f"dept_{_dept_slug(host, idx)}"

        key = (host, path_prefix)
        if key in seen_host_prefix:
            continue
        seen_host_prefix.add(key)

        if site_id in seen_site_ids:
            site_id = f"{site_id}_{idx}"
        seen_site_ids.add(site_id)

        seeds.append({
            "site_id": site_id,
            "site_name": name,
            "host": host,
            "path_prefix": path_prefix,
            "seed_url": seed_url,
            "category": "dept",
            "tier": 1,
            "crawl_interval_hours": 48,
            "max_pages": 1500,
            "allow_patterns": [],
            "deny_patterns": [],
            "enabled": True,
            "approved": True,
        })

    return seeds


async def sync_seeds(session: AsyncSession) -> int:
    """없는 시드만 crawl_sites에 삽입한다. 기존 사이트의 수동 enabled/approved 변경은 보존한다."""
    seeds = build_default_seeds()
    existing_rows = (await session.execute(select(CrawlSite.site_id, CrawlSite.host, CrawlSite.path_prefix))).all()
    existing_ids = {row[0] for row in existing_rows}
    existing_keys = {(row[1].lower(), (row[2] or "").rstrip("/")) for row in existing_rows}

    added = 0
    for item in seeds:
        key = (item["host"].lower(), (item["path_prefix"] or "").rstrip("/"))
        if item["site_id"] in existing_ids or key in existing_keys:
            continue
        session.add(CrawlSite(**item))
        existing_ids.add(item["site_id"])
        existing_keys.add(key)
        added += 1

    if added:
        await session.commit()
    return added
