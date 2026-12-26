"""선톡(proactive) 데이터 소스 기반 단일 시드 자동 선택기 + 시간/날씨/시즌 조건 필터 + 14일 쿨다운."""
from __future__ import annotations

import random
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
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
    seed_type: str  # weather | cafeteria | schedule | notice | milestone | everyday | vacation
    seed_key: str
    category: str
    text: str
    style_slot: str
    weight: float = 1.0


STYLE_SLOTS: tuple[str, ...] = (
    "초단문 1줄",
    "구어체 2줄",
    "짧은 질문형",
    "존댓말 질문형",
    "제목-본문 이어쓰기",
    "ㅈㄱㄴ 초단문",
    "푸념/감상형",
)

_UMBRELLA_WEATHER_RE = re.compile(r"(비|눈|소나기|흐림|빗방울|강수)")
_BAD_WALK_WEATHER_RE = re.compile(r"(-\d|0도|추움|춥|한파|비|눈|소나기|강풍)")

# (key, category, desc, allowed_hours_range_or_None, weekend_only, exclude_vacation)
EVERYDAY_SPECS: tuple[tuple[str, str, str, Optional[tuple[int, int]], bool, bool], ...] = (
    ("daily_coffee", "자유게시판", "오후에 공부하다 졸려서 커피 한 잔 더 마실지 내일 생각해서 참을지 가볍게 혼잣말하기", (13, 18), False, False),
    ("daily_lunch_choice", "자유게시판", "점심 뭐 먹을지 못 정해서 근처에서 대충 때울 메뉴 고민하는 짧은 글", (11, 13), False, True),
    ("daily_bus_wait", "자유게시판", "학교 오가는 버스 기다리기 귀찮고 시간 오래 걸린다는 짧은 통학 일상", (8, 22), False, True),
    ("daily_sleep", "자유게시판", "어제 늦게 잤더니 오늘 멍하고 피곤하다는 짧은 한 줄", (10, 22), False, False),
    ("daily_walk", "자유게시판", "잠깐 밖에 나가 바람 쐬니 기분 좀 낫다는 짧은 일상", (10, 20), False, False),
    ("daily_assignment", "자유게시판", "할 일 쌓였는데 손이 안 잡혀서 폰만 보는 중이라는 짧은 푸념", (10, 23), False, False),
    ("daily_library_seat", "정보게시판", "공부하러 도서관 가려는데 평소 몇 시쯤 가면 무난한지 묻는 질문(현재 잔여좌석 단정 금지)", (8, 21), False, False),
    ("daily_dorm_night", "기숙사", "밤늦게 출출한데 기숙사 편의점이나 야식 뭐 먹을지 짧은 일상", (21, 23), False, False),
    ("daily_course_plan", "정보게시판", "다음 학기 시간표 짤 때 3연강이랑 공강 중 뭐가 더 나은지 가볍게 의견 묻기", (9, 23), False, False),
    ("daily_study_spot", "정보게시판", "시험이나 과제할 때 열람실이랑 카페 중 어디가 집중 잘 되는지 묻기", (9, 22), False, False),
    ("daily_weekend", "자유게시판", "주말인데 시간 너무 빨리 지나간다는 짧은 일상 글", (10, 23), True, False),
)

VACATION_POOL: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    ("vac_home", "자유게시판", "방학이라 본가 내려와서 쉬니까 잠만 계속 잘 온다는 짧은 일상", ("초단문 1줄", "구어체 2줄", "푸념/감상형")),
    ("vac_grade", "자유게시판", "성적 확정 전이라 자꾸 포털 들어가서 확인하게 된다는 짧은 글", ("구어체 2줄", "푸념/감상형", "제목-본문 이어쓰기")),
    ("vac_dorm_wait", "기숙사", "3긱이나 4긱 신청·추합 보통 얼마나 도는지 묻는 질문(구체적 커트라인 단정 금지)", ("존댓말 질문형", "ㅈㄱㄴ 초단문", "제목-본문 이어쓰기")),
    ("vac_retake", "정보게시판", "다음 학기 기교·핵교 재수강이나 복전 필수과목 증원 요청 잘 되는지 경험 묻기", ("존댓말 질문형", "제목-본문 이어쓰기", "짧은 질문형")),
    ("vac_freshman", "새내기게시판", "입학 전 새내기 입장에서 기숙사·수강신청·학교생활 기초 질문(예: 1긱/3긱 차이, 시간표 짤 때 팁)", ("존댓말 질문형", "제목-본문 이어쓰기", "ㅈㄱㄴ 초단문")),
)


def is_vacation_period(local: datetime) -> bool:
    md = (local.month, local.day)
    return md >= (12, 20) or md <= (2, 28) or (6, 21) <= md <= (8, 31)


def _map_category(raw: str) -> str:
    txt = (raw or "").lower()
    if any(k in txt for k in ("기숙사", "생활원", "입사", "퇴사", "긱")):
        return "기숙사"
    if any(k in txt for k in ("신입생", "새내기", "오티", "ot", "수시", "정시", "입학")):
        return "새내기게시판"
    if any(
        k in txt
        for k in (
            "장학", "근로", "수강", "전과", "복수전공", "시간표", "학점",
            "도서관", "열람실", "스터디룸", "성적", "재수강", "계절학기",
            "졸업", "증원", "교양", "ocu",
        )
    ):
        return "정보게시판"
    return "자유게시판"


