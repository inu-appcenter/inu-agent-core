"""한국 법정·대체공휴일(2026~2027) 및 인천대 학기별 반복 마일스톤 정적 사전."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Sequence

from app.proactive.nudge_guard import KST

# 2026~2027 대한민국 법정공휴일 및 대체공휴일 (KST 기준)
KR_HOLIDAYS: Dict[date, str] = {
    # 2026
    date(2026, 1, 1): "신정",
    date(2026, 2, 16): "설날 연휴",
    date(2026, 2, 17): "설날",
    date(2026, 2, 18): "설날 연휴",
    date(2026, 3, 1): "삼일절",
    date(2026, 3, 2): "삼일절 대체공휴일",
    date(2026, 5, 5): "어린이날",
    date(2026, 5, 24): "부처님오신날",
    date(2026, 5, 25): "부처님오신날 대체공휴일",
    date(2026, 6, 3): "지방선거일",
    date(2026, 6, 6): "현충일",
    date(2026, 8, 15): "광복절",
    date(2026, 8, 17): "광복절 대체공휴일",
    date(2026, 9, 24): "추석 연휴",
    date(2026, 9, 25): "추석",
    date(2026, 9, 26): "추석 연휴",
    date(2026, 10, 3): "개천절",
    date(2026, 10, 5): "개천절 대체공휴일",
    date(2026, 10, 9): "한글날",
    date(2026, 12, 25): "성탄절",
    # 2027
    date(2027, 1, 1): "신정",
    date(2027, 2, 6): "설날 연휴",
    date(2027, 2, 7): "설날",
    date(2027, 2, 8): "설날 연휴",
    date(2027, 2, 9): "설날 대체공휴일",
    date(2027, 3, 1): "삼일절",
    date(2027, 5, 5): "어린이날",
    date(2027, 5, 13): "부처님오신날",
    date(2027, 6, 6): "현충일",
    date(2027, 8, 15): "광복절",
    date(2027, 8, 16): "광복절 대체공휴일",
    date(2027, 9, 14): "추석 연휴",
    date(2027, 9, 15): "추석",
    date(2027, 9, 16): "추석 연휴",
    date(2027, 10, 3): "개천절",
    date(2027, 10, 4): "개천절 대체공휴일",
    date(2027, 10, 9): "한글날",
    date(2027, 10, 11): "한글날 대체공휴일",
    date(2027, 12, 25): "성탄절",
}


@dataclass(frozen=True)
class HolidayContext:
    date_str: str
    weekday_ko: str
    is_holiday: bool
    holiday_name: Optional[str]
    is_last_weekday_before_break: bool
    upcoming_break_days: int
    note: str


_WEEKDAY_KO = ("월", "화", "수", "목", "금", "토", "일")


def _is_off_day(d: date) -> bool:
    return d.weekday() >= 5 or d in KR_HOLIDAYS


def get_holiday_context(now_kst: datetime) -> HolidayContext:
    """오늘 날짜의 공휴일·연휴 맥락을 반환한다."""
    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    today = local.date()
    weekday_ko = _WEEKDAY_KO[today.weekday()]
    h_name = KR_HOLIDAYS.get(today)
    is_holiday = h_name is not None

    is_last_weekday = False
    break_days = 0
    if not _is_off_day(today):
        cursor = today + timedelta(days=1)
        holiday_included = False
        while _is_off_day(cursor) and break_days < 14:
            if cursor in KR_HOLIDAYS:
                holiday_included = True
            break_days += 1
            cursor += timedelta(days=1)
        if break_days >= 3 or (break_days >= 1 and holiday_included):
            is_last_weekday = True

    if is_holiday and h_name:
        note = f"오늘은 {h_name} 공휴일이에요."
    elif is_last_weekday:
        next_name = KR_HOLIDAYS.get(today + timedelta(days=1))
        if next_name:
            note = f"내일({next_name})부터 {break_days}일 연휴 전 마지막 평일이에요."
        else:
            note = f"내일부터 {break_days}일 연휴 전 마지막 평일이에요."
    elif today.weekday() == 4:
        note = "금요일이에요. 주말 전에 마감되는 일정을 미리 챙겨보세요."
    else:
        note = ""

    return HolidayContext(
        date_str=today.isoformat(),
        weekday_ko=weekday_ko,
        is_holiday=is_holiday,
        holiday_name=h_name,
        is_last_weekday_before_break=is_last_weekday,
        upcoming_break_days=break_days if is_last_weekday else 0,
        note=note,
    )


@dataclass(frozen=True)
class CampusMilestone:
    id: str
    months: tuple[int, ...]
    title: str
    category: str
    summary: str
    required_docs: tuple[str, ...] = ()


CAMPUS_MILESTONES: tuple[CampusMilestone, ...] = (
    CampusMilestone(
        id="national_scholarship_1",
        months=(5, 11),
        title="국가장학금 1차 신청 시기",
        category="장학",
        summary="한국장학재단 가구원 정보제공 동의와 소득분위 산정에 시간이 걸리므로 미리 확인하세요.",
        required_docs=("본인·가구원 공동인증서", "가족관계증명서(필요 시)"),
    ),
    CampusMilestone(
        id="national_scholarship_2",
        months=(2, 8),
        title="국가장학금 2차 신청 시기",
        category="장학",
        summary="신입·편입·복학생과 1차 미신청자는 2차 신청 기간을 챙겨야 합니다.",
    ),
    CampusMilestone(
        id="dorm_apply",
        months=(1, 7),
        title="생활원(기숙사) 정기 입사 신청 시기",
        category="기숙사",
        summary="정기 입사 신청과 건강진단서(결핵검사) 제출 기한을 미리 확인하세요.",
        required_docs=("결핵검사 진단서",),
    ),
    CampusMilestone(
        id="major_transfer",
        months=(1, 7),
        title="전과·복수전공 신청 시기",
        category="학사",
        summary="이수 학점과 평점 기준, 학과별 면접/서류 일정을 미리 점검하세요.",
    ),
    CampusMilestone(
        id="exchange_student",
        months=(3, 9),
        title="교환학생·해외파견 모집 시기",
        category="국제교류",
        summary="공인어학성적 유효기간과 지원 가능 대학 목록을 미리 확인하세요.",
        required_docs=("공인어학성적표", "수학계획서"),
    ),
    CampusMilestone(
        id="reserve_forces",
        months=(3, 4),
        title="학생 예비군 신고·훈련 시기",
        category="학사",
        summary="복학생·전입생은 학생예비군 전입신고가 누락되지 않았는지 확인하세요.",
    ),
    CampusMilestone(
        id="work_scholarship",
        months=(2, 8),
        title="국가근로장학금 학기별 신청 시기",
        category="장학",
        summary="근로지 신청과 희망 근로시간 입력 기간을 챙기세요.",
    ),
)


def get_upcoming_milestones(
    now_kst: datetime,
    interest_tags: Optional[Sequence[str]] = None,
    limit: int = 2,
) -> List[CampusMilestone]:
    """이번 달에 해당하는 학기별 반복 마일스톤을 관심 태그 우선으로 반환한다."""
    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    month = local.month
    tags = {str(t).strip().lower() for t in (interest_tags or []) if str(t).strip()}

    matched = [m for m in CAMPUS_MILESTONES if month in m.months]
    matched.sort(key=lambda m: (0 if m.category.lower() in tags else 1, m.id))
    return matched[:limit]
