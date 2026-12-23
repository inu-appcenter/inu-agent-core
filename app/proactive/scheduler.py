"""경량 비동기 선톡 스케줄러 (PROACTIVE_SCHEDULER_ENABLED=true일 때만 기동)."""
from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Optional

from app.core.config import settings
from app.core.logging import logger
from app.db.base import get_sessionmaker, is_db_enabled
from app.proactive.nudge_guard import KST
from app.proactive.service import run_briefings_for_time


class ProactiveScheduler:
    def __init__(self) -> None:
        self._task: Optional[asyncio.Task[None]] = None
        self._last_minute: str = ""

    def start(self) -> None:
        if not settings.PROACTIVE_SCHEDULER_ENABLED or not is_db_enabled():
            logger.info("[PROACTIVE_SCHED] disabled (PROACTIVE_SCHEDULER_ENABLED=false 또는 DB 미설정)")
            return
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._loop(), name="proactive-scheduler")
        logger.info("[PROACTIVE_SCHED] started")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None
        logger.info("[PROACTIVE_SCHED] stopped")

    async def _acquire_tick_lock(self, minute_key: str) -> bool:
        """멀티 워커 환경에서 같은 분 틱을 한 워커만 실행하도록 Redis SET NX 락을 획득한다."""
        try:
            from app.core.redis_client import redis_manager

            client = redis_manager.get_client()
            if client is not None:
                ok = await client.set(f"proactive:tick:{minute_key}", "1", nx=True, ex=55)
                return bool(ok)
        except Exception as exc:
            logger.debug(f"[PROACTIVE_SCHED] redis lock unavailable ({type(exc).__name__}), falling back to local")
        return True

    async def _loop(self) -> None:
        while True:
            try:
                now = datetime.now(KST)
                minute_key = now.strftime("%Y-%m-%d %H:%M")
                if minute_key != self._last_minute:
                    self._last_minute = minute_key
                    if await self._acquire_tick_lock(minute_key):
                        sm = get_sessionmaker()
                        if sm is not None:
                            async with sm() as session:
                                res = await run_briefings_for_time(session, now_kst=now)
                                if res.get("sent", 0) > 0:
                                    logger.info(f"[PROACTIVE_SCHED] briefings {res}")
                            await self._run_due_jobs(sm, now)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[PROACTIVE_SCHED] tick error ({type(exc).__name__})")
            await asyncio.sleep(30)

    @staticmethod
    async def _run_due_jobs(sm, now_kst: datetime) -> None:
        from sqlalchemy import select
        from app.api.v1.jobs import execute_and_record_job
        from app.db.models import AgentJob

        hhmm = now_kst.strftime("%H:%M")
        minute_tag = now_kst.strftime("%Y-%m-%d %H:%M")
        is_weekday = now_kst.weekday() < 5
        async with sm() as session:
            jobs = (
                await session.execute(
                    select(AgentJob).where(AgentJob.enabled.is_(True), AgentJob.target_time == hhmm)
                )
            ).scalars().all()
            for job in jobs:
                if job.repeat_type == "WEEKDAYS" and not is_weekday:
                    continue
                if job.last_run_at is not None:
                    last_local = job.last_run_at.astimezone(KST) if job.last_run_at.tzinfo else job.last_run_at.replace(tzinfo=KST)
                    if last_local.strftime("%Y-%m-%d %H:%M") == minute_tag:
                        continue
                try:
                    await execute_and_record_job(session, job, manual=False)
                except Exception as exc:
                    logger.warning(f"[PROACTIVE_SCHED] job={job.id} error ({type(exc).__name__})")


proactive_scheduler = ProactiveScheduler()
