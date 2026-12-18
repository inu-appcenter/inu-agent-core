"""
날짜 주석·한국 표준시 기준일 유틸리티 하위 호환 재내보내기 모듈.
실제 구현은 `app.core.dates`에 위치한다.
"""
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

__all__ = [
    "KST",
    "WEEKDAYS",
    "today_kst",
    "annotate_dates",
    "latest_deadline",
    "_label",
    "_safe_date",
    "_guess_year",
    "_anchor",
]
