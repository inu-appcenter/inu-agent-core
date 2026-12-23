"""호스트별 속도 제한, robots.txt 준수, 조건부 요청(ETag/Last-Modified)을 갖춘 HTTP 수집기."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import random
import time
from typing import Dict, Optional, Tuple
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import httpx

from app.core.config import settings
from app.core.logging import logger
from app.tools.campus_web_fetch import MAX_FETCH_BYTES, fetch_inu_url_bounded, validate_inu_url

USER_AGENT = "INU-Agent-Crawler/1.0 (+https://inuappcenter.kr)"
ROBOTS_TTL_SECONDS = 60 * 60 * 24  # 24시간


@dataclass
class FetchResponse:
    status_code: int
    final_url: str
    content_type: str
    etag: Optional[str]
    last_modified: Optional[str]
    text: str
    not_modified: bool = False


class PoliteFetcher:
    """학교 WAF 차단을 피하기 위해 호스트별 동시성·지연·robots.txt를 지키는 수집기."""

    def __init__(
        self,
        *,
        host_concurrency: Optional[int] = None,
        request_delay_sec: Optional[float] = None,
        timeout_sec: float = 12.0,
        respect_robots: bool = True,
    ) -> None:
        self.host_concurrency = max(1, host_concurrency if host_concurrency is not None else settings.CRAWLER_HOST_CONCURRENCY)
        self.request_delay_sec = max(0.0, request_delay_sec if request_delay_sec is not None else settings.CRAWLER_REQUEST_DELAY_SEC)
        self.timeout_sec = timeout_sec
        self.respect_robots = respect_robots
        self._semaphores: Dict[str, asyncio.Semaphore] = {}
        self._last_request_at: Dict[str, float] = {}
        self._host_locks: Dict[str, asyncio.Lock] = {}
        self._robots_cache: Dict[str, Tuple[float, Optional[RobotFileParser]]] = {}

    def _get_semaphore(self, host: str) -> asyncio.Semaphore:
        sem = self._semaphores.get(host)
        if sem is None:
            sem = asyncio.Semaphore(self.host_concurrency)
            self._semaphores[host] = sem
        return sem

    def _get_host_lock(self, host: str) -> asyncio.Lock:
        lock = self._host_locks.get(host)
        if lock is None:
            lock = asyncio.Lock()
            self._host_locks[host] = lock
        return lock

    async def _throttle(self, host: str) -> None:
        if self.request_delay_sec <= 0:
            return
        async with self._get_host_lock(host):
            now = time.monotonic()
            last = self._last_request_at.get(host, 0.0)
            wait = self.request_delay_sec - (now - last)
            if wait > 0:
                await asyncio.sleep(wait + random.uniform(0.0, min(0.25, self.request_delay_sec * 0.3)))
            self._last_request_at[host] = time.monotonic()

    async def _is_allowed_by_robots(self, client: httpx.AsyncClient, url: str) -> bool:
        if not self.respect_robots:
            return True
        parsed = urlparse(url)
        host = (parsed.hostname or "").strip().lower()
        if not host:
            return False
        now = time.monotonic()
        cached = self._robots_cache.get(host)
        if cached is not None and (now - cached[0]) < ROBOTS_TTL_SECONDS:
            rp = cached[1]
            return True if rp is None else rp.can_fetch(USER_AGENT, url)

        robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
        rp: Optional[RobotFileParser] = None
        try:
            status_code, _, _, encoding, raw = await fetch_inu_url_bounded(
                client,
                robots_url,
                headers={"User-Agent": USER_AGENT},
                max_bytes=128_000,
            )
            if status_code == 200 and raw:
                parser = RobotFileParser()
                parser.parse(raw.decode(encoding or "utf-8", errors="ignore").splitlines())
                rp = parser
        except Exception as exc:
            logger.debug(f"[CRAWLER] robots.txt fetch skipped for {host}: {exc}")
            rp = None

        self._robots_cache[host] = (now, rp)
        return True if rp is None else rp.can_fetch(USER_AGENT, url)

    async def fetch(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        etag: Optional[str] = None,
        last_modified: Optional[str] = None,
        max_bytes: int = MAX_FETCH_BYTES,
    ) -> FetchResponse:
        ok, err = validate_inu_url(url)
        if not ok:
            raise ValueError(err)

        host = (urlparse(url).hostname or "").strip().lower()
        async with self._get_semaphore(host):
            if not await self._is_allowed_by_robots(client, url):
                return FetchResponse(
                    status_code=403,
                    final_url=url,
                    content_type="",
                    etag=None,
                    last_modified=None,
                    text="",
                )
            await self._throttle(host)
            headers = {"User-Agent": USER_AGENT}
            if etag:
                headers["If-None-Match"] = etag
            if last_modified:
                headers["If-Modified-Since"] = last_modified

            status_code, final_url, resp_headers, encoding, raw = await fetch_inu_url_bounded(
                client,
                url,
                headers=headers,
                max_bytes=max_bytes,
            )
            content_type = resp_headers.get("content-type", "")
            resp_etag = resp_headers.get("etag")
            resp_last_mod = resp_headers.get("last-modified")
            if status_code == 304:
                return FetchResponse(
                    status_code=304,
                    final_url=final_url,
                    content_type=content_type,
                    etag=resp_etag or etag,
                    last_modified=resp_last_mod or last_modified,
                    text="",
                    not_modified=True,
                )
            decoded = raw.decode(encoding or "utf-8", errors="replace") if raw else ""
            return FetchResponse(
                status_code=status_code,
                final_url=final_url,
                content_type=content_type,
                etag=resp_etag,
                last_modified=resp_last_mod,
                text=decoded,
            )
