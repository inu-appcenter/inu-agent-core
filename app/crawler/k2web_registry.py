"""인천대학교 K2Web CMS site_key 표준 소유 호스트 및 학과·대학원 역매핑 레지스트리."""
from __future__ import annotations

import re
from typing import Dict, Optional
from urllib.parse import urlparse

from app.agent.campus_sites import DEPT_SITES

_K2_BBS_SLUG_RE = re.compile(r"^/bbs/([a-zA-Z][a-zA-Z0-9_-]*)(?:/|$)")
_K2_SITES_SLUG_RE = re.compile(r"^/sites/([a-zA-Z][a-zA-Z0-9_-]*)(?:/|$)")
_K2_PAGE_SLUG_RE = re.compile(
    r"^/([a-zA-Z][a-zA-Z0-9_-]*)/(?:index|main|subview|\d+/subview)\.do$",
    re.IGNORECASE,
)
_NON_SITE_SLUGS = frozenset({"bbs", "sites", "common", "user", "ext", "web", "enpass", "sso"})

GRAD_K2WEB_SLUGS = frozenset({
    "grad",
    "grad_eng",
    "gradpadm",
    "gradpadm_eng",
    "dept",
    "edugrad",
    "information",
    "industry",
    "business",
    "business_eng",
    "cul",
})

WWW_OWNED_SLUGS = frozenset({
    "inu",
    "inu_eng",
    "ipsi",
    "dorm",
    "dorm_eng",
    "global",
    "global_eng",
    "liberaledu",
    "lang",
    "itcenter",
    "startup",
    "serve",
    "inusports",
    "nas",
    "nas_eng",
})

_FAMILY_SUBDOMAIN_LABELS = (
    "job",
    "ctl",
    "intern",
    "service",
    "isc",
    "icee",
    "lib",
    "safetylabs",
)

# 호스트명 서브라벨과 실제 K2Web site_key가 다른 학과·기관·대학원 명시 매핑
_EXPLICIT_SLUG_TO_HOST: Dict[str, str] = {
    "isis": "cse.inu.ac.kr",
    "isis_eng": "cse.inu.ac.kr",
    "engineeringlife": "bioeng.inu.ac.kr",
    "engineeringlife_eng": "bioeng.inu.ac.kr",
    "meca": "bio-robot.inu.ac.kr",
    "meca_eng": "bio-robot.inu.ac.kr",
    "lis_eng": "cls.inu.ac.kr",
    "socialwelfare_eng": "dsw.inu.ac.kr",
    "electron": "ee.inu.ac.kr",
    "ee_eng": "ee.inu.ac.kr",
    "echeme_eng": "energy.inu.ac.kr",
    "ui": "english.inu.ac.kr",
    "ui_eng": "english.inu.ac.kr",
    "enggerman": "german.inu.ac.kr",
    "uichina_eng": "inuchina.inu.ac.kr",
    "uifrance_eng": "inufrance.inu.ac.kr",
    "inukli": "isc.inu.ac.kr",
    "isu": "math.inu.ac.kr",
    "math_eng": "math.inu.ac.kr",
    "edumath": "mathedu.inu.ac.kr",
    "edumath_eng": "mathedu.inu.ac.kr",
    "nano_eng": "nanobio.inu.ac.kr",
    "shinbang": "newdays.inu.ac.kr",
    "newdays_eng": "newdays.inu.ac.kr",
    "ucv": "scity.inu.ac.kr",
    "ucv_eng": "scity.inu.ac.kr",
    "uijapan_eng": "unjapan.inu.ac.kr",
    "grad": "grad.inu.ac.kr",
    "grad_eng": "grad.inu.ac.kr",
    "gradpadm": "gradpadm.inu.ac.kr",
    "gradpadm_eng": "gradpadm.inu.ac.kr",
    "dept": "dept.inu.ac.kr",
    "edugrad": "dept.inu.ac.kr",
    "information": "information.inu.ac.kr",
    "industry": "industry.inu.ac.kr",
    "business": "business.inu.ac.kr",
    "business_eng": "business.inu.ac.kr",
    "cul": "cul.inu.ac.kr",
    "it": "it.inu.ac.kr",
}

# 복수 전공이 한 호스트를 공유하는 학과의 대표 학과명(부분 문자열 매칭 호환)
_HOST_DEPT_OVERRIDES: Dict[str, str] = {
    "archi.inu.ac.kr": "도시건축학부",
    "clis.inu.ac.kr": "자유전공학부",
}


