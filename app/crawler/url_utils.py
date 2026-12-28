"""URL 정규화, 해싱, 전역 차단 판정 및 사이트 최장 일치 매칭."""
from __future__ import annotations

import hashlib
import re
from typing import Iterable, Optional, Sequence
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

from app.crawler.k2web_registry import (
    extract_k2web_slug,
    is_k2web_slug_owned_by_host,
    resolve_canonical_k2web_host,
)
from app.db.crawl_models import CrawlSite

_STRIP_QUERY_KEYS = frozenset({
    "layout",
    "fbclid",
    "gclid",
    "ref",
    "from",
})
_STRIP_QUERY_PREFIXES = ("utm_", "srch")
_GNUBOARD_LIST_QUERY_KEYS = frozenset({"sst", "sod", "sop", "sfl", "stx"})
_JSESSIONID_RE = re.compile(r";jsessionid=[^/?#]*", re.IGNORECASE)
_DOUBLE_DO_RE = re.compile(r"\.\.do\b", re.IGNORECASE)
_MULTI_SLASH_RE = re.compile(r"/{2,}")

_DENIED_HOSTS = frozenset({
    "portal.inu.ac.kr",
    "erp.inu.ac.kr",
    "lms.inu.ac.kr",
    "mail.inu.ac.kr",
    "webmail.inu.ac.kr",
})

_DENIED_PATH_MARKERS = (
    "/login.face",
    "/enpass/login",
    "/sso/login",
    "/login.do",
    "/user/login",
    "/search/tot",
    "/pyxis-api/",
    "/view_image.php",
    "/download.php",
    "/download.do",
    "/filedown.do",
    "/rsslist",
    "/rss.do",
    "/rss.xml",
    "/bbs/inu/",  # 본교 대표 공지는 AppCenter-AI-Server 코어 RAG(search_knowledge) 담당
)

_BINARY_EXTENSIONS = (
    ".pdf", ".hwp", ".hwpx", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".zip", ".rar", ".7z", ".tar", ".gz",
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico", ".bmp",
    ".mp3", ".mp4", ".avi", ".mov", ".wmv", ".wav",
    ".css", ".js", ".json", ".woff", ".woff2", ".ttf", ".eot",
)

_CALENDAR_QUERY_KEYS = frozenset({"year", "month", "day", "calyear", "calmonth", "date", "startdate", "enddate"})


def canonicalize_url(raw_url: str, base_url: Optional[str] = None) -> Optional[str]:
    """URL을 정규화해 중복 수집을 줄인다. http/https가 아니거나 잘못된 URL이면 None을 돌려준다."""
    if not raw_url or not isinstance(raw_url, str):
        return None
    candidate = raw_url.strip()
    if not candidate or candidate.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
        return None
    if base_url:
        candidate = urljoin(base_url, candidate)
    try:
        parsed = urlparse(candidate)
    except ValueError:
        return None

    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        return None

    port = parsed.port
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{hostname}:{port}"
    else:
        netloc = hostname

    path = _JSESSIONID_RE.sub("", parsed.path or "/")
    path = _DOUBLE_DO_RE.sub(".do", path)
    path = _MULTI_SLASH_RE.sub("/", path)
    if not path.startswith("/"):
        path = "/" + path
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")

    # K2Web 공유 WAS 교차 호스트 복제 방지: site_key의 표준 소유 호스트로 재작성
    if hostname == "inu.ac.kr" or hostname.endswith(".inu.ac.kr"):
        slug = extract_k2web_slug(path)
        if slug:
            owner_host = resolve_canonical_k2web_host(slug)
            if owner_host and owner_host != hostname:
                hostname = owner_host
                netloc = owner_host
                scheme = "https"

    raw_params = parse_qsl(parsed.query, keep_blank_values=False)
    is_gnuboard = path.lower().endswith("/bbs/board.php")
    has_wr_id = is_gnuboard and any(k.lower() == "wr_id" and v.strip() for k, v in raw_params)

    kept_params = []
    for key, value in raw_params:
        kl = key.lower()
        if kl == "jsessionid" or kl in _STRIP_QUERY_KEYS:
            continue
        if any(kl.startswith(prefix) for prefix in _STRIP_QUERY_PREFIXES):
            continue
        if is_gnuboard and kl in _GNUBOARD_LIST_QUERY_KEYS:
            continue
        if has_wr_id and kl == "page":
            continue
        kept_params.append((key, value))
    kept_params.sort(key=lambda kv: (kv[0], kv[1]))
    query = urlencode(kept_params, doseq=True)

    return urlunparse((scheme, netloc, path, "", query, ""))


