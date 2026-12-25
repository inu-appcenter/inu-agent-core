"""
Card Synthesizer Module (Dispatcher)
도메인별 SDUI 카드 빌더로 위임하고 기존 CardSynthesizer 인터페이스를 유지한다.
"""
from typing import Any, Optional

from app.llm.schemas import CardLink, ComponentCard, GenerativeCard, ListCard, MetricCard
from app.orchestrator.cards import academic, campus, notifications, search


def _resolve_ui_component_card(data: dict) -> Optional[GenerativeCard]:
    ui_comp = data.get("uiComponent")
    if not isinstance(ui_comp, dict):
        return None
    ui_type = ui_comp.get("type")
    if ui_type == "AUTH_REQUIRED":
        raw_link = ui_comp.get("link")
        link_obj = raw_link if isinstance(raw_link, dict) else {}
        return ComponentCard(
            type="AUTH_REQUIRED",
            title=ui_comp.get("title") or "로그인이 필요한 서비스예요",
            data=ui_comp.get("data") or {},
            link=CardLink(label=link_obj.get("label", "로그인하기"), route=link_obj.get("route", "/login")),
        )
    if ui_type == "PORTAL_AUTH_REQUIRED":
        return academic.build_portal_auth_card()
    if ui_type == "LMS_AUTH_REQUIRED":
        return academic.build_lms_auth_card()
    return None


def _resolve_401_card(domain: str, data: dict, is_app: bool) -> Optional[ComponentCard]:
    if not (
        data.get("status_code") == 401
        or "401" in str(data.get("error", ""))
        or (data.get("auth_required") and data.get("auth_kind") == "intip")
    ):
        return None
    is_intip = (
        domain == "INTIP"
        or data.get("auth_kind") == "intip"
        or "INTIP" in str(data.get("error", ""))
        or "인팁" in str(data.get("error", ""))
    )
    if is_intip:
        return ComponentCard(
            type="AUTH_REQUIRED",
            title="인팁 계정 로그인이 필요해요",
            data={
                "message": "알림·예약·빈자리 감시 기능을 사용하려면 설정 › 연동에서 인팁 계정에 로그인해 주세요.",
                "authKind": "intip",
            },
            link=CardLink(label="인팁 로그인하기", route="/settings" if not is_app else "/login"),
        )
    return ComponentCard(
        type="AUTH_REQUIRED",
        title="로그인이 필요한 서비스예요",
        data={"message": "해당 학사/강의 정보를 조회하려면 로그인이 필요합니다."},
        link=CardLink(label="로그인하기", route="/login"),
    )


