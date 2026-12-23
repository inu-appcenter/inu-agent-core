"""선톡 오케스트레이터: 공지 구조화 -> 매칭 -> Quiet Nudge -> 스레드 적재 -> 채널 발송."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    AgentDeliveryChannel,
    AgentDeliveryLog,
    AgentMemory,
    AgentMessage,
    AgentProfile,
    NoticeStructuredCache,
)
from app.proactive.channels import ChannelAdapter, DirectFcmAdapter
from app.proactive.composer import (
    ComposedProactive,
    KnowledgeFn,
    classify_delivery_tier,
    compose_morning_briefing,
    compose_notice_alert,
)
from app.proactive.notice_extractor import LLMExtractFn, RawNotice, extract_and_cache_notice
from app.proactive.nudge_guard import BRIEFING_EVENT_PREFIX, KST, evaluate_nudge
from app.proactive.open_loops import list_upcoming_open_loops, upsert_open_loop_from_notice

# 단독 앱(inu-agent-app) 직접 FCM 푸시 단일 채널 기준. INTIP/유니돔 푸시는 사용하지 않는다.
DEFAULT_ADAPTERS: Dict[str, ChannelAdapter] = {
    "AGENT_APP_PUSH": DirectFcmAdapter(),
}


async def _deliver_to_user(
    session: AsyncSession,
    profile: AgentProfile,
    event_key: str,
    source_type: str,
    composed: ComposedProactive,
    adapters: Dict[str, ChannelAdapter],
    now_kst: datetime,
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

    sent_at_utc = (
        now_kst.astimezone(timezone.utc)
        if now_kst.tzinfo
        else now_kst.replace(tzinfo=KST).astimezone(timezone.utc)
    )
    # 멀티 워커 중복 발송 방지를 위해 DeliveryLog를 SAVEPOINT 안에서 먼저 선점(INSERT)한다.
    # IntegrityError 시 전체 session.rollback() 대신 SAVEPOINT만 롤백해 같은 세션의 다른 ORM 객체를 보호한다.
    log_entry = AgentDeliveryLog(
        user_id=profile.user_id,
        event_key=event_key,
        channel_type="IN_APP",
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

    msg = AgentMessage(
        user_id=profile.user_id,
        role="PROACTIVE",
        source_type=source_type,
        content=body_text,
        cards_json=composed.cards or None,
        actions_json=composed.actions or None,
    )
    session.add(msg)
    await session.flush()

    channels = (
        await session.execute(
            select(AgentDeliveryChannel).where(
                AgentDeliveryChannel.user_id == profile.user_id,
                AgentDeliveryChannel.enabled.is_(True),
            )
        )
    ).scalars().all()

    pushed_channel = "IN_APP"
    for ch in channels:
        adapter = adapters.get(ch.channel_type)
        if adapter is None:
            continue
        ok = await adapter.send(ch.external_target_id, composed.title, body_text, msg.id)
        if ok:
            pushed_channel = ch.channel_type

    log_entry.channel_type = pushed_channel
    await session.commit()
    return True, pushed_channel


async def ingest_and_dispatch_notice(
    session: AsyncSession,
    raw: RawNotice,
    now_kst: Optional[datetime] = None,
    llm_fn: Optional[LLMExtractFn] = None,
    knowledge_fn: Optional[KnowledgeFn] = None,
    adapters: Optional[Dict[str, ChannelAdapter]] = None,
) -> Dict[str, Any]:
    now = now_kst or datetime.now(KST)
    notice, cache_hit = await extract_and_cache_notice(session, raw, llm_fn=llm_fn)
    profiles = (
        await session.execute(select(AgentProfile).where(AgentProfile.proactive_opt_in.is_(True)))
    ).scalars().all()

    immediate_users: List[AgentProfile] = []
    briefing_only = 0
    for p in profiles:
        tier = classify_delivery_tier(notice, p, now)
        if tier == "immediate":
            immediate_users.append(p)
        elif tier == "briefing":
            briefing_only += 1

    sent = 0
    skipped: Dict[str, int] = {}
    if immediate_users:
        composed = await compose_notice_alert(notice, knowledge_fn=knowledge_fn)
        event_key = f"notice:{notice.notice_key}"
        used_adapters = adapters if adapters is not None else DEFAULT_ADAPTERS
        for p in immediate_users:
            await upsert_open_loop_from_notice(session, p.user_id, notice)
            await session.commit()
            ok, reason = await _deliver_to_user(
                session, p, event_key, "NOTICE_ALERT", composed, used_adapters, now
            )
            if ok:
                sent += 1
            else:
                skipped[reason] = skipped.get(reason, 0) + 1

    return {
        "noticeKey": notice.notice_key,
        "cacheHit": cache_hit,
        "matched": len(immediate_users),
        "briefingQueued": briefing_only,
        "sent": sent,
        "skipped": skipped,
    }


async def run_briefings_for_time(
    session: AsyncSession,
    now_kst: Optional[datetime] = None,
    schedules_by_user: Optional[Dict[str, List[Dict[str, str]]]] = None,
    weather: Optional[str] = None,
    adapters: Optional[Dict[str, ChannelAdapter]] = None,
) -> Dict[str, Any]:
    now = (now_kst or datetime.now(KST)).astimezone(KST)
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

    since = now.astimezone(timezone.utc) - timedelta(days=2)
    recent_notices = list(
        (
            await session.execute(
                select(NoticeStructuredCache)
                .where(NoticeStructuredCache.extracted_at >= since)
                .order_by(NoticeStructuredCache.extracted_at.desc())
                .limit(30)
            )
        ).scalars().all()
    )

    used_adapters = adapters if adapters is not None else DEFAULT_ADAPTERS
    sent = 0
    skipped: Dict[str, int] = {}
    for p in profiles:
        matched_notices = [n for n in recent_notices if classify_delivery_tier(n, p, now) in ("immediate", "briefing")]
        user_schedules = (schedules_by_user or {}).get(p.user_id, [])
        now_utc = now.astimezone(timezone.utc)
        mem_rows = (
            await session.execute(
                select(AgentMemory)
                .where(AgentMemory.user_id == p.user_id)
                .order_by(AgentMemory.id.desc())
                .limit(10)
            )
        ).scalars().all()
        user_memories = [
            m.fact_text
            for m in mem_rows
            if m.expires_at is None or (m.expires_at if m.expires_at.tzinfo else m.expires_at.replace(tzinfo=timezone.utc)) > now_utc
        ][:5]
        open_loops = await list_upcoming_open_loops(session, p.user_id, now, limit=3)
        composed = compose_morning_briefing(
            p,
            matched_notices,
            user_schedules,
            weather,
            now,
            memories=user_memories,
            open_loops=open_loops,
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

    return {"time": hhmm, "targeted": len(profiles), "sent": sent, "skipped": skipped}
