"""선톡 오케스트레이터: 공지 구조화 -> 매칭 -> Quiet Nudge -> 스레드 적재(즉시/예약) -> 채널 발송."""
from __future__ import annotations

import asyncio
import hashlib
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import logger
from app.db.models import (
    AgentCampusSnapshot,
    AgentDeliveryChannel,
    AgentDeliveryLog,
    AgentJob,
    AgentMemory,
    AgentMessage,
    AgentProfile,
    NoticeStructuredCache,
)
from app.proactive.briefing_synthesizer import BriefingLLMFn, default_briefing_llm, synthesize_morning_briefing
from app.proactive.channels import ChannelAdapter, DirectFcmAdapter
from app.proactive.composer import (
    ComposedProactive,
    DeliveryMatchDecision,
    KnowledgeFn,
    classify_delivery_tier,
    compose_morning_briefing,
    compose_notice_alert,
    deduplicate_by_title,
    evaluate_delivery_match,
    personalize_notice_alert,
)
from app.proactive.crawler_bridge import _PAGINATION_TITLE_RE
from app.proactive.notice_extractor import (
    LLMExtractFn,
    RawNotice,
    compute_notice_key,
    default_llm_extract,
    extract_and_cache_notice,
)
from app.proactive.nudge_guard import BRIEFING_EVENT_PREFIX, KST, evaluate_nudge
from app.proactive.open_loops import list_upcoming_open_loops, upsert_open_loop_from_notice
from app.proactive.portal_public_feed import (
    get_recent_council_notices,
    get_recent_portal_raw_notices,
    get_songdo_weather,
    get_today_cafeteria,
    get_upcoming_campus_schedules,
)

# 단독 앱(inu-agent-app) 직접 FCM 푸시 단일 채널 기준. INTIP/유니돔 푸시는 사용하지 않는다.
DEFAULT_ADAPTERS: Dict[str, ChannelAdapter] = {
    "AGENT_APP_PUSH": DirectFcmAdapter(),
}
_UPDATE_TITLE_MARKERS = ("연장", "변경", "취소", "정정")
_PUSH_TITLE_MAP = {
    "MORNING_BRIEF": "아침 브리핑",
    "TIP": "캠퍼스 활용법",
    "NOTICE_UPDATE": "일정 변경 안내",
    "RESULT_ALERT": "결과 발표 안내",
}


def _as_kst(dt: Optional[datetime]) -> datetime:
    if dt is None:
        return datetime.now(KST)
    return dt.astimezone(KST) if dt.tzinfo else dt.replace(tzinfo=KST)


