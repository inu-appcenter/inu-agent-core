"""Quiet Nudge 4중 필터: Opt-in, 야간 방해금지, 뮤트 주제, 일일 상한 및 중복 발송 차단."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AgentDeliveryLog, AgentMessage, AgentProfile

KST = timezone(timedelta(hours=9))
BRIEFING_EVENT_PREFIX = "briefing:"
UNREAD_THROTTLE_THRESHOLD = 3
DISMISSED_THROTTLE_THRESHOLD = 2


@dataclass(frozen=True)
class NudgeDecision:
    allowed: bool
    reason: str
    throttle_notice: bool = False


def _parse_hhmm_minutes(hhmm: Optional[str]) -> Optional[int]:
    if not hhmm:
        return None
    parts = hhmm.strip().split(":")
    if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
        return None
    h, m = int(parts[0]), int(parts[1])
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    return h * 60 + m


def is_within_quiet_hours(now_kst: datetime, quiet_start: str, quiet_end: str) -> bool:
    """자정을 걸치는 구간(예: 22:00~07:30)과 당일 구간(예: 13:00~15:00)을 모두 판정한다."""
    start_min = _parse_hhmm_minutes(quiet_start)
    end_min = _parse_hhmm_minutes(quiet_end)
    if start_min is None or end_min is None or start_min == end_min:
        return False
    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    cur = local.hour * 60 + local.minute
    if start_min < end_min:
        return start_min <= cur < end_min
    return cur >= start_min or cur < end_min


def _normalize_topic(raw: str) -> str:
    return (raw or "").strip().lower()


async def evaluate_nudge(
    session: AsyncSession,
    profile: AgentProfile,
    event_key: str,
    topic_tags: Iterable[str],
    now_kst: datetime,
    is_briefing: bool = False,
) -> NudgeDecision:
    """유저에게 지금 이 선톡을 보내도 되는지 4중 가드로 판정한다."""
    if not profile.proactive_opt_in:
        return NudgeDecision(False, "opt_out")

    if is_briefing and not profile.briefing_enabled:
        return NudgeDecision(False, "briefing_disabled")

    if (
        not is_briefing
        and getattr(profile, "quiet_hours_enabled", True)
        and is_within_quiet_hours(now_kst, profile.quiet_start, profile.quiet_end)
    ):
        return NudgeDecision(False, "quiet_hours")

    muted = {_normalize_topic(t) for t in (profile.muted_topics or []) if _normalize_topic(t)}
    if muted:
        for tag in topic_tags:
            if _normalize_topic(tag) in muted:
                return NudgeDecision(False, "muted_topic")

    dup = (
        await session.execute(
            select(AgentDeliveryLog.id).where(
                AgentDeliveryLog.user_id == profile.user_id,
                AgentDeliveryLog.event_key == event_key,
            )
        )
    ).scalar_one_or_none()
    if dup is not None:
        return NudgeDecision(False, "duplicate_event")

    if not is_briefing:
        local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
        day_start_utc = local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        day_end_utc = day_start_utc + timedelta(days=1)
        sent_today = (
            await session.execute(
                select(func.count(AgentDeliveryLog.id)).where(
                    AgentDeliveryLog.user_id == profile.user_id,
                    AgentDeliveryLog.sent_at >= day_start_utc,
                    AgentDeliveryLog.sent_at < day_end_utc,
                    ~AgentDeliveryLog.event_key.startswith(BRIEFING_EVENT_PREFIX),
                )
            )
        ).scalar_one()
        if int(sent_today or 0) >= max(0, int(profile.max_daily_proactive)):
            return NudgeDecision(False, "daily_limit")

    # 무응답 자기조절(Self-Throttling): 최근 선톡 연속 미열람 3건 이상 또는 DISMISSED 2건 이상이면 빈도 안내 플래그 부여
    recent_proactive = (
        await session.execute(
            select(AgentMessage.read_at, AgentMessage.feedback)
            .where(AgentMessage.user_id == profile.user_id, AgentMessage.role == "PROACTIVE")
            .order_by(AgentMessage.id.desc())
            .limit(5)
        )
    ).all()
    unread_streak = 0
    for read_at, _fb in recent_proactive:
        if read_at is None:
            unread_streak += 1
        else:
            break
    dismissed_count = sum(1 for _ra, fb in recent_proactive if fb == "DISMISSED")
    throttle_notice = (
        unread_streak >= UNREAD_THROTTLE_THRESHOLD or dismissed_count >= DISMISSED_THROTTLE_THRESHOLD
    )

    return NudgeDecision(True, "ok", throttle_notice=throttle_notice)
