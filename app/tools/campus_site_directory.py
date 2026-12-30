"""
INU Site Directory Tool
Provides a declarative map of official Incheon National University websites,
their capabilities, authentication requirements, and fast-path tool mappings.
"""
from pathlib import Path
from typing import Any, Dict, List, Optional
import json
import re

from app.core.logging import logger
from app.tools.base import BaseTool

_SITES_JSON_PATH = Path(__file__).parent / "campus_sites.json"


_GENERIC_SUBTOKEN_STOP = frozenset({
    "연구", "연구실", "실험실", "강의실", "사무실", "행정실", "학생", "교수", "학교", "대학",
    "센터", "본부", "시스템", "지원", "안내", "교육", "관리", "신청", "조회", "확인", "예약",
})


def _matches_proximity_phrase(q_lower: str, kw: str, max_gap: int = 4) -> bool:
    """공백 포함 키워드(예: '강의실 예약')가 문장 경계 없이 max_gap자 이내 순서대로 인접 등장하는지 판별한다."""
    parts = [p for p in kw.split() if p]
    if len(parts) < 2:
        return bool(parts and parts[0] in q_lower)
    pattern = rf"[^?.!,\n]{{0,{max_gap}}}".join(re.escape(p) for p in parts)
    return bool(re.search(pattern, q_lower))


def _score_site_for_query(site: Dict[str, Any], q_lower: str, tokens: List[str]) -> int:
    score = 0
    sid = str(site.get("site_id") or "").lower()
    name = str(site.get("name") or "").lower()
    desc = str(site.get("description") or "").lower()
    keywords = [str(k).lower() for k in site.get("keywords", [])]
    if sid and len(sid) >= 3 and sid in q_lower:
        score += 15
    for kw in keywords:
        if len(kw) < 2:
            continue
        if " " in kw:
            if _matches_proximity_phrase(q_lower, kw):
                score += 10
        elif kw in q_lower:
            score += 10
        elif any(
            (tok in kw or kw in tok)
            for tok in tokens
            if tok not in _GENERIC_SUBTOKEN_STOP and len(tok) >= 2
        ):
            score += 4
    for tok in tokens:
        if tok in _GENERIC_SUBTOKEN_STOP:
            continue
        if tok in name:
            score += 5
        if tok in desc:
            score += 2
    return score


