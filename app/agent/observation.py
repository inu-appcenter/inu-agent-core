"""
도구 관찰값 구조화 보강(Structured Observation Enricher)

도구가 돌려준 날것의 JSON/텍스트만으로는 모델이 날짜·요일 계산이나 학번·시행일 조건을 자주 오독합니다.
도구 응답 경계에서 결정론적 기준 헤더(오늘 날짜, ISO 주간 요일 매핑, 규정 대조 체크)를 덧붙여
모델의 추론 부담을 줄입니다.
"""
from datetime import date, timedelta
from typing import Any, Dict, Optional

from app.agent.dates import WEEKDAYS, today_kst


def cafeteria_calendar_header(args: Dict[str, Any], today: Optional[date] = None) -> str:
    """학식 조회 인자(day=1..7)와 오늘 날짜를 기준으로 이번 주 정확한 날짜·요일 헤더를 생성한다."""
    today = today or today_kst()
    monday = today - timedelta(days=today.weekday())
    week_map = ", ".join(
        f"{WEEKDAYS[i]} { (monday + timedelta(days=i)).month }/{ (monday + timedelta(days=i)).day }"
        for i in range(7)
    )
    target_part = ""
    raw_day = (args or {}).get("day")
    if isinstance(raw_day, int) and 1 <= raw_day <= 7:
        target = monday + timedelta(days=raw_day - 1)
        target_part = f" | 조회 대상: {target.isoformat()}({WEEKDAYS[target.weekday()]})"
    return (
        f"[식단 날짜 기준] 오늘: {today.isoformat()}({WEEKDAYS[today.weekday()]})"
        f"{target_part} | 이번 주: {week_map} "
        "(날짜·요일을 임의로 계산하지 말고 위 표기를 그대로 쓰세요.)"
    )


def enrich_tool_observation(
    tool_name: str,
    args: Dict[str, Any],
    content: str,
    today: Optional[date] = None,
) -> str:
    """도구 성격에 맞게 날짜·조건 대조 메타데이터를 덧붙인다."""
    name_lower = (tool_name or "").lower()
    if "cafeteria" in name_lower:
        header = cafeteria_calendar_header(args, today)
        return f"{header}\n{content}" if content else header
    if tool_name == "search_knowledge" and '"count": 0' not in (content or ""):
        return (
            f"{content}\n[규정 대조] 적용 학번·학과·시행 학기(개정 전후)가 다르면 조건별로 구분해 답하고, "
            "조문·숫자는 위 근거 그대로만 쓰세요."
        )
    return content
