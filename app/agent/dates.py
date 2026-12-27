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
    """인천대학교 학기 산출 (3월~8월: 1학기, 9월~다음해 2월: 2학기, 방학·계절학기 경계 구분)."""
    year = dt.year
    month = dt.month
    day = dt.day
    if 3 <= month <= 6:
        if month == 6 and day >= 22:
            return f"{year}학년도 1학기 (여름계절/방학)"
        return f"{year}학년도 1학기"
    if month in (7, 8):
        return f"{year}학년도 1학기 (여름계절/방학)"
    if 9 <= month <= 12:
        if month == 12 and day >= 22:
            return f"{year}학년도 2학기 (겨울계절/방학)"
        return f"{year}학년도 2학기"
    return f"{year - 1}학년도 2학기 (겨울계절/방학)"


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
