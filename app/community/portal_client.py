"""inu-portal-server 내부 커뮤니티 봇 API 클라이언트 (X-Internal-Secret)."""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import httpx

from app.core.config import settings
from app.core.logging import logger


class PortalCommunityClient:
    def __init__(self, base_url: Optional[str] = None, internal_secret: Optional[str] = None) -> None:
        self._base_url = (base_url if base_url is not None else settings.INU_PORTAL_SERVER_URL).rstrip("/")
        self._secret = (internal_secret if internal_secret is not None else settings.INU_INTERNAL_S2S_SECRET).strip()

    def _headers(self) -> Dict[str, str]:
        return {
            "Content-Type": "application/json",
            "X-Internal-Secret": self._secret,
        }

    async def get_feature_flags(self) -> Dict[str, bool]:
        default = {"postEnabled": False, "replyEnabled": False, "aiPostEnabled": False}
        if not self._base_url or not self._secret:
            return default
        url = f"{self._base_url}/internal/community/flags"
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(6.0)) as client:
                resp = await client.get(url, headers=self._headers())
                if resp.status_code != 200:
                    logger.warning(f"[COMMUNITY_BOT] get_feature_flags HTTP {resp.status_code}")
                    return default
                data = resp.json().get("data")
                if not isinstance(data, dict):
                    return default
                return {
                    "postEnabled": bool(data.get("postEnabled", False)),
                    "replyEnabled": bool(data.get("replyEnabled", False)),
                    "aiPostEnabled": bool(data.get("aiPostEnabled", False)),
                }
        except Exception as exc:
            logger.warning(f"[COMMUNITY_BOT] get_feature_flags failed ({type(exc).__name__})")
            return default

    async def get_runtime_config(self) -> Optional[Dict[str, Any]]:
        """통합 런타임 설정 조회 (/internal/community/config). 구버전 서버(404) 또는 오류 시 None 반환."""
        if not self._base_url or not self._secret:
            return None
        url = f"{self._base_url}/internal/community/config"
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(6.0)) as client:
                resp = await client.get(url, headers=self._headers())
                if resp.status_code != 200:
                    logger.debug(f"[COMMUNITY_BOT] get_runtime_config HTTP {resp.status_code}")
                    return None
                data = resp.json().get("data")
                return data if isinstance(data, dict) else None
        except Exception as exc:
            logger.debug(f"[COMMUNITY_BOT] get_runtime_config failed ({type(exc).__name__})")
            return None

    async def get_active_bots(self) -> List[Dict[str, Any]]:
        if not self._base_url or not self._secret:
            return []
        url = f"{self._base_url}/internal/community/bots"
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0)) as client:
            resp = await client.get(url, headers=self._headers())
            if resp.status_code != 200:
                logger.warning(f"[COMMUNITY_BOT] get_active_bots HTTP {resp.status_code}")
                return []
            data = resp.json().get("data")
            return data if isinstance(data, list) else []

    async def get_candidates(self, hours: int = 3, max_replies: int = 1) -> List[Dict[str, Any]]:
        if not self._base_url or not self._secret:
            return []
        url = f"{self._base_url}/internal/community/candidates"
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0)) as client:
            resp = await client.get(
                url,
                headers=self._headers(),
                params={"hours": hours, "maxReplies": max_replies},
            )
            if resp.status_code != 200:
                logger.warning(f"[COMMUNITY_BOT] get_candidates HTTP {resp.status_code}")
                return []
            data = resp.json().get("data")
            return data if isinstance(data, list) else []

    async def create_post(
        self,
        *,
        persona_code: str,
        category: str,
        title: str,
        content: str,
        anonymous: bool = True,
    ) -> Optional[int]:
        url = f"{self._base_url}/internal/community/posts"
        payload = {
            "personaCode": persona_code,
            "category": category,
            "title": title,
            "content": content,
            "anonymous": anonymous,
        }
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
            resp = await client.post(url, headers=self._headers(), json=payload)
            if resp.status_code not in (200, 201):
                logger.warning(f"[COMMUNITY_BOT] create_post HTTP {resp.status_code}: {resp.text[:200]}")
                return None
            pid = resp.json().get("postId")
            return int(pid) if pid is not None else None

    async def create_reply(
        self,
        *,
        persona_code: str,
        post_id: int,
        content: str,
        anonymous: bool = True,
    ) -> Optional[int]:
        url = f"{self._base_url}/internal/community/replies"
        payload = {
            "personaCode": persona_code,
            "postId": post_id,
            "content": content,
            "anonymous": anonymous,
        }
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
            resp = await client.post(url, headers=self._headers(), json=payload)
            if resp.status_code not in (200, 201):
                logger.warning(f"[COMMUNITY_BOT] create_reply HTTP {resp.status_code}: {resp.text[:200]}")
                return None
            rid = resp.json().get("replyId")
            return int(rid) if rid is not None else None
