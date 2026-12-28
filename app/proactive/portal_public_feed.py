"""inu-portal-server 비인증 공개 API 어댑터 (Redis 전역 캐시 + 인메모리 폴백).

외부 포털 서버 장애나 지연 시 빈 값으로 폴백해 선톡/브리핑 배치를 중단시키지 않는다.
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import httpx

from app.core.config import settings
from app.core.logging import logger
from app.crawler.extractor import clean_notice_title
from app.proactive.notice_extractor import RawNotice
from app.proactive.nudge_guard import KST

_TIMEOUT_SEC = 4.0
_TTL_WEATHER = 1800  # 30분
_TTL_SCHEDULES = 21600  # 6시간
_TTL_CAFETERIA = 21600  # 6시간
_TTL_DEPARTMENTS = 86400  # 24시간
_TTL_COUNCIL = 3600  # 1시간

# Redis 미연결/테스트 환경용 경량 TTL 캐시
_mem_cache: Dict[str, Tuple[float, Any]] = {}


def clear_memory_cache() -> None:
    _mem_cache.clear()


async def _cache_get(key: str) -> Any:
    try:
        from app.core.redis_client import redis_manager

        client = await redis_manager.get_client()
        if client is not None:
            raw = await client.get(key)
            if raw:
                return json.loads(raw)
    except Exception:
        try:
            from app.core.redis_client import redis_manager

            await redis_manager.mark_unavailable()
        except Exception:
            pass
    entry = _mem_cache.get(key)
    if entry is not None:
        exp, val = entry
        if exp > time.monotonic():
            return val
        _mem_cache.pop(key, None)
    return None


async def _cache_set(key: str, value: Any, ttl_sec: int) -> None:
    try:
        from app.core.redis_client import redis_manager

        client = await redis_manager.get_client()
        if client is not None:
            await client.set(key, json.dumps(value, ensure_ascii=False), ex=ttl_sec)
            return
    except Exception:
        try:
            from app.core.redis_client import redis_manager

            await redis_manager.mark_unavailable()
        except Exception:
            pass
    _mem_cache[key] = (time.monotonic() + ttl_sec, value)


def _unwrap_data(payload: Any) -> Any:
    if isinstance(payload, dict) and "data" in payload:
        return payload["data"]
    return payload


async def _fetch_json(
    path: str,
    params: Optional[Dict[str, Any]] = None,
    http_client: Optional[httpx.AsyncClient] = None,
) -> Any:
    base = (settings.INU_PORTAL_SERVER_URL or "").strip().rstrip("/")
    if not base:
        return None
    url = f"{base}{path}"
    try:
        if http_client is not None:
            resp = await http_client.get(url, params=params, timeout=_TIMEOUT_SEC)
        else:
            async with httpx.AsyncClient(timeout=httpx.Timeout(_TIMEOUT_SEC)) as client:
                resp = await client.get(url, params=params)
        if resp.status_code != 200:
            logger.debug(f"[PORTAL_FEED] {path} -> HTTP {resp.status_code}")
            return None
        return _unwrap_data(resp.json())
    except Exception as exc:
        logger.debug(f"[PORTAL_FEED] {path} failed ({type(exc).__name__})")
        return None


async def get_songdo_weather(http_client: Optional[httpx.AsyncClient] = None) -> Optional[str]:
    """송도 캠퍼스 날씨·미세먼지 한 줄 요약을 반환한다."""
    cache_key = "proactive:portal:weather"
    cached = await _cache_get(cache_key)
    if isinstance(cached, str) and cached:
        return cached

    data = await _fetch_json("/api/weathers", http_client=http_client)
    if not isinstance(data, dict):
        return None
    sky = str(data.get("sky") or "").strip()
    temp = str(data.get("temperature") or "").strip()
    pm10 = str(data.get("pm10Grade") or "").strip()
    parts: List[str] = []
    if temp:
        parts.append(f"{temp}°C")
    if sky:
        parts.append(sky)
    if pm10:
        parts.append(f"미세먼지 {pm10}")
    if not parts:
        return None
    summary = " · ".join(parts)
    await _cache_set(cache_key, summary, _TTL_WEATHER)
    return summary


async def get_month_schedules(
    year: int,
    month: int,
    http_client: Optional[httpx.AsyncClient] = None,
) -> List[Dict[str, str]]:
    """월별 학사일정 목록을 Redis 캐시로 조회한다."""
    cache_key = f"proactive:portal:schedules:{year}:{month:02d}"
    cached = await _cache_get(cache_key)
    if isinstance(cached, list):
        return cached

    data = await _fetch_json("/api/schedules", params={"year": year, "month": month}, http_client=http_client)
    if not isinstance(data, list):
        return []
    items: List[Dict[str, str]] = []
    for row in data:
        if not isinstance(row, dict):
            continue
        title = str(row.get("title") or row.get("content") or "").strip()
        start = str(row.get("start") or "").strip()
        end = str(row.get("end") or start).strip()
        if not title or not start:
            continue
        items.append(
            {
                "title": title[:120],
                "start": start[:10],
                "end": end[:10],
                "department": str(row.get("department") or "").strip(),
                "url": str(row.get("url") or "").strip(),
            }
        )
    await _cache_set(cache_key, items, _TTL_SCHEDULES)
    return items


async def get_upcoming_campus_schedules(
    now_kst: datetime,
    days_ahead: int = 3,
    department: Optional[str] = None,
    http_client: Optional[httpx.AsyncClient] = None,
) -> List[Dict[str, str]]:
    """오늘~향후 days_ahead일 사이의 학사일정(및 선택 학과 일정)을 필터링한다."""
    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    start_d = local.date()
    end_d = start_d + timedelta(days=days_ahead)
    months = {(start_d.year, start_d.month), (end_d.year, end_d.month)}
    rows: List[Dict[str, str]] = []
    for y, m in sorted(months):
        rows.extend(await get_month_schedules(y, m, http_client=http_client))

    dept_norm = (department or "").strip().lower()
    out: List[Dict[str, str]] = []
    seen = set()
    for r in rows:
        r_dept = (r.get("department") or "").strip().lower()
        if r_dept and (not dept_norm or (dept_norm not in r_dept and r_dept not in dept_norm)):
            continue
        s_str = r.get("start", "")
        e_str = r.get("end", s_str)
        if not (s_str <= end_d.isoformat() and e_str >= start_d.isoformat()):
            continue
        key = (r.get("title"), s_str)
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out[:6]


async def get_today_cafeteria(
    now_kst: datetime,
    cafeteria: str = "학생식당",
    http_client: Optional[httpx.AsyncClient] = None,
) -> Optional[str]:
    """오늘 학생식당 중식 메뉴를 한 줄로 요약한다."""
    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    day_num = local.weekday() + 1  # 월=1..일=7
    cache_key = f"proactive:portal:cafeteria:{local.date().isoformat()}:{cafeteria}"
    cached = await _cache_get(cache_key)
    if isinstance(cached, str) and cached:
        return cached

    data = await _fetch_json(
        "/api/cafeterias",
        params={"cafeteria": cafeteria, "day": day_num},
        http_client=http_client,
    )
    if not isinstance(data, list) or len(data) < 2:
        return None
    lunch = str(data[1] or "").strip()
    if not lunch or lunch == "-":
        return None
    # 줄바꿈·긴 코너 목록을 브리핑용 한 줄로 압축
    compact = " / ".join(line.strip() for line in lunch.splitlines() if line.strip())[:140]
    if not compact:
        return None
    await _cache_set(cache_key, compact, _TTL_CAFETERIA)
    return compact


async def get_department_directory(
    http_client: Optional[httpx.AsyncClient] = None,
) -> List[Dict[str, Any]]:
    """단과대·학과 목록 및 행정실 연락처 사전을 조회한다."""
    cache_key = "proactive:portal:departments"
    cached = await _cache_get(cache_key)
    if isinstance(cached, list):
        return cached

    depts = await _fetch_json("/api/departments", http_client=http_client)
    contacts = await _fetch_json("/api/directory/college-office-contacts", http_client=http_client)
    if not isinstance(depts, list):
        depts = []
    contact_by_name: Dict[str, Dict[str, str]] = {}
    if isinstance(contacts, list):
        for c in contacts:
            if not isinstance(c, dict):
                continue
            name = str(c.get("departmentName") or c.get("name") or "").strip()
            if name:
                contact_by_name[name] = {
                    "phone": str(c.get("phoneNumber") or c.get("phone") or "").strip(),
                    "location": str(c.get("location") or "").strip(),
                    "url": str(c.get("homepageUrl") or c.get("url") or "").strip(),
                }

    items: List[Dict[str, Any]] = []
    for d in depts:
        if not isinstance(d, dict):
            continue
        name = str(d.get("name") or d.get("departmentName") or "").strip()
        if not name:
            continue
        college = str(d.get("college") or d.get("collegeName") or "").strip()
        items.append(
            {
                "name": name,
                "college": college,
                "contact": contact_by_name.get(name),
            }
        )
    if items:
        await _cache_set(cache_key, items, _TTL_DEPARTMENTS)
    return items


async def get_recent_council_notice_items(
    limit: int = 10,
    http_client: Optional[httpx.AsyncClient] = None,
) -> List[Dict[str, str]]:
    """총학생회 공지 최신 목록(id, title, content, url, createDate)을 Redis 캐시로 조회한다."""
    cache_key = "proactive:portal:council_notice_items:v1"
    cached = await _cache_get(cache_key)
    if isinstance(cached, list):
        return cached[:limit]

    data = await _fetch_json(
        "/api/councilNotices",
        params={"sort": "date", "page": 1},
        http_client=http_client,
    )
    rows = data.get("contents") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return []

    items: List[Dict[str, str]] = []
    for r in rows[:limit]:
        if not isinstance(r, dict):
            continue
        title = str(r.get("title") or "").strip()
        if not title:
            continue
        nid = r.get("id")
        raw_url = str(r.get("url") or "").strip()
        items.append(
            {
                "id": str(nid) if nid is not None else "",
                "title": title[:200],
                "content": str(r.get("content") or title)[:800],
                "url": raw_url if raw_url.startswith(("https://", "http://")) else "",
                "createDate": str(r.get("createDate") or r.get("date") or "").strip()[:16],
            }
        )
    if items:
        await _cache_set(cache_key, items, _TTL_COUNCIL)
    return items[:limit]


async def get_recent_council_notices(
    limit: int = 10,
    http_client: Optional[httpx.AsyncClient] = None,
) -> List[RawNotice]:
    """총학생회 공지 최신 글을 RawNotice 리스트로 변환한다."""
    cache_key = "proactive:portal:council_notices"
    cached = await _cache_get(cache_key)
    if isinstance(cached, list):
        return [RawNotice(**row) for row in cached[:limit]]

    data = await _fetch_json(
        "/api/councilNotices",
        params={"sort": "date", "page": 1},
        http_client=http_client,
    )
    rows = data.get("contents") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return []

    raw_items: List[Dict[str, Any]] = []
    for r in rows[:limit]:
        if not isinstance(r, dict):
            continue
        nid = r.get("id")
        title = str(r.get("title") or "").strip()
        if not title:
            continue
        raw_url = str(r.get("url") or "").strip()
        public_url = raw_url if raw_url.startswith(("https://", "http://")) else (
            f"https://www.inu.ac.kr/inu/index.do" if not nid else f"https://intip.inuappcenter.kr/board/council/{nid}"
        )
        raw_items.append(
            {
                "title": title[:300],
                "url": public_url,
                "body": str(r.get("content") or title)[:4000],
                "source": "council",
                "category": "EXTRACURRICULAR",
            }
        )
    if raw_items:
        await _cache_set(cache_key, raw_items, _TTL_COUNCIL)
    return [RawNotice(**row) for row in raw_items]


_DATE_PARSE_RE = re.compile(r"(\d{4})\D+(\d{1,2})\D+(\d{1,2})")


def _parse_notice_date(raw: str) -> Optional[datetime]:
    m = _DATE_PARSE_RE.search(raw or "")
    if not m:
        return None
    try:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=KST)
    except ValueError:
        return None


async def get_recent_portal_notices(
    limit: int = 12,
    days: int = 10,
    now_kst: Optional[datetime] = None,
    http_client: Optional[httpx.AsyncClient] = None,
) -> List[Dict[str, str]]:
    """포털 학교 공지 최신 목록(/api/notices)을 Redis 캐시로 조회하고 기준일·days 필터를 적용한다."""
    local = now_kst or datetime.now(KST)
    local = local.astimezone(KST) if local.tzinfo else local.replace(tzinfo=KST)
    cache_key = f"proactive:portal:notices:raw:v2:{local.date().isoformat()}"
    cached = await _cache_get(cache_key)

    if isinstance(cached, list):
        raw_items = cached
    else:
        data = await _fetch_json(
            "/api/notices",
            params={"sort": "date", "page": 1},
            http_client=http_client,
        )
        rows = data.get("contents") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            return []

        raw_items = []
        seen_titles: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            title = str(row.get("title") or "").strip()
            if not title or title in seen_titles:
                continue
            raw_date = str(row.get("createDate") or row.get("date") or "").strip()
            parsed_dt = _parse_notice_date(raw_date)
            if parsed_dt is None:
                continue
            seen_titles.add(title)
            raw_items.append(
                {
                    "id": str(row.get("id") or ""),
                    "category": str(row.get("category") or "").strip(),
                    "title": title[:140],
                    "createDate": parsed_dt.date().isoformat(),
                    "writer": str(row.get("writer") or "").strip()[:60],
                    "url": str(row.get("url") or "").strip(),
                    "description": str(row.get("description") or "")[:600],
                }
            )
        if raw_items:
            await _cache_set(cache_key, raw_items, _TTL_COUNCIL)

    cutoff_iso = (local.date() - timedelta(days=days)).isoformat()
    filtered = [item for item in raw_items if str(item.get("createDate") or "") >= cutoff_iso]
    return filtered[:limit]


async def get_recent_portal_raw_notices(
    limit: int = 15,
    days: int = 4,
    now_kst: Optional[datetime] = None,
    http_client: Optional[httpx.AsyncClient] = None,
) -> List[RawNotice]:
    """본교 대표 공지(/api/notices)를 선톡 엔진 투입용 RawNotice(source='inu_main') 리스트로 변환한다."""
    items = await get_recent_portal_notices(limit=limit, days=days, now_kst=now_kst, http_client=http_client)
    out: List[RawNotice] = []
    for item in items:
        title = clean_notice_title(str(item.get("title") or ""))[:300]
        if not title:
            continue
        raw_url = str(item.get("url") or "").strip()
        nid = str(item.get("id") or "").strip()
        public_url = raw_url if raw_url.startswith(("https://", "http://")) else (
            f"https://www.inu.ac.kr/bbs/inu/notice/{nid}" if nid else "https://www.inu.ac.kr/inu/index.do"
        )
        raw_cat = str(item.get("category") or "").strip()
        desc = str(item.get("description") or "").strip()
        body = f"[{raw_cat}] {desc}".strip() if (raw_cat and desc) else (desc or title)
        out.append(
            RawNotice(
                title=title,
                url=public_url[:600],
                body=body[:4000],
                source="inu_main",
                department=None,
                category=raw_cat or None,
            )
        )
    return out
