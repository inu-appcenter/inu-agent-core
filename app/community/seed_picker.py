"""커뮤니티 봇 경량 유틸리티 (쿨다운 키 조회 · 시즌 판별 · 스타일 슬롯)."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional, Set

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import CommunityBotLog
from app.proactive.nudge_guard import KST

_WEEKDAY_KO: tuple[str, ...] = ("월", "화", "수", "목", "금", "토", "일")

STYLE_SLOTS: tuple[str, ...] = (
    "초단문 1줄",
    "구어체 2줄",
    "짧은 질문형",
    "존댓말 질문형",
    "제목-본문 이어쓰기",
    "ㅈㄱㄴ 초단문",
    "푸념/감상형",
)


def is_vacation_period(local: datetime) -> bool:
    md = (local.month, local.day)
    return md >= (12, 20) or md <= (2, 28) or (6, 21) <= md <= (8, 31)


async def load_recent_seed_keys(session: Optional[AsyncSession], now_kst: datetime, days: int = 14) -> Set[str]:
    if session is None:
        return set()
    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    cutoff = local - timedelta(days=days)
    rows = (
        await session.execute(
            select(CommunityBotLog.seed_key)
            .where(CommunityBotLog.action_type == "post")
            .where(CommunityBotLog.created_at >= cutoff)
        )
    ).scalars().all()
    return {str(k) for k in rows if k}