def _build_registries() -> tuple[Dict[str, str], Dict[str, str]]:
    slug_to_host: Dict[str, str] = {}
    host_to_dept: Dict[str, str] = dict(_HOST_DEPT_OVERRIDES)

    for slug in WWW_OWNED_SLUGS:
        slug_to_host[slug] = "www.inu.ac.kr"

    for label in _FAMILY_SUBDOMAIN_LABELS:
        host = f"{label}.inu.ac.kr"
        slug_to_host[label] = host
        slug_to_host[f"{label}_eng"] = host

    for name, raw_url in DEPT_SITES:
        parsed = urlparse(raw_url)
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        if not host or not host.endswith(".inu.ac.kr"):
            continue
        if host == "www.inu.ac.kr":
            continue
        host_to_dept.setdefault(host, name)
        sub_label = host[:-len(".inu.ac.kr")]
        if sub_label and "." not in sub_label:
            slug_to_host.setdefault(sub_label, host)
            slug_to_host.setdefault(f"{sub_label}_eng", host)

    for slug, host in _EXPLICIT_SLUG_TO_HOST.items():
        slug_to_host[slug.lower()] = host.lower()

    return slug_to_host, host_to_dept


K2WEB_SLUG_TO_CANONICAL_HOST, _HOST_TO_DEPT_NAME = _build_registries()

_SPECIAL_SLUG_DEPT_NAME: Dict[str, str] = {
    "nas": "동북아국제통상전공",
    "nas_eng": "동북아국제통상전공",
}


def extract_k2web_slug(url_or_path: str) -> Optional[str]:
    """URL 또는 경로에서 K2Web site_key 슬러그를 소문자로 추출한다."""
    if not url_or_path or not isinstance(url_or_path, str):
        return None
    raw = url_or_path.strip()
    if "://" in raw:
        path = urlparse(raw).path or "/"
    else:
        path = raw.split("?", 1)[0].split("#", 1)[0]
    if not path.startswith("/"):
        path = "/" + path

    m = _K2_BBS_SLUG_RE.match(path) or _K2_SITES_SLUG_RE.match(path) or _K2_PAGE_SLUG_RE.match(path)
    if not m:
        return None
    slug = m.group(1).strip().lower()
    if not slug or slug in _NON_SITE_SLUGS or slug == "board.php":
        return None
    return slug


def resolve_canonical_k2web_host(slug: str) -> Optional[str]:
    """K2Web site_key에 대응하는 표준 소유 호스트를 반환한다."""
    if not slug:
        return None
    return K2WEB_SLUG_TO_CANONICAL_HOST.get(slug.strip().lower())


def is_k2web_slug_owned_by_host(slug: str, host: str) -> bool:
    """특정 호스트가 해당 K2Web site_key의 소유자인지 판정한다."""
    if not slug or not host:
        return False
    s = slug.strip().lower()
    h = host.strip().lower().rstrip(".")
    canonical = resolve_canonical_k2web_host(s)

    if h == "www.inu.ac.kr":
        return s in WWW_OWNED_SLUGS or canonical in (None, "www.inu.ac.kr")

    if canonical is not None and canonical == h:
        return True

    if h.endswith(".inu.ac.kr"):
        sub_label = h[:-len(".inu.ac.kr")]
        if sub_label and "." not in sub_label and s in (sub_label, f"{sub_label}_eng"):
            return True

    return False


def resolve_k2web_department(url_or_path: str) -> Optional[str]:
    """URL 경로의 K2Web site_key가 학과 사이트 소속이면 학과명을 반환한다."""
    slug = extract_k2web_slug(url_or_path)
    if not slug or slug in GRAD_K2WEB_SLUGS:
        return None
    if slug in _SPECIAL_SLUG_DEPT_NAME:
        return _SPECIAL_SLUG_DEPT_NAME[slug]
    canonical_host = resolve_canonical_k2web_host(slug)
    if not canonical_host or canonical_host == "www.inu.ac.kr":
        return None
    return _HOST_TO_DEPT_NAME.get(canonical_host)


def is_grad_or_ipsi_url(url_or_path: str) -> Optional[str]:
    """URL이 대학원('grad') 또는 입학처('ipsi') 소속인지 판정한다."""
    if not url_or_path or not isinstance(url_or_path, str):
        return None
    raw = url_or_path.strip()
    if "://" in raw:
        parsed = urlparse(raw)
        host = (parsed.hostname or "").strip().lower()
        path = (parsed.path or "/").lower()
    else:
        host = ""
        path = raw.split("?", 1)[0].split("#", 1)[0].lower()

    slug = extract_k2web_slug(path)
    if slug in GRAD_K2WEB_SLUGS or host in ("grad.inu.ac.kr", "gradpadm.inu.ac.kr"):
        return "grad"
    if slug == "ipsi" or path == "/ipsi" or path.startswith("/ipsi/"):
        return "ipsi"
    return None
