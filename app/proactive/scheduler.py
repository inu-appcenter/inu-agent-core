"""경량 비동기 선톡 스케줄러 (PROACTIVE_SCHEDULER_ENABLED=true & DB 활성 시 기동)."""
from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Optional

from app.core.config import settings
from app.core.logging import logger
from app.db.base import get_sessionmaker, is_db_enabled
from app.proactive.briefing_synthesizer import default_briefing_llm
from app.proactive.nudge_guard import KST
from app.proactive.service import (
    dispatch_scheduled_messages,
    poll_council_notices,
    poll_portal_notices,
    precompute_morning_briefings,
    run_briefings_for_time,
)


class ProactiveScheduler:
    def __init__(self) -> None:
        self._task: Optional[asyncio.Task[None]] = None
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._last_minute: str = ""
        self._precompute_done_day: str = ""
        self._precompute_running: bool = False

    def start(self) -> None:
        if not settings.PROACTIVE_SCHEDULER_ENABLED or not is_db_enabled():
            logger.info("[PROACTIVE_SCHED] disabled (PROACTIVE_SCHEDULER_ENABLED=false 또는 DB 미설정)")
            return
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._loop(), name="proactive-scheduler")
        logger.info("[PROACTIVE_SCHED] started")

    async def stop(self) -> None:
        for t in list(self._bg_tasks):
            t.cancel()
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None
        logger.info("[PROACTIVE_SCHED] stopped")

    def _spawn_bg(self, coro, name: str) -> None:
        task = asyncio.create_task(coro, name=name)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _acquire_tick_lock(self, lock_key: str, ttl_sec: int = 55) -> bool:
        """멀티 워커 환경에서 같은 틱을 한 워커만 실행하도록 Redis SET NX 락을 획득한다."""
        try:
            from app.core.redis_client import redis_manager

            client = await redis_manager.get_client()
            if client is not None:
                ok = await client.set(f"proactive:tick:{lock_key}", "1", nx=True, ex=ttl_sec)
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
                            await self._run_minute_tick(sm, now)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[PROACTIVE_SCHED] tick error ({type(exc).__name__})")
            await asyncio.sleep(20)

    async def _run_precompute_bg(self, sm, now: datetime) -> None:
        day_key = now.strftime("%Y-%m-%d")
        if self._precompute_running or self._precompute_done_day == day_key:
            return
        lock_key = f"precompute:{day_key}"
        done_key = f"proactive:precompute:done:{day_key}"
        if not await self._acquire_tick_lock(lock_key, ttl_sec=3600):
            return
        self._precompute_running = True
        try:
            async with sm() as session:
                pre = await precompute_morning_briefings(session, now_kst=now)
                logger.info(f"[PROACTIVE_SCHED] precompute {pre}")
            self._precompute_done_day = day_key
            try:
                from app.core.redis_client import redis_manager

                client = await redis_manager.get_client()
                if client is not None:
                    await client.set(done_key, "1", ex=86400)
            except Exception as exc:
                logger.debug(f"[PROACTIVE_SCHED] precompute done marker skipped ({type(exc).__name__})")
        except Exception as exc:
            logger.warning(f"[PROACTIVE_SCHED] precompute error ({type(exc).__name__})")
        finally:
            self._precompute_running = False

    async def _is_precompute_done(self, day_key: str) -> bool:
        if self._precompute_done_day == day_key:
            return True
        try:
            from app.core.redis_client import redis_manager

            client = await redis_manager.get_client()
            if client is not None:
                done = bool(await client.get(f"proactive:precompute:done:{day_key}"))
                if done:
                    self._precompute_done_day = day_key
                return done
        except Exception:
            pass
        return False

    async def _run_minute_tick(self, sm, now: datetime) -> None:
        # 1) 매 분: 예약 발송(SCHEDULED -> DELIVERED + FCM 배치)
        try:
            async with sm() as session:
                disp = await dispatch_scheduled_messages(session, now_kst=now)
                if disp.get("delivered", 0) > 0:
                    logger.info(f"[PROACTIVE_SCHED] dispatched scheduled {disp}")
        except Exception as exc:
            logger.warning(f"[PROACTIVE_SCHED] dispatch error ({type(exc).__name__})")

        # 2) 새벽 사전 생성 배치 (기본 04:00 KST, 재배포·재기동 시 04:00~07:59 구간 내 1회 보충 실행)
        pre_hour = int(settings.PROACTIVE_PRECOMPUTE_HOUR_KST)
        if pre_hour <= now.hour < 8 and not await self._is_precompute_done(now.strftime("%Y-%m-%d")):
            self._spawn_bg(self._run_precompute_bg(sm, now), name=f"precompute-{now.strftime('%Y%m%d')}")

        # 3) 사전 생성 미적중/신규 가입 유저 보완 즉시 브리핑 (날씨·학식·스냅샷 + LLM 합성 단일 경로)
        try:
            async with sm() as session:
                res = await run_briefings_for_time(session, now_kst=now, llm_fn=default_briefing_llm)
                if res.get("sent", 0) > 0:
                    logger.info(f"[PROACTIVE_SCHED] briefings {res}")
        except Exception as exc:
            logger.warning(f"[PROACTIVE_SCHED] briefing error ({type(exc).__name__})")

        # 4) 매 정시: 본교 대표 공지 + 총학생회 최신 공지 폴링 (백그라운드 태스크)
        if now.minute == 5:
            async def _poll():
                try:
                    async with sm() as session:
                        p_res = await poll_portal_notices(session, now_kst=now)
                        if p_res.get("processed", 0) > 0:
                            logger.info(f"[PROACTIVE_SCHED] portal notices {p_res}")
                except Exception as exc:
                    logger.warning(f"[PROACTIVE_SCHED] portal poll error ({type(exc).__name__})")
                try:
                    async with sm() as session:
                        c_res = await poll_council_notices(session, now_kst=now)
                        if c_res.get("sent", 0) > 0:
                            logger.info(f"[PROACTIVE_SCHED] council notices {c_res}")
                except Exception as exc:
                    logger.warning(f"[PROACTIVE_SCHED] council poll error ({type(exc).__name__})")

            self._spawn_bg(_poll(), name=f"notice-poll-{now.strftime('%Y%m%d%H')}")

        # 5) Stage 2: D+1~D+7 활용법 드립 (14:00 KST) & 일요일 03:00 기억 통합
        if now.hour == 14 and now.minute == 0:
            try:
                from app.proactive.drip_tips import run_drip_tips

                async with sm() as session:
                    tip_res = await run_drip_tips(session, now_kst=now)
                    if tip_res.get("sent", 0) > 0:
                        logger.info(f"[PROACTIVE_SCHED] drip tips {tip_res}")
            except ImportError:
                pass
            except Exception as exc:
                logger.warning(f"[PROACTIVE_SCHED] drip tips error ({type(exc).__name__})")

        if now.weekday() == 6 and now.hour == 3 and now.minute == 0:
            try:
                from app.proactive.memory_extractor import consolidate_all_memories

                async with sm() as session:
                    cons = await consolidate_all_memories(session)
                    logger.info(f"[PROACTIVE_SCHED] memory consolidate {cons}")
            except ImportError:
                pass
            except Exception as exc:
                logger.warning(f"[PROACTIVE_SCHED] memory consolidate error ({type(exc).__name__})")

        # 6) 커뮤니티 트랙 1 워커 (시간대 가중치 랜덤 슬롯 + 5분 간격 글별 랜덤 지연 댓글)
        if settings.COMMUNITY_BOT_ENABLED and (8 <= now.hour <= 23 or now.hour <= 1):
            async def _run_community():
                try:
                    from app.community.schedule_plan import get_or_create_daily_slots
                    from app.community.worker import run_community_post_cycle, run_community_reply_cycle

                    hhmm = now.strftime("%H:%M")
                    slots = await get_or_create_daily_slots(now, int(settings.COMMUNITY_BOT_DAILY_POST_LIMIT))
                    should_post = hhmm in slots
                    should_reply = (now.minute % 5 == 0)
                    if not should_post and not should_reply:
                        return
                    async with sm() as session:
                        if should_post:
                            p_res = await run_community_post_cycle(session, now_kst=now)
                            logger.info(f"[COMMUNITY_BOT] post cycle {p_res}")
                        if should_reply:
                            r_res = await run_community_reply_cycle(session, now_kst=now)
                            logger.info(f"[COMMUNITY_BOT] reply cycle {r_res}")
                except Exception as exc:
                    logger.warning(f"[COMMUNITY_BOT] tick error ({type(exc).__name__})")

            self._spawn_bg(_run_community(), name=f"community-bot-{now.strftime('%Y%m%d%H%M')}")

        # 6-2) 커뮤니티 트랙 2: 횃불이 AI 자율 이슈 큐레이션 (08:00~22:00 매 30분 스캔)
        if settings.COMMUNITY_BOT_ENABLED and 8 <= now.hour < 22 and now.minute in (0, 30):
            async def _run_ai_curator():
                try:
                    from app.community.ai_curator import run_ai_curation_cycle

                    async with sm() as session:
                        a_res = await run_ai_curation_cycle(session, now_kst=now)
                        logger.info(f"[AI_CURATOR] cycle {a_res}")
                except Exception as exc:
                    logger.warning(f"[AI_CURATOR] tick error ({type(exc).__name__})")

            self._spawn_bg(_run_ai_curator(), name=f"ai-curator-{now.strftime('%Y%m%d%H%M')}")

        # 7) 사용자 예약 작업 실행
        await self._run_due_jobs(sm, now)

    @staticmethod
    async def _run_due_jobs(sm, now_kst: datetime) -> None:
        from datetime import timedelta, timezone
        from sqlalchemy import or_, select
        from app.api.v1.jobs import execute_and_record_job
        from app.db.models import AgentJob

        hhmm = now_kst.strftime("%H:%M")
        minute_tag = now_kst.strftime("%Y-%m-%d %H:%M")
        now_utc = now_kst.astimezone(timezone.utc)
        weekday_idx = now_kst.weekday()  # 0=월..6=일
        is_weekday = weekday_idx < 5
        async with sm() as session:
            # 1) 만료된 활성 작업(SERVER/DEVICE 공통) 자동 종료
            expired_rows = (
                await session.execute(
                    select(AgentJob).where(
                        AgentJob.enabled.is_(True),
                        AgentJob.expires_at.is_not(None),
                        AgentJob.expires_at <= now_utc,
                    )
                )
            ).scalars().all()
            if expired_rows:
                for ex in expired_rows:
                    ex.enabled = False
                    ex.last_status = "EXPIRED"
                await session.commit()

            # 2) SERVER 실행 대상 작업만 조회 (DEVICE는 단말기 워커가 풀링)
            job_ids = list(
                (
                    await session.execute(
                        select(AgentJob.id).where(
                            AgentJob.enabled.is_(True),
                            AgentJob.execution_side == "SERVER",
                            or_(
                                AgentJob.repeat_type == "INTERVAL",
                                AgentJob.target_time == hhmm,
                            ),
                        )
                    )
                ).scalars().all()
            )
        for job_id in job_ids:
            try:
                async with sm() as job_session:
                    job = (
                        await job_session.execute(select(AgentJob).where(AgentJob.id == job_id))
                    ).scalar_one_or_none()
                    if job is None or not job.enabled or job.execution_side != "SERVER":
                        continue
                    if job.repeat_type == "WEEKDAYS" and not is_weekday:
                        continue
                    if job.repeat_type == "WEEKLY":
                        days = [int(d) for d in (job.weekdays_json or []) if isinstance(d, (int, str)) and str(d).isdigit()]
                        if weekday_idx not in days:
                            continue
                    if job.repeat_type == "INTERVAL":
                        interval_min = max(1, int(job.interval_minutes or 60))
                        gap_tolerance_sec = max(30, interval_min * 60 - 20)
                        if job.last_run_at is not None:
                            last_utc = (
                                job.last_run_at.astimezone(timezone.utc)
                                if job.last_run_at.tzinfo
                                else job.last_run_at.replace(tzinfo=timezone.utc)
                            )
                            if (now_utc - last_utc).total_seconds() < gap_tolerance_sec:
                                continue
                    elif job.last_run_at is not None:
                        last_local = (
                            job.last_run_at.astimezone(KST)
                            if job.last_run_at.tzinfo
                            else job.last_run_at.replace(tzinfo=KST)
                        )
                        if last_local.strftime("%Y-%m-%d %H:%M") == minute_tag:
                            continue
                    await execute_and_record_job(job_session, job, manual=False)
            except Exception as exc:
                logger.warning(f"[PROACTIVE_SCHED] job={job_id} error ({type(exc).__name__})")


proactive_scheduler = ProactiveScheduler()
