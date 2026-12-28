"""
날짜 주석·한국 표준시 기준일 유틸리티 하위 호환 재내보내기 모듈.
실제 구현은 `app.core.dates`에 위치한다.
"""
from datetime import datetime

from app.core.dates import (
    KST,
    WEEKDAYS,
    _anchor,
    _guess_year,
    _label,
    _safe_date,
    annotate_dates,
    latest_deadline,
    today_kst,
)


def get_korean_weekday(dt: datetime) -> str:
    return ["월요일", "화요일", "수요일", "목요일", "금요일", "토요일", "일요일"][dt.weekday()]


def get_current_semester(dt: datetime) -> str:
    """인천대학교 학기 산출 (계절학기 기간에는 계절학기와 api_course_offerings term 값을 우선 안내)."""
    year = dt.year
    month = dt.month
    day = dt.day
    if 3 <= month <= 6:
        if month == 6 and day >= 22:
            return f"{year}학년도 하계 계절학기 (1학기 종강·방학 중, 개설강의 조회 시 term=SUMMER)"
        return f"{year}학년도 1학기"
    if month == 7:
        if day <= 20:
            return f"{year}학년도 하계 계절학기 (1학기 종강·방학 중, 개설강의 조회 시 term=SUMMER)"
        return f"{year}학년도 하계 방학 (1학기 종강, 2학기 개강 전)"
    if month == 8:
        return f"{year}학년도 하계 방학 (1학기 종강, 2학기 개강 전)"
    if 9 <= month <= 12:
        if month == 12 and day >= 22:
            return f"{year}학년도 동계 계절학기 (2학기 종강·방학 중, 개설강의 조회 시 term=WINTER)"
        return f"{year}학년도 2학기"
    if month == 1 and day <= 20:
        return f"{year - 1}학년도 동계 계절학기 (2학기 종강·방학 중, 개설강의 조회 시 term=WINTER)"
    return f"{year - 1}학년도 동계 방학 (2학기 종강, 새 학기 개강 전)"


__all__ = [
    "KST",
    "WEEKDAYS",
    "today_kst",
    "get_korean_weekday",
    "get_current_semester",
    "annotate_dates",
    "latest_deadline",
    "_label",
    "_safe_date",
    "_guess_year",
    "_anchor",
]