def hash_url(canonical_url: str) -> str:
    return hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()


def normalize_host(url_or_host: str) -> str:
    raw = (url_or_host or "").strip().lower()
    if "://" in raw:
        parsed = urlparse(raw)
        return (parsed.hostname or "").strip().lower().rstrip(".")
    return raw.split("/")[0].split(":")[0].rstrip(".")


def is_binary_url(url: str) -> bool:
    path = (urlparse(url).path or "").lower()
    return path.endswith(_BINARY_EXTENSIONS)


def is_globally_denied(url: str) -> bool:
    """로그인·개인화 시스템, 본교 대표 공지 중복, OPAC, 캘린더 무한 날짜, 바이너리 URL을 차단한다."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    path_lower = (parsed.path or "").lower()

    if host in _DENIED_HOSTS:
        return True
    if any(marker in path_lower for marker in _DENIED_PATH_MARKERS):
        return True
    if is_binary_url(url):
        return True

    query_keys = {k.lower() for k, _ in parse_qsl(parsed.query)}
    if len(query_keys & _CALENDAR_QUERY_KEYS) >= 2 and ("cal" in path_lower or "schdul" in path_lower or "calendar" in path_lower):
        return True

    return False


def matches_patterns(url: str, patterns: Iterable[str]) -> bool:
    low = url.lower()
    return any(p.lower() in low for p in patterns if p)


def match_site(url: str, sites: Sequence[CrawlSite], *, enabled_only: bool = True) -> Optional[CrawlSite]:
    """(host, path_prefix) 최장 일치로 URL이 속한 CrawlSite를 반환한다."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    path = parsed.path or "/"
    if not host:
        return None

    best: Optional[CrawlSite] = None
    best_len = -1
    k2_slug = extract_k2web_slug(path)
    k2_owner_host = resolve_canonical_k2web_host(k2_slug) if k2_slug else None
    for site in sites:
        if enabled_only and not site.enabled:
            continue
        site_host = (site.host or "").strip().lower().rstrip(".")
        if site_host != host:
            continue
        if k2_slug:
            if site_host != "www.inu.ac.kr" and not is_k2web_slug_owned_by_host(k2_slug, site_host):
                continue
            if site_host == "www.inu.ac.kr" and k2_owner_host and k2_owner_host != "www.inu.ac.kr":
                continue
        prefix = (site.path_prefix or "").strip().rstrip("/")
        if prefix:
            matched = path == prefix or path.startswith(prefix + "/")
            if not matched and prefix.startswith("/sites/"):
                slug = prefix[len("/sites/") :].strip("/")
                if slug and "/" not in slug:
                    matched = (
                        path == f"/{slug}"
                        or path.startswith(f"/{slug}/")
                        or path.startswith(f"/bbs/{slug}/")
                    )
            elif not matched:
                slug = prefix.strip("/")
                if slug and "/" not in slug:
                    matched = path.startswith(f"/bbs/{slug}/")
            if not matched:
                continue
        if len(prefix) > best_len:
            best = site
            best_len = len(prefix)

    if best is None:
        return None
    if best.deny_patterns and matches_patterns(url, best.deny_patterns):
        return None
    if best.allow_patterns and not matches_patterns(url, best.allow_patterns):
        return None
    return best


def is_inu_subdomain(host: str) -> bool:
    h = (host or "").strip().lower().rstrip(".")
    return h == "inu.ac.kr" or h.endswith(".inu.ac.kr")


def make_discovered_site_id(host: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", host.lower().replace(".inu.ac.kr", "")).strip("_")
    slug = slug[:48] if slug else hashlib.sha1(host.encode("utf-8")).hexdigest()[:12]
    return f"disc_{slug}"
