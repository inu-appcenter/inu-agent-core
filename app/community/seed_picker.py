"""선톡(proactive) 데이터 소스 기반 단일 시드 자동 선택기 + 14일 쿨다운."""
from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import List, Optional, Sequence, Set

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import CommunityBotLog, NoticeStructuredCache
from app.proactive.campus_calendar import get_holiday_context, get_upcoming_milestones
from app.proactive.nudge_guard import KST
from app.proactive.portal_public_feed import (
    get_songdo_weather,
    get_today_cafeteria,
    get_upcoming_campus_schedules,
)


@dataclass(frozen=True)
class CommunitySeed:
    seed_type: str  # weather | cafeteria | schedule | notice | milestone | everyday
    seed_key: str
    category: str
    text: str
    style_slot: str
    weight: float = 1.0


STYLE_SLOTS: tuple[str, ...] = ("초단문 1줄", "구어체 2줄", "짧은 질문형", "푸념/감상형")

EVERYDAY_POOL: tuple[tuple[str, str, str], ...] = (
    ("daily_coffee", "자유게시판", "오후에 공부하다 졸려서 커피 한 잔 더 마실지 내일 아침 생각해서 참을지 가볍게 혼잣말하기"),
    ("daily_lunch_choice", "자유게시판", "점심 뭐 먹을지 못 정해서 근처에서 대충 때울 메뉴 고민하는 짧은 글"),
    ("daily_bus_wait", "자유게시판", "학교 오가는 버스 기다리기 귀찮고 시간 오래 걸린다는 짧은 통학 일상"),
    ("daily_sleep", "자유게시판", "어제 늦게 잤더니 오늘 하루 종일 멍하고 피곤하다는 짧은 한 줄"),
    ("daily_walk", "자유게시판", "캠퍼스 안 걷다가 바람 쐬니 기분 좀 낫다는 짧은 일상"),
    ("daily_assignment", "자유게시판", "할 일 쌓였는데 손이 안 잡혀서 딴짓만 한다는 짧은 푸념"),
    ("daily_library_seat", "학산도서관", "공부하러 도서관 가려는데 평소 몇 시쯤 가면 무난한지 묻는 질문(현재 잔여좌석 단정 금지)"),
    ("daily_dorm_night", "기숙사", "밤늦게 출출한데 기숙사 편의점이나 야식 뭐 먹을지 짧은 일상"),
    ("daily_course_plan", "수강신청", "다음 학기 시간표 짤 때 3연강이랑 공강 중 뭐가 더 나은지 가볍게 의견 묻기"),
    ("daily_study_spot", "학산도서관", "시험이나 과제할 때 열람실이랑 카페 중 어디가 집중 잘 되는지 묻기"),
    ("daily_umbrella", "자유게시판", "날씨 애매해서 우산 챙길지 말지 망설이는 짧은 한 줄"),
    ("daily_weekend", "자유게시판", "주말인데 시간 너무 빨리 지나간다는 짧은 일상 글"),
)


def _map_category(raw: str) -> str:
    txt = (raw or "").lower()
    if any(k in txt for k in ("장학", "근로")):
        return "장학금"
    if any(k in txt for k in ("기숙사", "생활원", "입사", "퇴사")):
        return "기숙사"
    if any(k in txt for k in ("수강", "전과", "복수전공", "시간표", "학점")):
        return "수강신청"
    if any(k in txt for k in ("도서관", "열람실", "스터디룸")):
        return "학산도서관"
    return "자유게시판"


async def load_recent_seed_keys(session: AsyncSession, now_kst: datetime, days: int = 14) -> Set[str]:
    cutoff = now_kst - timedelta(days=days)
    rows = (
        await session.execute(
            select(CommunityBotLog.seed_key)
            .where(CommunityBotLog.action_type == "post")
            .where(CommunityBotLog.created_at >= cutoff)
        )
    ).scalars().all()
    return {str(k) for k in rows if k}


def filter_available_seeds(
    candidates: Sequence[CommunitySeed],
    cooldown_keys: Set[str],
    now_kst: datetime,
) -> List[CommunitySeed]:
    """쿨다운 키를 제외하고 시간대별 가중치를 적용한 후보 목록을 돌려준다."""
    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    hour = local.hour
    available = [c for c in candidates if c.seed_key not in cooldown_keys]
    weighted: List[CommunitySeed] = []
    for s in available:
        w = s.weight
        if s.seed_type == "weather" and 8 <= hour <= 11:
            w *= 1.8
        elif s.seed_type == "cafeteria" and 11 <= hour <= 13:
            w *= 2.0
        elif s.seed_type in ("notice", "schedule") and 14 <= hour <= 18:
            w *= 1.8
        elif s.seed_type in ("everyday",) and 19 <= hour <= 23:
            w *= 1.4
        weighted.append(CommunitySeed(s.seed_type, s.seed_key, s.category, s.text, s.style_slot, w))
    return weighted