class CampusSiteDirectoryTool(BaseTool):
    name: str = "lookup_campus_sites"
    description: str = (
        "인천대학교 공식 사이트 지도(STARinU 비교과/마일리지, 취업경력개발원, 국제교류원, "
        "생활원, 도서관, 입학처, 대학원 등)에서 질문에 맞는 사이트 URL, 인증 방식(공개/포털SSO), "
        "진입 경로를 조회합니다."
    )
    category: str = "CAMPUS_BROWSE"

    _cached_sites: Optional[List[Dict[str, Any]]] = None

    @classmethod
    def _build_unified_sites(cls, core_sites: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """핵심 10개 사이트 + 패밀리/대학원 시드 + 학과 64곳(약칭 포함) + 학칙/공간예약 시스템을 통합한다."""
        from urllib.parse import urlparse

        from app.agent.campus_sites import DEPT_SITES, _SHORT_NAMES, _aliases
        from app.crawler.seeds import _FAMILY_AND_GRAD_SEEDS

        merged: List[Dict[str, Any]] = []
        seen_ids: set[str] = set()
        seen_host_prefix: set[tuple[str, str]] = set()

        def _register_entry(entry: Dict[str, Any], host_override: str = "", path_prefix: str = "") -> None:
            sid = str(entry.get("site_id") or "").strip().lower()
            if not sid or sid in seen_ids:
                return
            hosts = [str(h).strip().lower().rstrip(".") for h in (entry.get("allowed_hosts") or []) if h]
            if host_override:
                key = (host_override.lower().rstrip("."), path_prefix.rstrip("/"))
                if key in seen_host_prefix:
                    return
                seen_host_prefix.add(key)
            else:
                base_p = urlparse(str(entry.get("base_url") or ""))
                base_host = (base_p.hostname or (hosts[0] if hosts else "")).lower().rstrip(".")
                base_pref = ""
                if base_host == "www.inu.ac.kr" and "/sites/" in (base_p.path or ""):
                    parts = [p for p in base_p.path.split("/") if p]
                    if len(parts) >= 2:
                        base_pref = f"/{parts[0]}/{parts[1]}"
                if base_host:
                    seen_host_prefix.add((base_host, base_pref))
            seen_ids.add(sid)
            merged.append(entry)

        for site in core_sites:
            _register_entry(dict(site))

        extra_meta: Dict[str, Dict[str, Any]] = {
            "family_ctl": {
                "auth_type": "PORTAL_SSO",
                "description": "교수학습개발, 비교과 학습지원, 튜터링, AI/SW 교육 프로그램 안내 (일부 환경에서 단말기 브라우저 우선)",
                "keywords": ["교육혁신본부", "ctl", "교수학습", "튜터링", "학습지원", "mooc", "k-mooc"],
            },
            "family_intern": {
                "auth_type": "PORTAL_SSO",
                "description": "인천대학교 표준 현장실습학기제, 기업 모집공고, 실습 신청 및 관리 온라인 시스템",
                "keywords": ["현장실습", "현장실습지원센터", "intern", "표준현장실습", "인턴십", "실습학기"],
            },
            "family_service": {
                "description": "대학생활지원과(대학생활상담센터, 인권센터, 장애학생지원, 성희롱·성폭력 상담, 학생복지 지원 안내)",
                "keywords": ["대학생활지원과", "대학생활상담센터", "상담센터", "인권센터", "심리상담", "장애학생", "service"],
            },
            "family_isc": {
                "description": "국제지원과 (외국인 유학생 입학·비자·체류·장학·학사 지원)",
                "keywords": ["국제지원과", "isc", "유학생", "외국인학생", "비자", "체류", "어학당"],
            },
            "family_icee": {
                "description": "공학교육혁신센터 (캡스톤디자인, 공학인증 ABEEK, 창의융합 교육 프로그램)",
                "keywords": ["공학교육혁신센터", "icee", "공학교육", "캡스톤", "abeek", "공학인증"],
            },
            "family_safetylabs": {
                "auth_type": "PORTAL_SSO",
                "description": "연구실안전관리시스템 (연구실 안전교육 이수, 정기점검, 사고 신고, 법정교육)",
                "keywords": ["연구실 안전", "실험실 안전", "연구실안전", "안전교육", "안전관리시스템", "safetylabs", "실험실안전", "법정교육"],
            },
            "family_liberaledu": {
                "description": "기초교육원 (교양 교육과정, 기초학력 진단, 글쓰기·의사소통 클리닉, 핵심교양 안내)",
                "keywords": ["기초교육원", "liberaledu", "교양", "글쓰기", "기초학력", "핵심교양", "교양교육"],
            },
            "family_lang": {
                "description": "외국어교육센터 (토익·오픽·토스·제2외국어 특강, 모의토익, 어학강좌 신청 및 환급)",
                "keywords": ["외국어교육센터", "lang", "모의토익", "토익특강", "오픽", "토스", "어학강좌", "외국어"],
            },
            "family_itcenter": {
                "description": "정보전산원 (캠퍼스 와이파이 eduroam, 정품 소프트웨어·Office 365·MATLAB, 웹메일, IT 지원)",
                "keywords": ["정보전산원", "itcenter", "와이파이", "wifi", "eduroam", "오피스", "office365", "소프트웨어", "matlab", "웹메일", "전산"],
            },
            "family_startup": {
                "description": "창업지원단 (창업동아리, 창업강좌, 예비창업·학생창업 지원사업, 창업보육)",
                "keywords": ["창업지원단", "startup", "창업", "창업동아리", "창업강좌", "예비창업", "스타트업"],
            },
            "family_serve": {
                "description": "사회봉사센터 (교내·외 봉사활동 모집, 사회봉사 교과목, 봉사시간 인정 및 확인서)",
                "keywords": ["사회봉사센터", "serve", "사회봉사", "봉사활동", "자원봉사", "봉사시간", "헌혈"],
            },
            "family_inusports": {
                "description": "체육진흥원 (체육관·수영장·헬스장·운동장 등 학내 체육시설 이용 및 스포츠 강좌 안내)",
                "keywords": ["체육진흥원", "inusports", "체육관", "수영장", "헬스장", "운동장", "체육시설", "스포츠센터"],
            },
            "family_inucoop": {
                "description": "인천대학교 소비자생활협동조합(생협) — 학내 식당, 카페, 편의점, 서점, 복지매장 운영 안내",
                "keywords": ["생협", "소비자생활협동조합", "inucoop", "매점", "서점", "카페", "편의점", "조합원"],
            },
            "family_inugbcenter": {
                "description": "INU그레이트북스센터 (고전읽기, 그레이트북스 세미나, 인문 교양 프로그램 안내)",
                "keywords": ["그레이트북스", "inugbcenter", "고전", "세미나", "독서"],
            },
        }

        for seed in _FAMILY_AND_GRAD_SEEDS:
            sid = str(seed.get("site_id") or "")
            host = str(seed.get("host") or "").strip().lower().rstrip(".")
            path_prefix = str(seed.get("path_prefix") or "").rstrip("/")
            if not host or (host, path_prefix) in seen_host_prefix:
                continue
            meta = extra_meta.get(sid, {})
            _register_entry({
                "site_id": sid,
                "name": str(seed.get("site_name") or sid),
                "base_url": str(seed.get("seed_url") or f"https://{host}{path_prefix}"),
                "allowed_hosts": [host],
                "auth_type": str(meta.get("auth_type") or "NONE"),
                "description": str(meta.get("description") or f"인천대학교 {seed.get('site_name')} 공식 홈페이지"),
                "keywords": list(meta.get("keywords") or [str(seed.get("site_name") or "").lower(), sid]),
                "entry_urls": {"메인": str(seed.get("seed_url") or f"https://{host}{path_prefix}")},
                "fast_tools": [],
            }, host_override=host, path_prefix=path_prefix)

        short_by_url: Dict[str, List[str]] = {}
        for short_name, short_url in _SHORT_NAMES.items():
            short_host = (urlparse(short_url).hostname or "").strip().lower().rstrip(".")
            short_by_url.setdefault(short_host, []).append(short_name)

        for idx, (dept_name, raw_url) in enumerate(DEPT_SITES):
            norm_url = raw_url
            if norm_url.startswith("http://sports.inu.ac.kr"):
                norm_url = norm_url.replace("http://", "https://", 1)
            parsed = urlparse(norm_url)
            host = (parsed.hostname or "").strip().lower().rstrip(".")
            if not host:
                continue
            path_prefix = ""
            if host == "www.inu.ac.kr":
                parts = [p for p in (parsed.path or "").split("/") if p]
                path_prefix = f"/{parts[0]}" if parts else ""
            if (host, path_prefix) in seen_host_prefix:
                continue
            slug = re.sub(r"[^a-z0-9]+", "_", host.replace(".inu.ac.kr", "")).strip("_") or f"dept_{idx}"
            sid = f"dept_{path_prefix.strip('/').lower()}" if host == "www.inu.ac.kr" and path_prefix else f"dept_{slug}"
            if sid in seen_ids:
                sid = f"{sid}_{idx}"
            kws = list(dict.fromkeys([
                dept_name.lower(),
                *[a.lower() for a in _aliases(dept_name) if len(a) >= 2],
                *[s.lower() for s in short_by_url.get(host, [])],
            ]))
            _register_entry({
                "site_id": sid,
                "name": f"인천대학교 {dept_name}",
                "base_url": norm_url,
                "allowed_hosts": [host],
                "auth_type": "NONE",
                "description": f"{dept_name} 공식 홈페이지 (학과 공지사항, 교과과정, 졸업요건, 교수진 및 학과사무실 안내)",
                "keywords": kws,
                "entry_urls": {"메인": norm_url},
                "fast_tools": [],
            }, host_override=host, path_prefix=path_prefix)

        for special in (
            {
                "site_id": "rule",
                "name": "인천대학교 학칙 및 규정집",
                "base_url": "https://rule.inu.ac.kr/rule/index.do",
                "allowed_hosts": ["rule.inu.ac.kr"],
                "auth_type": "NONE",
                "description": "인천대학교 학칙, 학사운영규정, 장학·징계·졸업·대학원 등 공식 규정 원문 검색",
                "keywords": ["학칙", "규정", "규정집", "rule", "세칙", "시행세칙"],
                "entry_urls": {"메인": "https://rule.inu.ac.kr/rule/index.do"},
                "fast_tools": [],
            },
            {
                "site_id": "fm",
                "name": "인천대학교 공간예약 시스템",
                "base_url": "https://fm.inu.ac.kr/icu/reserve_guest.jsp",
                "allowed_hosts": ["fm.inu.ac.kr"],
                "auth_type": "NONE",
                "description": "학내 강의실, 세미나실, 강당, 회의실 등 공간 예약 현황 조회 및 신청",
                "keywords": ["공간예약", "시설예약", "강의실예약", "강의실 예약", "강의실 대여", "강의실 빌리", "세미나실 예약", "강의실대관", "강당", "fm", "대관"],
                "entry_urls": {"메인": "https://fm.inu.ac.kr/icu/reserve_guest.jsp"},
                "fast_tools": [],
            },
        ):
            _register_entry(special)

        return merged

    @classmethod
    def match_related_sites(cls, query: str, limit: int = 3, min_score: int = 10) -> List[Dict[str, Any]]:
        """질문과 관련도가 높은 공식 사이트 메타데이터를 메모리 캐시에서 즉시 반환한다."""
        from app.agent.skills import _expand_ko_tokens, guide_exists

        sites = cls._load_sites()
        q_lower = (query or "").strip().lower()
        if not sites or not q_lower:
            return []
        raw_tokens = [t for t in re.findall(r"[a-z0-9가-힣]+", q_lower) if len(t) >= 2]
        tokens = _expand_ko_tokens(raw_tokens, frozenset())
        scored: List[tuple[int, Dict[str, Any]]] = []
        for site in sites:
            score = _score_site_for_query(site, q_lower, tokens)
            if score >= min_score:
                scored.append((score, site))
        scored.sort(key=lambda x: -x[0])
        out: List[Dict[str, Any]] = []
        for score, s in scored[:limit]:
            sid = str(s.get("site_id") or "")
            out.append({
                "site_id": sid,
                "name": str(s.get("name") or sid),
                "base_url": str(s.get("base_url") or ""),
                "login_required": str(s.get("auth_type", "NONE")).upper() != "NONE",
                "entry_urls": dict(s.get("entry_urls") or {}),
                "fast_tools": list(s.get("fast_tools") or []),
                "has_guide": guide_exists(sid),
                "score": score,
            })
        return out

    @classmethod
    def sites_for_pinned_tools(cls, pinned_tools: List[str]) -> List[Dict[str, Any]]:
        """이미 사용한 도구(pinned_tools)가 속한 공식 사이트 목록을 반환한다."""
        from app.agent.skills import guide_exists

        pinned_set = {str(p).strip() for p in (pinned_tools or []) if p}
        if not pinned_set:
            return []
        matched: List[Dict[str, Any]] = []
        for s in cls._load_sites():
            ft = list(s.get("fast_tools") or [])
            if any(t in pinned_set for t in ft):
                sid = str(s.get("site_id") or "")
                matched.append({
                    "site_id": sid,
                    "name": str(s.get("name") or sid),
                    "base_url": str(s.get("base_url") or ""),
                    "entry_urls": dict(s.get("entry_urls") or {}),
                    "fast_tools": ft,
                    "has_guide": guide_exists(sid),
                })
        return matched

    @classmethod
    def entry_urls_for_host(cls, host: str, path: str = "/", query: str = "") -> List[Dict[str, str]]:
        """특정 호스트에 등록된 공식 entry_urls 목록을 반환한다."""
        norm_host = (host or "").strip().lower().rstrip(".")
        if not norm_host:
            return []
        sites = cls._load_sites()
        q_tokens = [t for t in re.findall(r"[a-z0-9가-힣]{2,}", (query or "").lower())]
        out: List[Dict[str, str]] = []
        seen: set[str] = set()
        for site in sites:
            hosts = [str(h).strip().lower().rstrip(".") for h in (site.get("allowed_hosts") or []) if h]
            if norm_host not in hosts:
                continue
            for label, raw_url in (site.get("entry_urls") or {}).items():
                u = str(raw_url or "").strip()
                if not u or u in seen:
                    continue
                if norm_host == "www.inu.ac.kr" and path and "/sites/" in path:
                    parts = [p for p in path.split("/") if p]
                    if len(parts) >= 2 and f"/{parts[1]}/" not in u.lower():
                        continue
                if q_tokens and label == "메인":
                    continue
                seen.add(u)
                out.append({"label": str(label), "url": u})
        return out

    @classmethod
    def _load_sites(cls) -> List[Dict[str, Any]]:
        if cls._cached_sites is not None:
            return cls._cached_sites
        try:
            with open(_SITES_JSON_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                cls._cached_sites = cls._build_unified_sites(data)
                return cls._cached_sites
        except Exception as e:
            logger.error(f"Failed to load campus_sites.json: {e}")
        return []

    def get_schema(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "찾고자 하는 인천대 서비스나 키워드 (예: 'STARinU 비교과 마일리지', '교환학생', '취업 채용')",
                        },
                        "site_id": {
                            "type": "string",
                            "description": "특정 사이트 ID가 이미 알려진 경우 직접 지정 (예: 'starinu', 'job', 'global', 'dorm')",
                        },
                    },
                    "required": ["query"],
                },
            },
        }

    async def execute(self, arguments: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        query = str(arguments.get("query") or "").strip()
        site_id = str(arguments.get("site_id") or "").strip().lower()
        sites = self._load_sites()

        if not sites:
            return {"matches": [], "message": "사이트 카탈로그가 비어 있습니다."}

        if site_id:
            exact = [s for s in sites if str(s.get("site_id", "")).lower() == site_id]
            if exact:
                return await self._format_response_async(exact, query, agent_browser=bool((context or {}).get("agent_browser")))

        from app.agent.skills import _expand_ko_tokens

        q_lower = query.lower()
        raw_tokens = [t for t in re.findall(r"[a-z0-9가-힣]+", q_lower) if len(t) >= 2]
        tokens = _expand_ko_tokens(raw_tokens, frozenset())

        scored: List[tuple[int, Dict[str, Any]]] = []
        for site in sites:
            score = _score_site_for_query(site, q_lower, tokens)
            if score > 0:
                scored.append((score, site))

        scored.sort(key=lambda x: x[0], reverse=True)
        matched_sites = [s for _, s in scored[:6]] if scored else sites[:6]

        return await self._format_response_async(
            matched_sites, query, fallback_all=not bool(scored), agent_browser=bool((context or {}).get("agent_browser")),
        )

    @classmethod
    async def _format_response_async(
        cls, sites: List[Dict[str, Any]], query: str, fallback_all: bool = False, agent_browser: bool = False,
    ) -> Dict[str, Any]:
        resp = cls._format_response(sites, query, fallback_all=fallback_all, agent_browser=agent_browser)
        if not agent_browser:
            return resp
        try:
            from app.agent.site_map import site_menu_map

            for match, raw_site in zip(resp.get("matches") or [], sites):
                hosts = list(raw_site.get("allowed_hosts") or [])
                if not hosts:
                    continue
                menus = await site_menu_map.lookup_menus(hosts, query=query, limit=6)
                if menus:
                    match["discovered_menus"] = menus
        except Exception:
            pass
        return resp

    @staticmethod
    def _format_response(
        sites: List[Dict[str, Any]], query: str, fallback_all: bool = False, agent_browser: bool = False,
    ) -> Dict[str, Any]:
        if agent_browser:
            return CampusSiteDirectoryTool._format_for_agent(sites, query, fallback_all)
        formatted = []
        for s in sites:
            auth_type = s.get("auth_type", "NONE")
            recommended_browse_tool = (
                "campus_web_fetch" if auth_type == "NONE" else "campus_client_browse"
            )
            formatted.append({
                "site_id": s.get("site_id"),
                "name": s.get("name"),
                "base_url": s.get("base_url"),
                "auth_type": auth_type,
                "recommended_browse_tool": recommended_browse_tool,
                "description": s.get("description"),
                "entry_urls": s.get("entry_urls", {}),
                "fast_tools": s.get("fast_tools", []),
            })

        return {
            "query": query,
            "fallback_all": fallback_all,
            "matches": formatted,
            "guidance": (
                "auth_type이 'NONE'인 공개 페이지는 campus_web_fetch로 본문과 링크를 조회하고, "
                "'PORTAL_SSO' 등 로그인이 필요한 페이지는 campus_client_browse로 단말기 백그라운드 탐색을 요청하세요. "
                "fast_tools가 있는 항목은 기존 정형 도구를 우선 사용할 수 있습니다."
            ),
        }

    @staticmethod
    def _format_for_agent(sites: List[Dict[str, Any]], query: str, fallback_all: bool) -> Dict[str, Any]:
        """에이전트 런타임용: 브라우저 도구와 사이트 가이드 기준으로 안내한다."""
        from app.agent.skills import guide_exists

        formatted = []
        for s in sites:
            sid = s.get("site_id")
            formatted.append({
                "site_id": sid,
                "name": s.get("name"),
                "base_url": s.get("base_url"),
                "login_required": str(s.get("auth_type", "NONE")).upper() != "NONE",
                "description": s.get("description"),
                "entry_urls": s.get("entry_urls", {}),
                "fast_tools": s.get("fast_tools", []),
                "has_guide": guide_exists(str(sid or "")),
            })
        return {
            "query": query,
            "fallback_all": fallback_all,
            "matches": formatted,
            "guidance": (
                "has_guide가 true면 read_site_guide로 사이트 구조와 메뉴 경로를 먼저 읽으세요. "
                "그다음 browser_open으로 entry_urls의 페이지를 열고 링크/버튼을 따라가며 찾으세요. "
                "fast_tools에 맞는 정형 도구가 있으면 그것이 더 빠릅니다."
            ),
        }
