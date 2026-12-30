"""
인천대학교 도메인 특화 자동 사이트맵 저장소 (SiteMenuMap)

로그인 뒤 핵심 도메인(starinu, lib, erp, lms 등)에서 관측된 [사이트 메뉴] 링크를
비식별·정규화·교차검증(K >= 2 또는 ERP 고정 메뉴코드) 후 Redis Hash에 덮어써(Upsert)
다음 탐색에서 직행 URL로 바로 이동할 수 있게 한다.

용량·보안 원칙:
- 질문별 누적이 아니라 (host, normalized_url) 키로 덮어쓴다.
- 호스트당 최대 MAX_MENUS_PER_HOST(120)개, 60일 미관측 만료.
- 개별 게시글·학번·세션 토큰·임의 쿼리 파라미터는 저장하지 않는다.
- observer_id는 sha256 해시 앞 12자만 보관하며 원문 사용자 식별자를 남기지 않는다.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from app.core.logging import logger
from app.core.redis_client import redis_manager

SITEMAP_KEY_PREFIX = "inu_agent:sitemap:"
MAX_MENUS_PER_HOST = 120
STALE_TTL_SECONDS = 60 * 86400
HOST_CACHE_TTL_SECONDS = 60.0
MIN_OBSERVERS_TO_VERIFY = 2
MAX_OBSERVERS_KEPT = 5
FAIL_DROP_THRESHOLD = 2
DEPRECATED_CAMPUS_HOSTS = frozenset({"cyber.inu.ac.kr", "sugang.inu.ac.kr"})

_SAFE_QUERY_KEYS = frozenset({"url", "menuId", "pgmId", "paramStart"})
_FIXED_ERP_MENU_RE = re.compile(r"^menu=M\d{5,7}$")
_VOLATILE_PATH_RE = re.compile(
    r"artclView|/bulletins/|boardView|/view\.do\b|/bbs/[^/]+/\d+/\d+|/\d{6,}(?:/|$)",
    re.I,
)
_TOKEN_PARAM_RE = re.compile(r"(token|auth|session|jsessionid|ticket|sid|pw|pass)", re.I)
_PII_LABEL_RE = re.compile(
    r"(\b(?:19|20)\d{7}\b|01[016789]-?\d{3,4}-?\d{4}|\S+@\S+\.\S+|님\b)",
)
_STUDENT_ID_IN_URL_RE = re.compile(r"\b(?:19|20)\d{7,9}\b")


def _observer_hash(seed: str) -> str:
    raw = (seed or "anon").strip() or "anon"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _host_key(url: str) -> str:
    parsed = urlparse(str(url or "").strip())
    return (parsed.hostname or "").strip().lower().rstrip(".")


def _is_inu_host(host: str) -> bool:
    return host == "inu.ac.kr" or host.endswith(".inu.ac.kr")


def normalize_menu_url(raw_url: str) -> Optional[str]:
    """메뉴 URL을 안전한 직행 URL로 정규화한다. 개인·휘발성·외부 URL은 None."""
    url = str(raw_url or "").strip()
    if not url or url.startswith(("#", "javascript:", "mailto:", "tel:")):
        return None
    if _VOLATILE_PATH_RE.search(url) or _STUDENT_ID_IN_URL_RE.search(url):
        return None
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if parsed.scheme not in ("http", "https") or not _is_inu_host(host) or host in DEPRECATED_CAMPUS_HOSTS:
        return None
    netloc = f"{host}:{parsed.port}" if parsed.port and parsed.port not in (80, 443) else host
    path = parsed.path or "/"
    if len(path) > 180 or _VOLATILE_PATH_RE.search(path):
        return None

    safe_params: List[Tuple[str, str]] = []
    for k, v in parse_qsl(parsed.query, keep_blank_values=False):
        if _TOKEN_PARAM_RE.search(k) or _TOKEN_PARAM_RE.search(v):
            return None
        if _STUDENT_ID_IN_URL_RE.search(v):
            return None
        if k in _SAFE_QUERY_KEYS:
            if k == "url":
                v_clean = v.strip()
                if _VOLATILE_PATH_RE.search(v_clean) or _STUDENT_ID_IN_URL_RE.search(v_clean):
                    return None
                if v_clean.startswith("/") and not v_clean.startswith("//"):
                    pass
                else:
                    try:
                        vp = urlparse(v_clean)
                        vhost = (vp.hostname or "").strip().lower().rstrip(".")
                        if vp.scheme not in ("http", "https") or not _is_inu_host(vhost):
                            return None
                    except ValueError:
                        return None
            safe_params.append((k, v))
    query = urlencode(sorted(safe_params))

    fragment = ""
    raw_frag = (parsed.fragment or "").strip()
    if _FIXED_ERP_MENU_RE.match(raw_frag):
        fragment = raw_frag
    elif raw_frag.startswith("menu=M"):
        head = raw_frag.split("&", 1)[0]
        if _FIXED_ERP_MENU_RE.match(head):
            fragment = head

    return urlunparse((parsed.scheme, netloc, path, "", query, fragment))


def _sanitize_label(raw_label: str) -> Optional[str]:
    label = re.sub(r"\s+", " ", str(raw_label or "")).strip()
    if len(label) < 2 or len(label) > 50:
        return None
    if _PII_LABEL_RE.search(label):
        return None
    if label.lower() in ("로그인", "로그아웃", "logout", "home", "홈", "닫기", "뒤로가기", "메뉴"):
        return None
    return label


class SiteMenuMap:
    def __init__(self) -> None:
        self._cache: Dict[str, Tuple[float, Dict[str, Dict[str, Any]]]] = {}
        self._local_fallback: Dict[str, Dict[str, Dict[str, Any]]] = {}

    def invalidate(self, host: Optional[str] = None) -> None:
        if host:
            self._cache.pop(host.lower(), None)
        else:
            self._cache.clear()

    async def _load_host(self, host: str) -> Dict[str, Dict[str, Any]]:
        now = time.time()
        cached = self._cache.get(host)
        if cached and cached[0] > now:
            return cached[1]
        entries: Dict[str, Dict[str, Any]] = {}
        r = await redis_manager.get_client()
        if r is not None:
            try:
                raw_map = await r.hgetall(f"{SITEMAP_KEY_PREFIX}{host}")
                for k, v in raw_map.items():
                    try:
                        parsed = json.loads(v)
                        if isinstance(parsed, dict):
                            entries[str(k)] = parsed
                    except (TypeError, ValueError):
                        continue
                self._cache[host] = (now + HOST_CACHE_TTL_SECONDS, entries)
                return entries
            except Exception as exc:
                logger.debug(f"[SiteMenuMap] redis load failed host={host} ({type(exc).__name__})")
                return dict(self._local_fallback.get(host) or {})
        else:
            return dict(self._local_fallback.get(host) or {})

    async def _save_host_updates(
        self,
        host: str,
        updates: Dict[str, Dict[str, Any]],
        deletes: List[str],
    ) -> None:
        if not updates and not deletes:
            return
        r = await redis_manager.get_client()
        if r is not None:
            key = f"{SITEMAP_KEY_PREFIX}{host}"
            try:
                if updates:
                    await r.hset(key, mapping={k: json.dumps(v, ensure_ascii=False) for k, v in updates.items()})
                if deletes:
                    await r.hdel(key, *deletes)
                await r.expire(key, STALE_TTL_SECONDS)
            except Exception as exc:
                logger.debug(f"[SiteMenuMap] redis write failed host={host} ({type(exc).__name__})")
                bucket = self._local_fallback.setdefault(host, {})
                bucket.update(updates)
                for dk in deletes:
                    bucket.pop(dk, None)
        else:
            bucket = self._local_fallback.setdefault(host, {})
            bucket.update(updates)
            for dk in deletes:
                bucket.pop(dk, None)
        self.invalidate(host)

    async def ingest_snapshot_menus(
        self,
        page_url: str,
        elements: List[Dict[str, Any]],
        observer_seed: str = "",
    ) -> int:
        """스냅샷 요소 중 nav 메뉴/ERP 고정 메뉴 링크를 정규화해 호스트별 사이트맵에 반영한다."""
        if not elements:
            return 0
        obs = _observer_hash(observer_seed)
        now = time.time()
        by_host: Dict[str, List[Tuple[str, str, bool]]] = {}

        for el in elements:
            if not isinstance(el, dict):
                continue
            href = str(el.get("href") or "").strip()
            if not href:
                continue
            is_nav = bool(el.get("nav"))
            is_erp_menu = "#menu=M" in href
            if not (is_nav or is_erp_menu):
                continue
            norm = normalize_menu_url(href)
            if not norm:
                continue
            label = _sanitize_label(str(el.get("name") or ""))
            if not label:
                continue
            host = _host_key(norm)
            if not _is_inu_host(host):
                continue
            by_host.setdefault(host, []).append((norm, label, is_erp_menu))

        if not by_host:
            return 0

        total_saved = 0
        for host, candidates in by_host.items():
            existing = dict(await self._load_host(host))
            updates: Dict[str, Dict[str, Any]] = {}
            deletes: List[str] = []

            for norm, label, is_erp_menu in candidates:
                cur = dict(existing.get(norm) or {})
                observers = list(cur.get("observers") or [])
                if obs not in observers:
                    observers = (observers + [obs])[-MAX_OBSERVERS_KEPT:]
                verified = bool(is_erp_menu or len(observers) >= MIN_OBSERVERS_TO_VERIFY or cur.get("verified"))
                preserved_label = str(cur["label"]) if cur.get("verified") and cur.get("label") else label
                entry = {
                    "url": norm,
                    "label": preserved_label,
                    "observers": observers,
                    "verified": verified,
                    "seen_count": int(cur.get("seen_count") or 0) + 1,
                    "fail_count": int(cur.get("fail_count") or 0),
                    "last_seen_at": now,
                }
                existing[norm] = entry
                updates[norm] = entry
                total_saved += 1

            # 60일 미관측 항목 만료
            cutoff = now - STALE_TTL_SECONDS
            for k, v in list(existing.items()):
                if float(v.get("last_seen_at") or 0) < cutoff:
                    existing.pop(k, None)
                    updates.pop(k, None)
                    deletes.append(k)

            # 호스트당 상한 초과 시 미검증·오래된 순 정리
            if len(existing) > MAX_MENUS_PER_HOST:
                victims = sorted(
                    existing.items(),
                    key=lambda kv: (bool(kv[1].get("verified")), float(kv[1].get("last_seen_at") or 0)),
                )[: len(existing) - MAX_MENUS_PER_HOST]
                for vk, _ in victims:
                    existing.pop(vk, None)
                    updates.pop(vk, None)
                    deletes.append(vk)

            await self._save_host_updates(host, updates, deletes)
        return total_saved

    async def record_url_failure(self, raw_url: str) -> None:
        """404 또는 not-found로 떨어진 URL의 실패 횟수를 늘리고 임계치 초과 시 제거한다."""
        norm = normalize_menu_url(raw_url)
        if not norm:
            return
        host = _host_key(norm)
        if not _is_inu_host(host):
            return
        existing = await self._load_host(host)
        cur = existing.get(norm)
        if not cur:
            return
        fails = int(cur.get("fail_count") or 0) + 1
        if fails >= FAIL_DROP_THRESHOLD:
            await self._save_host_updates(host, {}, [norm])
            logger.info(f"[SiteMenuMap] dropped stale menu url={norm} after {fails} failures")
        else:
            updated = {**cur, "fail_count": fails}
            await self._save_host_updates(host, {norm: updated}, [])

    async def lookup_menus(
        self,
        hosts: List[str],
        query: str = "",
        limit: int = 10,
    ) -> List[Dict[str, str]]:
        """검증 완료(K>=2 또는 ERP 고정 메뉴코드) 메뉴 중 질의와 관련 높은 직행 URL을 돌려준다."""
        now = time.time()
        cutoff = now - STALE_TTL_SECONDS
        q_tokens = [t for t in re.findall(r"[a-z0-9가-힣]{2,}", (query or "").lower())]
        scored: List[Tuple[int, int, Dict[str, str]]] = []
        seen_urls = set()

        for raw_host in hosts:
            host = str(raw_host or "").strip().lower().rstrip(".")
            if not _is_inu_host(host):
                continue
            entries = await self._load_host(host)
            for norm, item in entries.items():
                if norm in seen_urls:
                    continue
                if not item.get("verified"):
                    continue
                if int(item.get("fail_count") or 0) >= FAIL_DROP_THRESHOLD:
                    continue
                if float(item.get("last_seen_at") or 0) < cutoff:
                    continue
                label = str(item.get("label") or "").strip()
                if not label:
                    continue
                hay = f"{label} {norm}".lower()
                overlap = sum(1 for tok in q_tokens if tok in hay) if q_tokens else 0
                seen = int(item.get("seen_count") or 1)
                scored.append((overlap, seen, {"label": label, "url": norm}))
                seen_urls.add(norm)

        scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
        return [item for _, _, item in scored[:limit]]


site_menu_map = SiteMenuMap()