def pick_weighted_seed(
    candidates: Sequence[CommunitySeed],
    cooldown_keys: Set[str],
    now_kst: datetime,
    rng: Optional[random.Random] = None,
) -> Optional[CommunitySeed]:
    pool = filter_available_seeds(candidates, cooldown_keys, now_kst)
    if not pool:
        return None
    r = rng or random.Random()
    weights = [max(0.01, c.weight) for c in pool]
    return r.choices(pool, weights=weights, k=1)[0]


async def collect_live_seeds(session: AsyncSession, now_kst: datetime) -> List[CommunitySeed]:
    """portal_public_feed + NoticeStructuredCache + campus_calendar + everyday 풀에서 시드를 모은다."""
    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    date_key = local.strftime("%Y-%m-%d")
    hctx = get_holiday_context(local)
    seeds: List[CommunitySeed] = []

    weather = await get_songdo_weather()
    if weather:
        seeds.append(
            CommunitySeed(
                seed_type="weather",
                seed_key=f"weather:{date_key}",
                category="자유게시판",
                text=f"실제 오늘 송도 날씨: {weather}. 제목에 '날씨' 단어를 억지로 넣지 말고 체감 느낌으로 툭 한두 줄.",
                style_slot=random.choice(("초단문 1줄", "푸념/감상형")),
                weight=1.3,
            )
        )

    cafeteria = await get_today_cafeteria(local)
    if cafeteria:
        if "쉽니다" in cafeteria:
            cafe_text = f"실제 오늘({hctx.weekday_ko}요일) 학식 정보: {cafeteria}. 억지로 학교에 와버린 설정 말고 밥 뭐 먹을지 짧은 혼잣말."
        else:
            cafe_text = f"실제 오늘 학식 메뉴: {cafeteria}. 메뉴 보고 가벼운 반응(줄 길이/맛 평가 단정 금지)."
        seeds.append(
            CommunitySeed(
                seed_type="cafeteria",
                seed_key=f"cafeteria:{date_key}",
                category="자유게시판",
                text=cafe_text,
                style_slot=random.choice(("초단문 1줄", "푸념/감상형")),
                weight=1.2,
            )
        )

    schedules = await get_upcoming_campus_schedules(local, days_ahead=14)
    for sched in (schedules or [])[:3]:
        title = str(sched.get("title") or "").strip()
        if not title:
            continue
        start = str(sched.get("start") or "")
        end = str(sched.get("end") or "")
        seeds.append(
            CommunitySeed(
                seed_type="schedule",
                seed_key=f"schedule:{title}:{start}",
                category=_map_category(title),
                text=f"실제 학사일정: {title} ({start}~{end}). 준비해보는 사람 있는지나 경험 가볍게 묻기.",
                style_slot="짧은 질문형",
                weight=1.6,
            )
        )

    # 최근 48시간 선톡용 구조화 공지 재활용
    cutoff_48h = local - timedelta(hours=48)
    try:
        notices = (
            await session.execute(
                select(NoticeStructuredCache)
                .where(NoticeStructuredCache.created_at >= cutoff_48h)
                .order_by(NoticeStructuredCache.created_at.desc())
                .limit(5)
            )
        ).scalars().all()
        for n in notices:
            ntitle = str(getattr(n, "title", "") or "").strip()
            ncat = str(getattr(n, "category", "") or "")
            if not ntitle:
                continue
            seeds.append(
                CommunitySeed(
                    seed_type="notice",
                    seed_key=f"notice:{getattr(n, 'id', ntitle)}",
                    category=_map_category(f"{ncat} {ntitle}"),
                    text=f"최근 올라온 학교 공지 주제: {ntitle}. 공지 내용 단정하지 말고 다들 봤는지/준비하는지 가볍게 묻기.",
                    style_slot="구어체 2줄",
                    weight=1.5,
                )
            )
    except Exception:
        pass

    for m in get_upcoming_milestones(local, limit=2):
        seeds.append(
            CommunitySeed(
                seed_type="milestone",
                seed_key=f"milestone:{local.year}-{local.month}:{m.id}",
                category=_map_category(f"{m.category} {m.title}"),
                text=f"이번 달 시즌 주제: {m.title}. 경험자 의견이나 진행 상황 가볍게 묻기.",
                style_slot="짧은 질문형",
                weight=1.2,
            )
        )

    for key, cat, desc in EVERYDAY_POOL:
        seeds.append(
            CommunitySeed(
                seed_type="everyday",
                seed_key=f"everyday:{local.strftime('%Y-W%W')}:{key}",
                category=cat,
                text=desc,
                style_slot=random.choice(STYLE_SLOTS),
                weight=0.9,
            )
        )
    return seeds
