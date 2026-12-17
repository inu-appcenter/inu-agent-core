"""공유 HTTPX AsyncClient 관리자: 커넥션 풀 재사용 및 종료 시 정리."""
from __future__ import annotations

from typing import Optional

import httpx

from app.core.logging import logger


class HttpClientManager:
    def __init__(self) -> None:
        self._client: Optional[httpx.AsyncClient] = None

    def get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                limits=httpx.Limits(
                    max_connections=100,
                    max_keepalive_connections=20,
                    keepalive_expiry=30.0,
                ),
                timeout=httpx.Timeout(connect=10.0, read=60.0, write=10.0, pool=10.0),
            )
        return self._client

    async def close(self) -> None:
        client = self._client
        self._client = None
        if client is not None and not client.is_closed:
            try:
                await client.aclose()
            except Exception as exc:
                logger.warning(f"[HttpClientManager] Error closing HTTP client: {exc}")


http_client_manager = HttpClientManager()