class CardSynthesizer:
    @classmethod
    def synthesize_for_domain(
        cls,
        domain: str,
        tool_name: str = "",
        data: Optional[Any] = None,
        query: str = "",
        is_app: bool = True,
    ) -> Optional[GenerativeCard]:
        """도구 실행 결과와 도메인 의도에 맞는 SDUI 카드를 합성한다."""
        domain = domain.upper()
        if isinstance(data, dict):
            ui_card = _resolve_ui_component_card(data)
            if ui_card is not None:
                return ui_card
            auth_401 = _resolve_401_card(domain, data, is_app)
            if auth_401 is not None:
                return auth_401

        if data == "AUTH_REQUIRED" or (isinstance(data, dict) and data.get("auth_required")):
            return academic.build_lms_auth_card() if domain == "LMS" else academic.build_portal_auth_card()

        t_lower = tool_name.lower()
        if domain == "BUS":
            return campus.build_bus_card(data)
        if domain == "CAFETERIA":
            return campus.build_cafeteria_card(data, query=query)
        if domain == "TIMETABLE":
            return academic.build_timetable_card(data, is_app=is_app)
        if domain == "GRADE":
            return academic.build_grade_card(data)
        if domain == "NOTICE":
            return campus.build_notice_card(data, query=query)
        if domain == "SCHEDULE":
            return campus.build_schedule_card(data)
        if domain == "LMS":
            return academic.build_lms_card(data)
        if domain == "DIRECTORY":
            return campus.build_directory_card(data)
        if domain == "WEATHER":
            return campus.build_weather_card(data)
        if domain == "LIBRARY":
            return campus.build_library_card(data)
        if domain in ("PORTAL", "ACADEMIC"):
            if data == "FETCH_FAILED" or (isinstance(data, dict) and data.get("status") == "FETCH_FAILED"):
                return academic.build_academic_fetch_failed_card(data)
            if not data:
                return academic.build_portal_auth_card()
            if isinstance(data, dict) and "datasets" in data:
                academic_keys = (
                    "koreanName",
                    "departmentName",
                    "acquiredCredits",
                    "gradeAverage",
                    "enrollmentStatus",
                    "studentId",
                )
                if not any(data.get(k) for k in academic_keys):
                    return None
            return academic.build_academic_card(data)
        if domain in ("CAMPUS_WATCH", "WATCH", "LOCAL_WATCH"):
            return campus.build_campus_watch_card(data)
        if domain in ("INU_AI_KNOWLEDGE", "INU_AI", "CITATION"):
            return search.build_inuchat_citation_card(data)
        if domain in ("REMINDER", "NOTIFICATION") or "reminder" in t_lower:
            return notifications.build_reminder_card(data)
        if domain in ("DAILY_BRIEF", "BRIEF") or "daily_brief" in t_lower:
            return notifications.build_daily_brief_card(data)
        if domain in ("KEYWORD", "NOTICE_KEYWORD") or "keyword" in t_lower:
            return notifications.build_keyword_card(data)
        if domain in ("SETTINGS", "MY_SETTINGS") or "settings" in t_lower:
            return notifications.build_settings_card(data)
        if domain in ("SEARCH", "UNIFIED_SEARCH") or "unifiedsearch" in t_lower or "search" in t_lower:
            return search.build_unified_search_card(data, query=query)
        if domain in ("CLUB", "API_CLUB_LIST") or "club" in t_lower:
            return campus.build_club_card(data)
        if domain in ("LOST_PROPERTY", "API_LOST_PROPERTY") or "lost" in t_lower:
            return campus.build_lost_property_card(data)
        return None

    # 기존 테스트 호환용 메서드 위임
    @classmethod
    def _build_bus_card(cls, data: Optional[Any] = None) -> Optional[ListCard]:
        return campus.build_bus_card(data)

    @classmethod
    def _build_inuchat_citation_card(cls, data: Optional[Any] = None) -> Optional[ListCard]:
        return search.build_inuchat_citation_card(data)

    @classmethod
    def _format_cafeteria_subtitle(cls, raw_text: str) -> str:
        return campus.format_cafeteria_subtitle(raw_text)

    @classmethod
    def _build_cafeteria_card(cls, data: Optional[Any] = None, query: Optional[str] = None) -> Optional[ListCard]:
        return campus.build_cafeteria_card(data, query=query)

    @classmethod
    def _build_grade_card(cls, data: Optional[Any] = None) -> Optional[ListCard]:
        return academic.build_grade_card(data)

    @classmethod
    def _build_timetable_card(cls, data: Optional[Any] = None, is_app: bool = True) -> Optional[ListCard]:
        return academic.build_timetable_card(data, is_app=is_app)

    @classmethod
    def _build_notice_card(cls, data: Optional[Any] = None, query: Optional[str] = None) -> Optional[ListCard]:
        return campus.build_notice_card(data, query=query)

    @classmethod
    def _build_schedule_card(cls, data: Optional[Any] = None) -> Optional[ListCard]:
        return campus.build_schedule_card(data)

    @staticmethod
    def _strip_html(value: Any) -> str:
        return academic.strip_html(value)

    @classmethod
    def _build_lms_card(cls, data: Optional[Any] = None) -> Optional[GenerativeCard]:
        return academic.build_lms_card(data)

    @classmethod
    def _build_directory_card(cls, data: Optional[Any] = None) -> Optional[ListCard]:
        return campus.build_directory_card(data)

    @classmethod
    def _build_weather_card(cls, data: Optional[Any] = None) -> Optional[MetricCard]:
        return campus.build_weather_card(data)

    @classmethod
    def _build_club_card(cls, data: Optional[Any] = None) -> Optional[ListCard]:
        return campus.build_club_card(data)

    @classmethod
    def _build_lost_property_card(cls, data: Optional[Any] = None) -> Optional[ListCard]:
        return campus.build_lost_property_card(data)

    @classmethod
    def _build_library_card(cls, data: Optional[Any] = None) -> Optional[GenerativeCard]:
        return campus.build_library_card(data)

    @classmethod
    def _build_academic_card(cls, data: Optional[Any] = None) -> Optional[GenerativeCard]:
        return academic.build_academic_card(data)

    @classmethod
    def _build_portal_auth_card(cls) -> ComponentCard:
        return academic.build_portal_auth_card()

    @classmethod
    def _build_academic_fetch_failed_card(cls, data: Optional[Any] = None) -> ComponentCard:
        return academic.build_academic_fetch_failed_card(data)

    @classmethod
    def _build_lms_auth_card(cls) -> ComponentCard:
        return academic.build_lms_auth_card()

    @classmethod
    def _build_campus_watch_card(cls, data: Optional[Any] = None) -> Optional[ComponentCard]:
        return campus.build_campus_watch_card(data)

    @classmethod
    def _build_reminder_card(cls, data: Optional[Any] = None) -> Optional[ComponentCard]:
        return notifications.build_reminder_card(data)

    @classmethod
    def _build_daily_brief_card(cls, data: Optional[Any] = None) -> Optional[ComponentCard]:
        return notifications.build_daily_brief_card(data)

    @classmethod
    def _build_keyword_card(cls, data: Optional[Any] = None) -> Optional[ComponentCard]:
        return notifications.build_keyword_card(data)

    @classmethod
    def _build_settings_card(cls, data: Optional[Any] = None) -> Optional[ComponentCard]:
        return notifications.build_settings_card(data)

    @classmethod
    def _build_unified_search_card(cls, data: Optional[Any] = None, query: Optional[str] = None) -> Optional[ListCard]:
        return search.build_unified_search_card(data, query=query)