def _parse_iso_date(raw: str) -> Optional[date]:
    s = (raw or "").strip()[:10]
    if not s:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def build_schedule_seed_text(title: str, start: str, end: str, today: date) -> str:
    start_d = _parse_iso_date(start)
    end_d = _parse_iso_date(end) or start_d
    if start_d and end_d and start_d <= today <= end_d:
        return (
            f"현재 진행 중인 학사일정: {title} ({start}~{end}). "
            "이미 시작되어 진행 중이므로 신청 전처럼 묻지 말고 듣거나 진행하는 사람들 근황·체감을 가볍게 묻기."
        )
    return (
        f"다가오는 학사일정: {title} ({start}~{end}). "
        "준비하거나 신청할 사람 있는지나 경험 가볍게 묻기."
    )


def build_everyday_seeds(
    local: datetime,
    *,
    weather: Optional[str] = None,
    cafeteria: Optional[str] = None,
    rng: Optional[random.Random] = None,
) -> List[CommunitySeed]:
    r = rng or random.Random()
    hour = local.hour
    is_weekend = local.weekday() >= 5
    vacation = is_vacation_period(local)
    cafeteria_closed = bool(cafeteria and "쉽니다" in cafeteria)
    bad_walk_weather = bool(weather and _BAD_WALK_WEATHER_RE.search(weather))
    week_key = local.strftime("%Y-W%W")
    seeds: List[CommunitySeed] = []

    for key, cat, desc, hours, weekend_only, exclude_vac in EVERYDAY_SPECS:
        if hours and not (hours[0] <= hour <= hours[1]):
            continue
        if weekend_only and not is_weekend:
            continue
        if exclude_vac and vacation:
            continue
        if key == "daily_lunch_choice" and cafeteria_closed:
            continue
        if key == "daily_walk" and bad_walk_weather:
            continue
        slot_pool = ("존댓말 질문형", "짧은 질문형", "제목-본문 이어쓰기") if cat == "정보게시판" else STYLE_SLOTS
        seeds.append(
            CommunitySeed(
                seed_type="everyday",
                seed_key=f"everyday:{week_key}:{key}",
                category=cat,
                text=desc,
                style_slot=r.choice(slot_pool),
                weight=0.9,
            )
        )

    if vacation:
        for key, cat, desc, slots in VACATION_POOL:
            seeds.append(
                CommunitySeed(
                    seed_type="vacation",
                    seed_key=f"vacation:{week_key}:{key}",
                    category=cat,
                    text=desc,
                    style_slot=r.choice(slots),
                    weight=1.35,
                )
            )

    if weather and _UMBRELLA_WEATHER_RE.search(weather):
        date_key = local.strftime("%Y-%m-%d")
        seeds.append(
            CommunitySeed(
                seed_type="weather",
                seed_key=f"weather_umbrella:{date_key}",
                category="자유게시판",
                text=f"실제 오늘 송도 날씨({weather})가 비·눈·흐림 쪽이라 우산 챙길지 망설이는 짧은 한 줄.",
                style_slot=r.choice(("초단문 1줄", "짧은 질문형")),
                weight=1.1,
            )
        )
    return seeds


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
    """쿨다운 키·날씨 충돌 제외 후 시간대별 가중치를 적용한 후보 목록을 돌려준다."""
    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    hour = local.hour
    date_key = local.strftime("%Y-%m-%d")
    weather_already_posted_today = (
        f"weather:{date_key}" in cooldown_keys
        or f"weather_umbrella:{date_key}" in cooldown_keys
    )

    available: List[CommunitySeed] = []
    for c in candidates:
        if c.seed_key in cooldown_keys:
            continue
        if weather_already_posted_today and (
            c.seed_key.endswith(":daily_walk") or c.seed_key == f"weather_umbrella:{date_key}"
        ):
            continue
        available.append(c)

    weighted: List[CommunitySeed] = []
    for s in available:
        w = s.weight
        if s.seed_type == "weather" and 8 <= hour <= 11:
            w *= 1.8
        elif s.seed_type == "cafeteria" and 11 <= hour <= 13:
            w *= 2.0
        elif s.seed_type in ("notice", "schedule") and 14 <= hour <= 18:
            w *= 1.8
        elif s.seed_type in ("everyday", "vacation") and 19 <= hour <= 23:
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
    """portal_public_feed + NoticeStructuredCache + campus_calendar + 조건부 일상/방학 풀에서 시드를 모은다."""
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
                text=build_schedule_seed_text(title, start, end, local.date()),
                style_slot=random.choice(("짧은 질문형", "존댓말 질문형", "제목-본문 이어쓰기")),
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
                    style_slot=random.choice(("구어체 2줄", "존댓말 질문형", "제목-본문 이어쓰기")),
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
                style_slot=random.choice(("짧은 질문형", "존댓말 질문형")),
                weight=1.2,
            )
        )

    seeds.extend(build_everyday_seeds(local, weather=weather, cafeteria=cafeteria))
    return seeds
