"""공유 Redis 연결 관리자: 단일 커넥션 풀 재사용, 장애 시 쿨다운 후 자동 재연결, 종료 시 정리."""
from __future__ import annotations

import asyncio
import time
from typing import Optional, Tuple

import redis.asyncio as aioredis

from app.core.config import settings
from app.core.logging import logger

DEFAULT_COOLDOWN_SECONDS = 30.0


class RedisManager:
    def __init__(self, cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS) -> None:
        self._client: Optional[aioredis.Redis] = None
        self._unavailable_until: float = 0.0
        self._cooldown_seconds = cooldown_seconds
        self._lock: Optional[asyncio.Lock] = None
        self._warned_down = False

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    async def get_client(self) -> Optional[aioredis.Redis]:
        now = time.monotonic()
        if self._client is not None:
            return self._client
        if now < self._unavailable_until:
            return None

        async with self._get_lock():
            now = time.monotonic()
            if self._client is not None:
                return self._client
            if now < self._unavailable_until:
                return None

            client = aioredis.Redis(
                host=settings.REDIS_HOST,
                port=settings.REDIS_PORT,
                password=settings.REDIS_PASSWORD or None,
                db=settings.REDIS_DB,
                decode_responses=True,
                socket_connect_timeout=1.5,
                socket_timeout=1.5,
                health_check_interval=30,
            )
            try:
                await client.ping()
                self._client = client
                self._unavailable_until = 0.0
                if self._warned_down:
                    logger.info("[RedisManager] Redis connection restored.")
                self._warned_down = False
                return self._client
            except Exception as exc:
                self._unavailable_until = time.monotonic() + self._cooldown_seconds
                if not self._warned_down:
                    self._warned_down = True
                    logger.warning(
                        f"[RedisManager] Redis unavailable ({type(exc).__name__}); "
                        f"falling back for {int(self._cooldown_seconds)}s."
                    )
                try:
                    await client.aclose()
                except Exception as close_exc:
                    logger.debug(f"[RedisManager] client.aclose ignored during connect failure: {close_exc}")
                return None

    async def mark_unavailable(self) -> None:
        client = self._client
        self._client = None
        self._unavailable_until = time.monotonic() + self._cooldown_seconds
        if client is not None:
            try:
                await client.aclose()
            except Exception as close_exc:
                logger.debug(f"[RedisManager] client.aclose ignored in mark_unavailable: {close_exc}")

    async def ping(self) -> Tuple[bool, Optional[str]]:
        client = await self.get_client()
        if client is None:
            return False, "unavailable"
        try:
            await client.ping()
            return True, None
        except Exception as exc:
            await self.mark_unavailable()
            return False, type(exc).__name__

    async def close(self) -> None:
        client = self._client
        self._client = None
        self._unavailable_until = 0.0
        self._warned_down = False
        if client is not None:
            try:
                await client.aclose()
            except Exception as exc:
                logger.warning(f"[RedisManager] Error closing Redis client: {exc}")


redis_manager = RedisManager()
