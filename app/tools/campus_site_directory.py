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
    def _load_sites(cls) -> List[Dict[str, Any]]:
        if cls._cached_sites is not None:
            return cls._cached_sites
        try:
            with open(_SITES_JSON_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                cls._cached_sites = data
                return data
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

        q_lower = query.lower()
        tokens = [t for t in re.findall(r"[a-z0-9가-힣]+", q_lower) if len(t) >= 2]

        scored: List[tuple[int, Dict[str, Any]]] = []
        for site in sites:
            score = 0
            sid = str(site.get("site_id", "")).lower()
            name = str(site.get("name", "")).lower()
            desc = str(site.get("description", "")).lower()
            keywords = [str(k).lower() for k in site.get("keywords", [])]

            if sid and sid in q_lower:
                score += 15
            for kw in keywords:
                if kw in q_lower:
                    score += 10
                elif any(tok in kw or kw in tok for tok in tokens):
                    score += 4
            for tok in tokens:
                if tok in name:
                    score += 5
                if tok in desc:
                    score += 2

            if score > 0:
                scored.append((score, site))

        scored.sort(key=lambda x: x[0], reverse=True)
        matched_sites = [s for _, s in scored[:5]] if scored else sites[:5]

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
