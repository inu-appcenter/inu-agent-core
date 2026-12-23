"""전달 채널 어댑터 추상화 및 INTIP FCM 푸시 대행 어댑터."""
from __future__ import annotations

from typing import Protocol

import httpx

from app.core.config import settings
from app.core.logging import logger


class ChannelAdapter(Protocol):
    channel_type: str

    async def send(self, external_target_id: str, title: str, body: str, message_id: int) -> bool:
        ...


class IntipPushAdapter:
    """inu-portal-server POST /internal/push/agent 호출 어댑터."""

    channel_type = "INTIP_PUSH"

    def __init__(self, base_url: str | None = None, secret: str | None = None, timeout: float = 10.0) -> None:
        self._base_url = (base_url if base_url is not None else settings.INU_PORTAL_SERVER_URL).rstrip("/")
        self._secret = secret if secret is not None else settings.INU_INTERNAL_S2S_SECRET
        self._timeout = timeout

    async def send(self, external_target_id: str, title: str, body: str, message_id: int) -> bool:
        if not self._base_url or not self._secret:
            logger.warning("[PROACTIVE] IntipPushAdapter 미설정 (base_url 또는 secret 누락)")
            return False
        if not str(external_target_id).isdigit():
            logger.warning(f"[PROACTIVE] IntipPushAdapter 잘못된 memberId={external_target_id}")
            return False

        payload = {
            "memberId": int(external_target_id),
            "title": title[:120],
            "body": body[:500],
            "messageId": message_id,
            "path": f"/ai?messageId={message_id}",
        }
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                res = await client.post(
                    f"{self._base_url}/internal/push/agent",
                    json=payload,
                    headers={"X-Internal-Secret": self._secret},
                )
            if res.status_code >= 400:
                logger.warning(f"[PROACTIVE] IntipPushAdapter failed status={res.status_code}")
                return False
            return True
        except httpx.HTTPError as exc:
            logger.warning(f"[PROACTIVE] IntipPushAdapter error ({type(exc).__name__})")
            return False
