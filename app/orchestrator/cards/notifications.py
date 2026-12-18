"""
알림·리마인더·데일리 브리프·키워드·설정 SDUI 카드 빌더
"""
from typing import Any, Optional

from app.llm.schemas import CardLink, ComponentCard


def build_reminder_card(data: Optional[Any] = None) -> Optional[ComponentCard]:
    if not data:
        return None
    return ComponentCard(
        type="AGENT_REMINDER_SETTING",
        title="⏰ AI 맞춤 알림 관리",
        data=data if isinstance(data, dict) else {"reminders": data},
        link=CardLink(label="맞춤 알림 관리", route="/mypage/notification/daily-brief?tab=agent"),
    )


def build_daily_brief_card(data: Optional[Any] = None) -> Optional[ComponentCard]:
    if not data:
        return None
    return ComponentCard(
        type="DAILY_BRIEF_SETTING",
        title="🌅 데일리 브리프 아침 알림",
        data=data if isinstance(data, dict) else {},
        link=CardLink(label="데일리 브리프 설정", route="/mypage/notification/daily-brief"),
    )


def build_keyword_card(data: Optional[Any] = None) -> Optional[ComponentCard]:
    if not data:
        return None
    return ComponentCard(
        type="KEYWORD_SETTING",
        title="🔔 공지사항 키워드 알림",
        data=data if isinstance(data, dict) else {"keywords": data},
        link=CardLink(label="키워드 알림 관리", route="/mypage/notification"),
    )


def build_settings_card(data: Optional[Any] = None) -> Optional[ComponentCard]:
    if not data:
        return None
    return ComponentCard(
        type="MY_SETTINGS_OVERVIEW",
        title="⚙️ 나의 맞춤 알림 종합 설정",
        data=data if isinstance(data, dict) else {},
        link=CardLink(label="전체 알림 설정", route="/mypage/notification"),
    )
