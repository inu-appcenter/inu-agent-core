"""
도구 카테고리 및 이름에 따른 사용자 표시용 한글 명칭 매핑
"""

_EXACT_OR_SUBSTRING_MAP = (
    ("student_timetable", "포털 수강신청 시간표"),
    ("semester_grade", "포털 이번 학기 성적"),
    ("grade_report", "포털 성적표 및 취득학점"),
    ("scholarship", "포털 장학금 수혜 내역"),
    ("tuition", "포털 등록금 납부 내역"),
    ("my_seat", "학산도서관 내 좌석 정보"),
    ("lms_get_courses", "이러닝(LMS) 수강 강좌 목록"),
)

_EXACT_NAME_MAP = {
    "lookup_campus_sites": "인천대학교 공식 사이트 지도",
    "campus_web_fetch": "인천대학교 공개 웹페이지 탐색",
    "campus_client_browse": "인천대학교 인증 페이지 백그라운드 탐색",
}

_CATEGORY_MAP = {
    "PORTAL": "포털 종합정보(ERP) 학적 데이터",
    "LMS": "이러닝(LMS) 강의 및 과제",
    "LIBRARY": "학산도서관 좌석/열람실 시스템",
    "CAMPUS_WATCH": "학산도서관 실시간 빈자리 알림 예약",
    "CAFETERIA": "학생식당 메뉴 정보",
    "BUS": "인천시 실시간 시내버스 도착 정보",
    "NOTICE": "학교 공식 공지사항",
    "SCHEDULE": "학사 일정 정보",
    "TIMETABLE": "학사 강의 시간표 정보",
    "DIRECTORY": "교내 부서/학과 연락처",
    "WEATHER": "캠퍼스 날씨 정보",
    "COURSE": "개설 교과목 및 강의계획서",
    "INU_AI_KNOWLEDGE": "인천대학교 학칙·규정 지식베이스",
    "REMINDER": "맞춤 푸시 알림 예약 및 관리",
    "DAILY_BRIEF": "데일리 브리프 아침 일정 설정",
    "KEYWORD": "공지사항 키워드 알림 구독",
    "SETTINGS": "내 맞춤 알림 및 브리프 설정 종합",
    "SEARCH": "인천대학교 전 도메인 고도화 통합 검색",
    "CLUB": "교내 동아리 목록 정보",
    "LOST_PROPERTY": "학내 분실물 습득/신고 정보",
    "TIMETABLE_GAP": "시간표 공강 및 여유 시간 분석",
    "CAMPUS_BROWSE": "인천대학교 사이트 능동 탐색",
}


def resolve_tool_display_name(category: str, name: str) -> str:
    """도구 카테고리와 식별자를 사용자 표시용 한글 이름으로 변환한다."""
    name_lower = name.lower()
    if name_lower in _EXACT_NAME_MAP:
        return _EXACT_NAME_MAP[name_lower]
    for key, label in _EXACT_OR_SUBSTRING_MAP:
        if key in name_lower:
            return label
    if "dormitory" in name_lower or "sleepover" in name_lower:
        return "포털 생활원(기숙사) 정보"

    if category in _CATEGORY_MAP:
        return _CATEGORY_MAP[category]

    if "unified" in name_lower or "search" in name_lower:
        return "인천대학교 전 도메인 고도화 통합 검색"
    if "watch" in name_lower or "sniper" in name_lower:
        return "학산도서관 실시간 빈자리 알림 예약"
    if "timetable" in name_lower:
        return "학사 강의 시간표 정보"
    if "cafeteria" in name_lower or "menu" in name_lower:
        return "학생식당 메뉴 정보"
    if "syllabus" in name_lower or "course" in name_lower:
        return "개설 교과목 및 강의계획서"
    if "bus" in name_lower and "syllabus" not in name_lower:
        return "인천시 실시간 시내버스 도착 정보"
    if "notice" in name_lower:
        return "학교 공식 공지사항"
    if "weather" in name_lower:
        return "캠퍼스 날씨 정보"
    if "directory" in name_lower or "contact" in name_lower:
        return "교내 부서 및 연락처"
    if "library" in name_lower or "seat" in name_lower:
        return "학산도서관 시스템"
    return name
    return name
