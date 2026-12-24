"""마감일 기반 Open-Loop(미해결 항목) 생성 및 D-day 계산 헬퍼."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import List, Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AgentOpenLoop, NoticeStructuredCache

KST = timezone(timedelta(hours=9))


def format_dday(deadline_at: Optional[datetime], now_kst: datetime) -> Optional[str]:
    if deadline_at is None:
        return None
    local_now = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    local_dl = deadline_at.astimezone(KST) if deadline_at.tzinfo else deadline_at.replace(tzinfo=KST)
    diff = (local_dl.date() - local_now.date()).days
    if diff < 0:
        return None
    if diff == 0:
        return "D-Day"
    return f"D-{diff}"


async def upsert_open_loop_from_notice(
    session: AsyncSession,
    user_id: str,
    notice: NoticeStructuredCache,
) -> Optional[AgentOpenLoop]:
    """마감일이 있는 공지를 유저별 Open-Loop 항목으로 1회 생성(중복 방지)."""
    if notice.deadline_at is None:
        return None
    source_key = f"notice:{notice.notice_key}"
    existing = (
        await session.execute(
            select(AgentOpenLoop).where(
                AgentOpenLoop.user_id == user_id,
                AgentOpenLoop.source_key == source_key,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        # 공지 본문 변경/연장으로 마감일이 바뀌었으면 Open-Loop 마감일도 함께 갱신한다.
        if notice.deadline_at is not None and existing.deadline_at != notice.deadline_at:
            existing.deadline_at = notice.deadline_at
            await session.flush()
        return existing
    loop = AgentOpenLoop(
        user_id=user_id,
        source_key=source_key,
        title=notice.title[:200],
        category=notice.category or "GENERAL",
        deadline_at=notice.deadline_at,
        source_url=notice.url or None,
        status="OPEN",
    )
    try:
        async with session.begin_nested():
            session.add(loop)
            await session.flush()
        return loop
    except IntegrityError:
        return (
            await session.execute(
                select(AgentOpenLoop).where(
                    AgentOpenLoop.user_id == user_id,
                    AgentOpenLoop.source_key == source_key,
                )
            )
        ).scalar_one_or_none()


async def list_upcoming_open_loops(
    session: AsyncSession,
    user_id: str,
    now_kst: datetime,
    limit: int = 5,
) -> List[AgentOpenLoop]:
    local_now = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    now_utc = local_now.astimezone(timezone.utc)
    rows = (
        await session.execute(
            select(AgentOpenLoop)
            .where(
                AgentOpenLoop.user_id == user_id,
                AgentOpenLoop.status == "OPEN",
                AgentOpenLoop.deadline_at.is_not(None),
                AgentOpenLoop.deadline_at >= now_utc,
            )
            .order_by(AgentOpenLoop.deadline_at.asc())
            .limit(limit)
        )
    ).scalars().all()
    return list(rows)
