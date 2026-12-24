"""실시간 채팅 스트리밍 보호를 위한 시간대별 배치 LLM 동시성 게이트."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
from typing import AsyncIterator, Optional

from app.core.config import settings
from app.proactive.nudge_guard import KST

_NIGHT_START_HOUR = 2
_NIGHT_END_HOUR = 7

_day_sem: Optional[asyncio.Semaphore] = None
_night_sem: Optional[asyncio.Semaphore] = None
_day_limit: Optional[int] = None
_night_limit: Optional[int] = None


def is_night_batch_window(now_kst: Optional[datetime] = None) -> bool:
    local = (now_kst or datetime.now(KST)).astimezone(KST) if now_kst is None or now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    return _NIGHT_START_HOUR <= local.hour < _NIGHT_END_HOUR


def get_batch_llm_concurrency(now_kst: Optional[datetime] = None) -> int:
    if is_night_batch_window(now_kst):
        return max(1, int(settings.PROACTIVE_NIGHT_LLM_CONCURRENCY))
    return max(1, int(settings.PROACTIVE_DAY_LLM_CONCURRENCY))


def _get_semaphore(now_kst: Optional[datetime] = None) -> asyncio.Semaphore:
    global _day_sem, _night_sem, _day_limit, _night_limit
    if is_night_batch_window(now_kst):
        limit = max(1, int(settings.PROACTIVE_NIGHT_LLM_CONCURRENCY))
        if _night_sem is None or _night_limit != limit:
            _night_sem = asyncio.Semaphore(limit)
            _night_limit = limit
        return _night_sem
    limit = max(1, int(settings.PROACTIVE_DAY_LLM_CONCURRENCY))
    if _day_sem is None or _day_limit != limit:
        _day_sem = asyncio.Semaphore(limit)
        _day_limit = limit
    return _day_sem


@asynccontextmanager
async def batch_llm_slot(now_kst: Optional[datetime] = None) -> AsyncIterator[int]:
    """배치 LLM 호출 전 시간대별 세마포어 슬롯을 획득한다."""
    sem = _get_semaphore(now_kst)
    limit = get_batch_llm_concurrency(now_kst)
    async with sem:
        yield limit