def _compute_jittered_delivery_utc(user_id: str, briefing_time: str, now_kst: datetime) -> datetime:
    """briefing_time 기준 hash(user_id) % jitter 분으로 분산 발송 시각(UTC)을 계산한다."""
    local = _as_kst(now_kst)
    parts = (briefing_time or "08:00").split(":")
    h, m = (int(parts[0]), int(parts[1])) if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit() else (8, 0)
    base = local.replace(hour=h, minute=m, second=0, microsecond=0)
    jitter_window = max(0, int(settings.PROACTIVE_BRIEFING_JITTER_MINUTES))
    if jitter_window > 0:
        bucket = int(hashlib.sha256(user_id.encode("utf-8")).hexdigest()[:8], 16) % jitter_window
        base = base + timedelta(minutes=bucket - (jitter_window // 2))
    return base.astimezone(timezone.utc)


async def _push_to_user_channels(
    session: AsyncSession,
    user_id: str,
    title: str,
    body_text: str,
    message_id: int,
    adapters: Dict[str, ChannelAdapter],
) -> str:
    channels = (
        await session.execute(
            select(AgentDeliveryChannel).where(
                AgentDeliveryChannel.user_id == user_id,
                AgentDeliveryChannel.enabled.is_(True),
            )
        )
    ).scalars().all()
    pushed_channel = "IN_APP"
    for ch in channels:
        adapter = adapters.get(ch.channel_type)
        if adapter is None:
            continue
        ok = await adapter.send(ch.external_target_id, title, body_text, message_id)
        if ok:
            pushed_channel = ch.channel_type
    return pushed_channel


async def _deliver_to_user(
    session: AsyncSession,
    profile: AgentProfile,
    event_key: str,
    source_type: str,
    composed: ComposedProactive,
    adapters: Dict[str, ChannelAdapter],
    now_kst: datetime,
    *,
    scheduled_for_utc: Optional[datetime] = None,
) -> tuple[bool, str]:
    decision = await evaluate_nudge(
        session=session,
        profile=profile,
        event_key=event_key,
        topic_tags=composed.topic_tags,
        now_kst=now_kst,
        is_briefing=event_key.startswith(BRIEFING_EVENT_PREFIX),
    )
    if not decision.allowed:
        return False, decision.reason

    sent_at_utc = scheduled_for_utc or _as_kst(now_kst).astimezone(timezone.utc)
    log_entry = AgentDeliveryLog(
        user_id=profile.user_id,
        event_key=event_key,
        channel_type="SCHEDULED" if scheduled_for_utc is not None else "IN_APP",
        sent_at=sent_at_utc,
    )
    try:
        async with session.begin_nested():
            session.add(log_entry)
            await session.flush()
    except IntegrityError:
        return False, "duplicate_event"

    body_text = composed.body
    if decision.throttle_notice:
        body_text = (
            f"{body_text}\n\n최근 선톡을 자주 안 보셔서 여쭤봐요. "
            "알림 빈도를 줄이거나 잠시 꺼드릴 수도 있어요."
        )

    is_scheduled = scheduled_for_utc is not None
    msg = AgentMessage(
        user_id=profile.user_id,
        role="PROACTIVE",
        source_type=source_type,
        content=body_text,
        cards_json=composed.cards or None,
        actions_json=composed.actions or None,
        delivery_status="SCHEDULED" if is_scheduled else "DELIVERED",
        scheduled_for=scheduled_for_utc,
    )
    session.add(msg)
    await session.commit()
    await session.refresh(msg)

    if is_scheduled:
        return True, "SCHEDULED"

    try:
        pushed_channel = await _push_to_user_channels(
            session, profile.user_id, composed.title, body_text, msg.id, adapters
        )
    except Exception as exc:
        logger.warning(f"[PROACTIVE] push failed user={profile.user_id} ({type(exc).__name__})")
        pushed_channel = "IN_APP"

    if pushed_channel != "IN_APP":
        log_entry.channel_type = pushed_channel
        await session.commit()
    return True, pushed_channel


async def _prefetch_memory_matches(
    session: AsyncSession,
    notice: NoticeStructuredCache,
) -> Dict[str, Any]:
    """공지 임베딩이 있을 때 유사 기억을 가진 유저 맵을 1회 선조회한다."""
    if notice.embedding is None:
        return {}
    try:
        from app.proactive.vector_matcher import match_memories_for_notice

        matches = await match_memories_for_notice(session, notice)
        return {m.user_id: m for m in matches}
    except ImportError:
        return {}
    except Exception as exc:
        logger.warning(f"[PROACTIVE] memory prefetch skipped ({type(exc).__name__})")
        return {}


async def ingest_and_dispatch_notice(
    session: AsyncSession,
    raw: RawNotice,
    now_kst: Optional[datetime] = None,
    llm_fn: Optional[LLMExtractFn] = None,
    knowledge_fn: Optional[KnowledgeFn] = None,
    adapters: Optional[Dict[str, ChannelAdapter]] = None,
    embedder=None,
) -> Dict[str, Any]:
    now = _as_kst(now_kst)
    notice_key = compute_notice_key(raw.url, raw.title)
    existed_before = (
        await session.execute(
            select(NoticeStructuredCache.notice_key).where(NoticeStructuredCache.notice_key == notice_key)
        )
    ).scalar_one_or_none() is not None

    notice, cache_hit = await extract_and_cache_notice(session, raw, llm_fn=llm_fn, embedder=embedder)
    is_update = (not cache_hit and existed_before) or any(m in (notice.title or "") for m in _UPDATE_TITLE_MARKERS)

    mem_by_uid = await _prefetch_memory_matches(session, notice)

    profiles = (
        await session.execute(select(AgentProfile).where(AgentProfile.proactive_opt_in.is_(True)))
    ).scalars().all()

    immediate_entries: List[tuple[AgentProfile, DeliveryMatchDecision]] = []
    briefing_only = 0
    for p in profiles:
        mem = mem_by_uid.get(p.user_id)
        decision = evaluate_delivery_match(
            notice,
            p,
            now,
            memory_hint=mem.fact_text if mem is not None else None,
        )
        if decision.tier == "immediate":
            immediate_entries.append((p, decision))
        elif decision.tier == "briefing":
            briefing_only += 1

    sent = 0
    skipped: Dict[str, int] = {}
    used_adapters = adapters if adapters is not None else DEFAULT_ADAPTERS

    if immediate_entries:
        base_composed = await compose_notice_alert(notice, knowledge_fn=knowledge_fn)
        source_type = "RESULT_ALERT" if notice.is_result_notice else ("NOTICE_UPDATE" if is_update else "NOTICE_ALERT")
        event_suffix = f":{notice.content_hash[:8]}" if (is_update and notice.content_hash) else ""
        event_key = f"notice:{notice.notice_key}{event_suffix}"
        for p, decision in immediate_entries:
            try:
                personalized = personalize_notice_alert(base_composed, notice, decision)
                await upsert_open_loop_from_notice(session, p.user_id, notice)
                await session.commit()
                ok, reason = await _deliver_to_user(
                    session, p, event_key, source_type, personalized, used_adapters, now
                )
                if ok:
                    sent += 1
                else:
                    skipped[reason] = skipped.get(reason, 0) + 1
            except Exception as exc:
                await session.rollback()
                logger.warning(f"[PROACTIVE] notice deliver failed user={p.user_id} ({type(exc).__name__})")
                skipped["error"] = skipped.get("error", 0) + 1

    # Stage 2 벡터 역매칭 훅 (규칙 매칭에서 빠진 잔여 기억 매칭 유저를 커버)
    if notice.embedding is not None:
        try:
            from app.proactive.vector_matcher import dispatch_vector_matched_notice

            vm_res = await dispatch_vector_matched_notice(
                session=session,
                notice=notice,
                already_sent_user_ids={p.user_id for p, _ in immediate_entries},
                now_kst=now,
                adapters=used_adapters,
            )
            sent += int(vm_res.get("sent", 0))
        except ImportError:
            pass
        except Exception as exc:
            logger.warning(f"[PROACTIVE] vector match skipped ({type(exc).__name__})")

    return {
        "noticeKey": notice.notice_key,
        "cacheHit": cache_hit,
        "isUpdate": is_update,
        "matched": len(immediate_entries),
        "briefingQueued": briefing_only,
        "sent": sent,
        "skipped": skipped,
    }


async def _load_user_memories_and_loops(
    session: AsyncSession,
    user_id: str,
    now_kst: datetime,
) -> tuple[List[str], list]:
    now_utc = _as_kst(now_kst).astimezone(timezone.utc)
    mem_rows = (
        await session.execute(
            select(AgentMemory)
            .where(AgentMemory.user_id == user_id)
            .order_by(AgentMemory.id.desc())
            .limit(10)
        )
    ).scalars().all()
    user_memories = [
        m.fact_text
        for m in mem_rows
        if m.expires_at is None
        or (m.expires_at if m.expires_at.tzinfo else m.expires_at.replace(tzinfo=timezone.utc)) > now_utc
    ][:5]
    open_loops = await list_upcoming_open_loops(session, user_id, _as_kst(now_kst), limit=4)
    return user_memories, open_loops


async def _load_watch_highlights(session: AsyncSession, user_id: str, now_kst: datetime) -> List[str]:
    """최근 24시간 내 감지된 감시 결과 및 현재 활성 감시 요약을 브리핑 컨텍스트로 만든다."""
    cutoff = now_kst.astimezone(timezone.utc) - timedelta(hours=24)
    highlights: List[str] = []
    rows = (
        await session.execute(
            select(AgentJob)
            .where(AgentJob.user_id == user_id)
            .order_by(AgentJob.last_triggered_at.desc().nullslast(), AgentJob.id.desc())
            .limit(20)
        )
    ).scalars().all()
    recent_hits = 0
    active_watches = 0
    for j in rows:
        if j.last_triggered_at is not None and j.last_summary:
            trig = j.last_triggered_at.astimezone(timezone.utc) if j.last_triggered_at.tzinfo else j.last_triggered_at.replace(tzinfo=timezone.utc)
            if trig >= cutoff and recent_hits < 3:
                highlights.append(f"[최근 감지] {j.last_summary}")
                recent_hits += 1
        if j.enabled and (j.execution_side == "DEVICE" or j.repeat_type == "INTERVAL") and active_watches < 3:
            side_label = "기기 감시 중" if j.execution_side == "DEVICE" else "서버 감시 중"
            highlights.append(f"[{side_label}] {j.goal or j.title}")
            active_watches += 1
    return highlights


def _is_usable_briefing_notice(notice: NoticeStructuredCache) -> bool:
    """그누보드 목록 페이지 오수집 등 브리핑에 부적합한 캐시 행을 걸러낸다."""
    low_url = (notice.url or "").strip().lower()
    if "/bbs/board.php" in low_url and "wr_id=" not in low_url:
        return False
    if _PAGINATION_TITLE_RE.search(notice.title or ""):
        return False
    return True


async def precompute_morning_briefings(
    session: AsyncSession,
    now_kst: Optional[datetime] = None,
    *,
    llm_fn: Optional[BriefingLLMFn] = default_briefing_llm,
    weather: Optional[str] = None,
    cafeteria: Optional[str] = None,
    schedules_all: Optional[List[Dict[str, str]]] = None,
    adapters: Optional[Dict[str, ChannelAdapter]] = None,
) -> Dict[str, Any]:
    """새벽 유휴 GPU로 활성 구독자의 아침 브리핑을 사전 생성(SCHEDULED)한다."""
    now = _as_kst(now_kst)
    event_key = f"{BRIEFING_EVENT_PREFIX}{now.strftime('%Y-%m-%d')}"

    profiles = (
        await session.execute(
            select(AgentProfile).where(
                AgentProfile.proactive_opt_in.is_(True),
                AgentProfile.briefing_enabled.is_(True),
            )
        )
    ).scalars().all()
    if not profiles:
        return {"targeted": 0, "scheduled": 0, "skipped": {}}

    shared_weather = weather if weather is not None else await get_songdo_weather()
    shared_cafeteria = cafeteria if cafeteria is not None else await get_today_cafeteria(now)
    shared_schedules = schedules_all if schedules_all is not None else await get_upcoming_campus_schedules(now, days_ahead=3)

    since = now.astimezone(timezone.utc) - timedelta(days=2)
    recent_notices = list(
        (
            await session.execute(
                select(NoticeStructuredCache)
                .where(NoticeStructuredCache.extracted_at >= since)
                .order_by(NoticeStructuredCache.extracted_at.desc())
                .limit(40)
            )
        ).scalars().all()
    )

    used_adapters = adapters if adapters is not None else DEFAULT_ADAPTERS
    scheduled = 0
    skipped: Dict[str, int] = {}
    for p in profiles:
        try:
            matched_notices = deduplicate_by_title([
                n
                for n in recent_notices
                if _is_usable_briefing_notice(n) and classify_delivery_tier(n, p, now) in ("immediate", "briefing")
            ])
            user_memories, open_loops = await _load_user_memories_and_loops(session, p.user_id, now)
            open_loops = deduplicate_by_title(open_loops)
            snapshot = None
            if getattr(p, "campus_snapshot_opt_in", False):
                snapshot = (
                    await session.execute(select(AgentCampusSnapshot).where(AgentCampusSnapshot.user_id == p.user_id))
                ).scalar_one_or_none()
            watch_highlights = await _load_watch_highlights(session, p.user_id, now)
            composed = await synthesize_morning_briefing(
                p,
                matched_notices,
                shared_schedules,
                shared_weather,
                now,
                cafeteria=shared_cafeteria,
                memories=user_memories,
                open_loops=open_loops,
                snapshot=snapshot,
                watch_highlights=watch_highlights,
                llm_fn=llm_fn,
            )
            if composed is None:
                skipped["empty_briefing"] = skipped.get("empty_briefing", 0) + 1
                continue
            scheduled_utc = _compute_jittered_delivery_utc(p.user_id, p.briefing_time, now)
            ok, reason = await _deliver_to_user(
                session,
                p,
                event_key,
                "MORNING_BRIEF",
                composed,
                used_adapters,
                now,
                scheduled_for_utc=scheduled_utc,
            )
            if ok:
                scheduled += 1
            else:
                skipped[reason] = skipped.get(reason, 0) + 1
        except Exception as exc:
            await session.rollback()
            logger.warning(f"[PROACTIVE] precompute failed user={p.user_id} ({type(exc).__name__})")
            skipped["error"] = skipped.get("error", 0) + 1

    return {"targeted": len(profiles), "scheduled": scheduled, "skipped": skipped}


async def dispatch_scheduled_messages(
    session: AsyncSession,
    now_kst: Optional[datetime] = None,
    *,
    adapters: Optional[Dict[str, ChannelAdapter]] = None,
    max_batch: int = 200,
) -> Dict[str, Any]:
    """scheduled_for가 도래한 예약 메시지를 원자적으로 점유해 DELIVERED로 전환하고 비동기 배치로 푸시 발송한다."""
    now = _as_kst(now_kst)
    now_utc = now.astimezone(timezone.utc)
    used_adapters = adapters if adapters is not None else DEFAULT_ADAPTERS

    stmt = (
        select(AgentMessage)
        .where(
            AgentMessage.delivery_status == "SCHEDULED",
            AgentMessage.scheduled_for.is_not(None),
            AgentMessage.scheduled_for <= now_utc,
        )
        .order_by(AgentMessage.scheduled_for.asc())
        .limit(max_batch)
    )
    if session.bind is not None and session.bind.dialect.name == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)

    due_rows = list((await session.execute(stmt)).scalars().all())
    if not due_rows:
        return {"delivered": 0, "pushed": 0, "cancelled": 0}

    user_ids = list({m.user_id for m in due_rows})
    prof_rows = (
        await session.execute(select(AgentProfile).where(AgentProfile.user_id.in_(user_ids)))
    ).scalars().all()
    prof_by_uid = {p.user_id: p for p in prof_rows}

    deliver_rows: List[AgentMessage] = []
    cancelled = 0
    for msg in due_rows:
        prof = prof_by_uid.get(msg.user_id)
        is_allowed = prof is not None and prof.proactive_opt_in and (
            msg.source_type != "MORNING_BRIEF" or prof.briefing_enabled
        )
        if not is_allowed:
            msg.delivery_status = "CANCELLED"
            cancelled += 1
        else:
            msg.delivery_status = "DELIVERED"
            deliver_rows.append(msg)
    await session.commit()

    if not deliver_rows:
        return {"delivered": 0, "pushed": 0, "cancelled": cancelled}

    deliver_uids = list({m.user_id for m in deliver_rows})
    ch_rows = (
        await session.execute(
            select(AgentDeliveryChannel).where(
                AgentDeliveryChannel.user_id.in_(deliver_uids),
                AgentDeliveryChannel.enabled.is_(True),
            )
        )
    ).scalars().all()
    channels_by_uid: Dict[str, List[AgentDeliveryChannel]] = {}
    for ch in ch_rows:
        channels_by_uid.setdefault(ch.user_id, []).append(ch)

    sem = asyncio.Semaphore(20)

    async def _send_one(m: AgentMessage) -> bool:
        async with sem:
            sent_any = False
            title = _PUSH_TITLE_MAP.get(m.source_type, "에이전트 알림")
            for ch in channels_by_uid.get(m.user_id, []):
                adapter = used_adapters.get(ch.channel_type)
                if adapter is None:
                    continue
                try:
                    if await adapter.send(ch.external_target_id, title, m.content[:240], m.id):
                        sent_any = True
                except Exception as exc:
                    logger.warning(f"[PROACTIVE] scheduled push failed msg={m.id} ({type(exc).__name__})")
            return sent_any

    results = await asyncio.gather(*(_send_one(m) for m in deliver_rows), return_exceptions=False)
    pushed = sum(1 for r in results if r)
    return {"delivered": len(deliver_rows), "pushed": pushed, "cancelled": cancelled}


async def run_briefings_for_time(
    session: AsyncSession,
    now_kst: Optional[datetime] = None,
    schedules_by_user: Optional[Dict[str, List[Dict[str, str]]]] = None,
    weather: Optional[str] = None,
    adapters: Optional[Dict[str, ChannelAdapter]] = None,
    *,
    cafeteria: Optional[str] = None,
    llm_fn: Optional[BriefingLLMFn] = None,
) -> Dict[str, Any]:
    """사전 생성 미적중/신규 가입 유저 보완 및 테스트용 브리핑 실행기 (synthesize_morning_briefing 단일 경로)."""
    now = _as_kst(now_kst)
    hhmm = now.strftime("%H:%M")
    event_key = f"{BRIEFING_EVENT_PREFIX}{now.strftime('%Y-%m-%d')}"

    profiles = (
        await session.execute(
            select(AgentProfile).where(
                AgentProfile.proactive_opt_in.is_(True),
                AgentProfile.briefing_enabled.is_(True),
                AgentProfile.briefing_time == hhmm,
            )
        )
    ).scalars().all()
    if not profiles:
        return {"time": hhmm, "targeted": 0, "sent": 0, "skipped": {}}

    has_portal = bool((settings.INU_PORTAL_SERVER_URL or "").strip())
    shared_weather = weather if weather is not None else (await get_songdo_weather() if has_portal else None)
    shared_cafeteria = cafeteria if cafeteria is not None else (await get_today_cafeteria(now) if has_portal else None)
    shared_schedules = (
        await get_upcoming_campus_schedules(now, days_ahead=3)
        if (schedules_by_user is None and has_portal)
        else []
    )

    since = now.astimezone(timezone.utc) - timedelta(days=2)
    recent_notices = list(
        (
            await session.execute(
                select(NoticeStructuredCache)
                .where(NoticeStructuredCache.extracted_at >= since)
                .order_by(NoticeStructuredCache.extracted_at.desc())
                .limit(40)
            )
        ).scalars().all()
    )

    used_adapters = adapters if adapters is not None else DEFAULT_ADAPTERS
    sent = 0
    skipped: Dict[str, int] = {}
    for p in profiles:
        try:
            matched_notices = deduplicate_by_title([
                n
                for n in recent_notices
                if _is_usable_briefing_notice(n) and classify_delivery_tier(n, p, now) in ("immediate", "briefing")
            ])
            user_schedules = (
                schedules_by_user.get(p.user_id, [])
                if schedules_by_user is not None
                else shared_schedules
            )
            user_memories, open_loops = await _load_user_memories_and_loops(session, p.user_id, now)
            open_loops = deduplicate_by_title(open_loops)
            snapshot = None
            if getattr(p, "campus_snapshot_opt_in", False):
                snapshot = (
                    await session.execute(select(AgentCampusSnapshot).where(AgentCampusSnapshot.user_id == p.user_id))
                ).scalar_one_or_none()
            watch_highlights = await _load_watch_highlights(session, p.user_id, now)
            composed = await synthesize_morning_briefing(
                p,
                matched_notices,
                user_schedules,
                shared_weather,
                now,
                cafeteria=shared_cafeteria,
                memories=user_memories,
                open_loops=open_loops,
                snapshot=snapshot,
                watch_highlights=watch_highlights,
                llm_fn=llm_fn,
            )
            if composed is None:
                skipped["empty_briefing"] = skipped.get("empty_briefing", 0) + 1
                continue
            ok, reason = await _deliver_to_user(
                session, p, event_key, "MORNING_BRIEF", composed, used_adapters, now
            )
            if ok:
                sent += 1
            else:
                skipped[reason] = skipped.get(reason, 0) + 1
        except Exception as exc:
            await session.rollback()
            logger.warning(f"[PROACTIVE] briefing failed user={p.user_id} ({type(exc).__name__})")
            skipped["error"] = skipped.get("error", 0) + 1

    return {"time": hhmm, "targeted": len(profiles), "sent": sent, "skipped": skipped}


async def poll_portal_notices(
    session: AsyncSession,
    now_kst: Optional[datetime] = None,
    embedder=None,
    limit: int = 15,
    days: int = 4,
) -> Dict[str, Any]:
    """본교 대표 공지(/api/notices)를 폴링해 source='inu_main'으로 선톡 엔진에 투입한다."""
    used_embedder = embedder
    if used_embedder is None and (settings.CRAWLER_EMBEDDING_BASE_URL or settings.LLM_BASE_URL):
        try:
            from app.crawler.embedder import default_embedder

            used_embedder = default_embedder()
        except Exception as exc:
            logger.debug(f"[PROACTIVE] portal embedder init skipped ({type(exc).__name__})")
            used_embedder = None

    notices = await get_recent_portal_raw_notices(limit=limit, days=days, now_kst=now_kst)
    processed = 0
    sent = 0
    for raw in notices:
        try:
            res = await ingest_and_dispatch_notice(
                session,
                raw,
                now_kst=now_kst,
                llm_fn=default_llm_extract,
                embedder=used_embedder,
            )
            processed += 1
            sent += int(res.get("sent", 0))
        except Exception as exc:
            await session.rollback()
            logger.warning(f"[PROACTIVE] portal notice failed ({type(exc).__name__})")
    return {"processed": processed, "sent": sent}


async def poll_council_notices(
    session: AsyncSession,
    now_kst: Optional[datetime] = None,
    embedder=None,
) -> Dict[str, Any]:
    """총학생회 최신 공지를 폴링해 선톡 엔진에 투입한다."""
    used_embedder = embedder
    if used_embedder is None and (settings.CRAWLER_EMBEDDING_BASE_URL or settings.LLM_BASE_URL):
        try:
            from app.crawler.embedder import default_embedder

            used_embedder = default_embedder()
        except Exception as exc:
            logger.debug(f"[PROACTIVE] council embedder init skipped ({type(exc).__name__})")
            used_embedder = None

    notices = await get_recent_council_notices(limit=10)
    processed = 0
    sent = 0
    for raw in notices:
        try:
            res = await ingest_and_dispatch_notice(
                session,
                raw,
                now_kst=now_kst,
                llm_fn=default_llm_extract,
                embedder=used_embedder,
            )
            processed += 1
            sent += int(res.get("sent", 0))
        except Exception as exc:
            await session.rollback()
            logger.warning(f"[PROACTIVE] council notice failed ({type(exc).__name__})")
    return {"processed": processed, "sent": sent}
