"""
Stateful Action Session Store
Persists suspended ReAct conversation state across client action callbacks
(e.g., BROWSER_SNAPSHOT multi-hop loops) in Redis with an in-memory TTL fallback.
"""
from typing import Any, Dict, Optional
import json
import time

import redis.asyncio as aioredis

from app.core.config import settings
from app.core.logging import logger


class ActionSessionStore:
    def __init__(self) -> None:
        self._redis_client: Optional[aioredis.Redis] = None
        self._redis_unavailable: bool = False
        self._warned_fallback: bool = False
        self._memory_store: Dict[str, tuple[float, str]] = {}

    @staticmethod
    def _make_key(session_id: str, action_id: str) -> str:
        return f"inu_agent:action_session:{session_id}:{action_id}"

    async def _get_redis(self) -> Optional[aioredis.Redis]:
        if self._redis_unavailable:
            return None
        if self._redis_client is None:
            try:
                client = aioredis.Redis(
                    host=settings.REDIS_HOST,
                    port=settings.REDIS_PORT,
                    password=settings.REDIS_PASSWORD or None,
                    db=settings.REDIS_DB,
                    decode_responses=True,
                    socket_connect_timeout=1.5,
                    socket_timeout=1.5,
                )
                await client.ping()
                self._redis_client = client
            except Exception as e:
                self._redis_unavailable = True
                if not self._warned_fallback:
                    self._warned_fallback = True
                    logger.warning(
                        f"[ActionSessionStore] Redis unavailable ({type(e).__name__}); using in-memory TTL fallback."
                    )
                return None
        return self._redis_client

    def _prune_expired_memory(self) -> None:
        now = time.monotonic()
        expired = [k for k, (exp, _) in self._memory_store.items() if exp <= now]
        for k in expired:
            del self._memory_store[k]

    async def save(
        self,
        session_id: str,
        action_id: str,
        state: Dict[str, Any],
        ttl_seconds: int = 600,
    ) -> None:
        if not session_id or not action_id:
            return
        key = self._make_key(session_id, action_id)
        payload = json.dumps(state, ensure_ascii=False, default=str)

        redis_client = await self._get_redis()
        if redis_client is not None:
            try:
                await redis_client.set(key, payload, ex=ttl_seconds)
                return
            except Exception as e:
                logger.warning(f"[ActionSessionStore] Redis save failed ({type(e).__name__}); falling back to memory.")

        self._prune_expired_memory()
        self._memory_store[key] = (time.monotonic() + ttl_seconds, payload)

    async def load(self, session_id: str, action_id: str) -> Optional[Dict[str, Any]]:
        if not session_id or not action_id:
            return None
        key = self._make_key(session_id, action_id)

        redis_client = await self._get_redis()
        if redis_client is not None:
            try:
                raw = await redis_client.get(key)
                if raw:
                    return json.loads(raw)
                return None
            except Exception as e:
                logger.warning(f"[ActionSessionStore] Redis load failed ({type(e).__name__}); checking memory.")

        self._prune_expired_memory()
        entry = self._memory_store.get(key)
        if not entry:
            return None
        exp, raw = entry
        if exp <= time.monotonic():
            del self._memory_store[key]
            return None
        try:
            return json.loads(raw)
        except Exception as e:
            logger.warning(f"[ActionSessionStore] Failed to decode memory session {key}: {e}")
            return None

    async def delete(self, session_id: str, action_id: str) -> None:
        if not session_id or not action_id:
            return
        key = self._make_key(session_id, action_id)

        redis_client = await self._get_redis()
        if redis_client is not None:
            try:
                await redis_client.delete(key)
            except Exception as e:
                logger.warning(f"[ActionSessionStore] Redis delete failed ({type(e).__name__}).")

        self._memory_store.pop(key, None)


action_session_store = ActionSessionStore()
