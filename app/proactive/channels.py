"""전달 채널 어댑터 추상화 및 INTIP FCM 푸시 대행 어댑터."""
from __future__ import annotations

import asyncio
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


class DirectFcmAdapter:
    """단독 앱(inu-agent-app) 직접 FCM 푸시 발송 어댑터 (AGENT_APP_PUSH)."""

    channel_type = "AGENT_APP_PUSH"

    def __init__(self, service_account_json: str | None = None) -> None:
        self._sa_json = service_account_json if service_account_json is not None else settings.FIREBASE_SERVICE_ACCOUNT_JSON

    async def send(self, external_target_id: str, title: str, body: str, message_id: int) -> bool:
        if not (self._sa_json or "").strip():
            logger.info(f"[PROACTIVE] DirectFcmAdapter 미설정 (FIREBASE_SERVICE_ACCOUNT_JSON 비어 있음) user={external_target_id}")
            return False
        # firebase_admin 초기화·전송은 운영 환경에서 서비스 계정 주입 시 활성화
        try:
            import firebase_admin  # type: ignore[import-not-found]
            from firebase_admin import messaging  # type: ignore[import-not-found]
            import json as _json
            from firebase_admin import credentials  # type: ignore[import-not-found]
            from sqlalchemy import select
            from app.db.base import get_sessionmaker
            from app.db.models import AgentDeviceToken

            if not firebase_admin._apps:
                cred = credentials.Certificate(_json.loads(self._sa_json))
                firebase_admin.initialize_app(cred)

            sm = get_sessionmaker()
            if sm is None:
                return False
            async with sm() as session:
                tokens = (
                    await session.execute(
                        select(AgentDeviceToken.fcm_token).where(
                            AgentDeviceToken.user_id == external_target_id,
                            AgentDeviceToken.enabled.is_(True),
                        )
                    )
                ).scalars().all()
            if not tokens:
                return False

            msg = messaging.MulticastMessage(
                notification=messaging.Notification(title=title[:120], body=body[:500]),
                data={"type": "AGENT_PROACTIVE", "messageId": str(message_id)},
                tokens=list(tokens),
            )
            res = await asyncio.to_thread(messaging.send_each_for_multicast, msg)
            return res.success_count > 0
        except Exception as exc:
            logger.warning(f"[PROACTIVE] DirectFcmAdapter error ({type(exc).__name__})")
            return False
