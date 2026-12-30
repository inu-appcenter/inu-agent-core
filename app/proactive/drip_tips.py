"""신규 동의 유저 D+1 ~ D+7 캠퍼스 활용법 드립 시퀀스."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import logger
from app.db.models import AgentProfile
from app.proactive.channels import ChannelAdapter
from app.proactive.composer import ComposedProactive
from app.proactive.nudge_guard import KST


@dataclass(frozen=True)
class DripTip:
    day: int
    title: str
    body: str
    actions: tuple[dict, ...]


DRIP_TIPS: Dict[int, DripTip] = {
    1: DripTip(
        day=1,
        title="키워드 감시 걸어두기",
        body="관심 있는 공지 주제를 한 번만 알려두면 새 글이 올라올 때 먼저 알려드려요.",
        actions=(
            {"type": "PROMPT", "label": "장학 공지 알림 켜기", "prompt": "장학금 공지 올라오면 알려줘"},
            {"type": "PROMPT", "label": "전과 공지 알림 켜기", "prompt": "전과 공지 올라오면 알려줘"},
        ),
    ),
    2: DripTip(
        day=2,
        title="졸업 학점·공인영어 한 번에 확인",
        body="포털에 따로 들어가지 않고도 이수 학점과 졸업사정 진행현황을 이어서 볼 수 있어요.",
        actions=(
            {"type": "PROMPT", "label": "내 이수학점 확인", "prompt": "내 이수학점과 졸업 학점 알려줘"},
            {"type": "PROMPT", "label": "졸업사정 조회", "prompt": "내 졸업사정 진행현황 확인해줘"},
        ),
    ),
    3: DripTip(
        day=3,
        title="도서관 열람실 빈자리 챙기기",
        body="시험기간 전에 자주 쓰는 열람실 좌석 현황 조회와 빈자리 감시를 써보세요.",
        actions=(
            {"type": "PROMPT", "label": "열람실 현황 보기", "prompt": "지금 도서관 열람실 좌석 현황 알려줘"},
            {"type": "PROMPT", "label": "대출 도서 확인", "prompt": "내가 대출 중인 도서랑 반납일 알려줘"},
        ),
    ),
    4: DripTip(
        day=4,
        title="STARinU 비교과 탐색",
        body="마일리지와 취업에 도움되는 비교과 프로그램을 찾고 신청 조건까지 확인해 드려요.",
        actions=(
            {"type": "PROMPT", "label": "모집 중 비교과 찾기", "prompt": "지금 신청할 수 있는 비교과 프로그램 찾아줘"},
            {"type": "PROMPT", "label": "취업 특강 보기", "prompt": "취업 관련 비교과 프로그램 알려줘"},
        ),
    ),
    5: DripTip(
        day=5,
        title="개설 강의·강의계획서 조회",
        body="통합정보시스템에 따로 들어가지 않고도 과목명이나 학과로 개설 강의와 강의계획서를 조회할 수 있어요.",
        actions=(
            {"type": "PREFILL", "label": "강의계획서 찾아보기", "prompt": "통합정보시스템에서 강의계획서 찾아줘: "},
            {"type": "PROMPT", "label": "오늘 학식 확인", "prompt": "오늘 학식 메뉴 알려줘"},
        ),
    ),
    6: DripTip(
        day=6,
        title="학사 규정 근거와 함께 확인",
        body="전과·복수전공·휴복학 조건을 물으면 학교 규정과 최신 공지를 함께 정리해 드려요.",
        actions=(
            {"type": "PROMPT", "label": "전과 조건 묻기", "prompt": "전과 신청 조건이랑 절차 알려줘"},
            {"type": "PROMPT", "label": "복수전공 안내", "prompt": "복수전공 신청 기준 알려줘"},
        ),
    ),
    7: DripTip(
        day=7,
        title="알림 빈도와 시간대 맞추기",
        body="일주일 동안 써보시면서 브리핑 시각이나 알림 주제가 맞지 않으면 설정에서 언제든 바꿀 수 있어요.",
        actions=(
            {"type": "PROMPT", "label": "다가오는 마감 보기", "prompt": "지금 다가오는 내 마감 일정 정리해줘"},
            {"type": "PROMPT", "label": "이번 달 학사일정", "prompt": "이번 달 학사일정 알려줘"},
        ),
    ),
}


async def run_drip_tips(
    session: AsyncSession,
    now_kst: Optional[datetime] = None,
    adapters: Optional[Dict[str, ChannelAdapter]] = None,
) -> Dict[str, int]:
    """consented_at 기준 경과 1~7일차 유저에게 활용법 드립 카드를 1회씩 발송한다."""
    from app.proactive.service import DEFAULT_ADAPTERS, _deliver_to_user

    now = now_kst.astimezone(KST) if (now_kst and now_kst.tzinfo) else (now_kst or datetime.now(KST)).replace(tzinfo=KST)
    cutoff_utc = now.astimezone(timezone.utc) - __import__("datetime").timedelta(days=9)
    used_adapters = adapters if adapters is not None else DEFAULT_ADAPTERS

    profiles = (
        await session.execute(
            select(AgentProfile).where(
                AgentProfile.proactive_opt_in.is_(True),
                AgentProfile.consented_at.is_not(None),
                AgentProfile.consented_at >= cutoff_utc,
            )
        )
    ).scalars().all()

    targets = [
        (p.user_id, p.consented_at)
        for p in profiles
        if p.consented_at is not None
    ]
    prof_by_uid = {p.user_id: p for p in profiles}

    sent = 0
    for uid, consented_at in targets:
        consented_kst = consented_at.astimezone(KST) if consented_at.tzinfo else consented_at.replace(tzinfo=KST)
        days_since = (now.date() - consented_kst.date()).days
        tip = DRIP_TIPS.get(days_since)
        if tip is None:
            continue
        prof = prof_by_uid.get(uid)
        if prof is None:
            continue
        try:
            composed = ComposedProactive(
                title=f"활용법 · {tip.title}",
                body=f"{tip.title}\n{tip.body}",
                cards=[],
                actions=list(tip.actions),
                topic_tags=["TIP"],
            )
            ok, _reason = await _deliver_to_user(
                session,
                prof,
                f"tip:day{tip.day}",
                "TIP",
                composed,
                used_adapters,
                now,
            )
            if ok:
                sent += 1
        except Exception as exc:
            await session.rollback()
            logger.warning(f"[DRIP_TIP] failed user={uid} day={tip.day} ({type(exc).__name__})")
    return {"targeted": len(targets), "sent": sent}
