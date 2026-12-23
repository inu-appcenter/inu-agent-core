"""선톡 오케스트레이터: 공지 구조화 -> 매칭 -> Quiet Nudge -> 스레드 적재 -> 채널 발송."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    AgentDeliveryChannel,
    AgentDeliveryLog,
    AgentMessage,
    AgentProfile,
    NoticeStructuredCache,
)
from app.proactive.channels import ChannelAdapter, DirectFcmAdapter, IntipPushAdapter
from app.proactive.composer import (
    ComposedProactive,
    KnowledgeFn,
    classify_delivery_tier,
    compose_morning_briefing,
    compose_notice_alert,
)
from app.proactive.notice_extractor import LLMExtractFn, RawNotice, extract_and_cache_notice
from app.proactive.nudge_guard import BRIEFING_EVENT_PREFIX, KST, evaluate_nudge

DEFAULT_ADAPTERS: Dict[str, ChannelAdapter] = {
    "INTIP_PUSH": IntipPushAdapter(),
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

    msg = AgentMessage(
        user_id=profile.user_id,
        role="PROACTIVE",
        source_type=source_type,
        content=composed.body,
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
        ok = await adapter.send(ch.external_target_id, composed.title, composed.body, msg.id)
        if ok:
            pushed_channel = ch.channel_type

    session.add(
        AgentDeliveryLog(
            user_id=profile.user_id,
            event_key=event_key,
            channel_type=pushed_channel,
            sent_at=now_kst.astimezone(timezone.utc) if now_kst.tzinfo else now_kst.replace(tzinfo=KST).astimezone(timezone.utc),
        )
    )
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
        composed = compose_morning_briefing(p, matched_notices, user_schedules, weather, now)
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
