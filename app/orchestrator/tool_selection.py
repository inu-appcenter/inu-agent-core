"""
오케스트레이터용 후보 도구 선정, 실행 컨텍스트 구성 및 도구 별칭 해석
"""
import asyncio
from typing import Any, Dict, List, Optional, Tuple
import weakref

from app.core.auth_token import extract_token
from app.core.logging import logger
from app.llm.schemas import ChatRequest
from app.orchestrator.retriever import tool_retriever
from app.orchestrator.shared import has_action_runner, is_syllabus_download_query
from app.tools.action_tool import ClientActionTool
from app.tools.base import BaseTool
from app.tools.registry import tool_registry

_INIT_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()


def _get_init_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _INIT_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _INIT_LOCKS[loop] = lock
    return lock

CORE_CATEGORIES = (
    "SEARCH", "PORTAL", "LMS", "DIRECTORY", "INU_AI_KNOWLEDGE", "LIBRARY",
    "CAFETERIA", "BUS", "TIMETABLE", "CAMPUS_WATCH", "NOTICE", "SCHEDULE",
    "COURSE", "WEATHER", "CLUB", "LOST_PROPERTY", "CAMPUS_BROWSE",
)

INTENT_TOOL_MAP = {
    ("등록금", "고지서", "납부", "tuition"): ["action_portal_get_tuition"],
    ("장학금", "장학", "scholarship"): ["action_portal_get_scholarship"],
    ("과제", "이러닝", "lms", "마감", "assignment", "사이버강의", "싸강"): [
        "action_lms_get_courses",
        "action_lms_get_upcoming_assignments",
    ],
    ("강의계획서", "실라버스", "수업계획", "syllabus"): [
        "api_getCourseOfferings",
        "api_getSyllabus",
        "action_portal_download_syllabus",
    ],
    ("개설강의", "수강편람", "개설과목", "강의목록", "수업목록", "개설 강좌"): ["api_getCourseOfferings"],
    ("동아리", "소모임", "club"): ["api_getAllClubs"],
    ("분실물", "분실", "습득", "lost"): ["api_getLostProperties"],
    ("총학생회", "총학", "council"): ["api_getCouncilNotices"],
    ("학과 공지", "과 공지", "학부 공지", "department notice"): ["api_getDepartmentNotices"],
    ("리마인더", "알림 등록", "매일 아침", "reminder"): ["action_manage_reminder"],
    ("맞춤 알림", "내 설정", "데일리 브리프 설정", "settings"): ["action_my_settings"],
    ("학적", "지도교수", "담임교수", "이수 학기", "이수학기"): ["action_portal_get_academic_record"],
    ("성적", "평점", "gpa", "취득학점", "성적표"): ["action_portal_get_grade_report"],
    ("이번 학기 성적", "이번학기 성적", "학기 성적", "학기별 성적"): ["action_portal_get_semester_grades"],
    ("시간표", "수강신청", "수업시간표", "내 시간표"): ["action_portal_get_student_timetable"],
    ("기숙사", "생활관", "사생", "배정 호실", "유니돔"): ["action_portal_get_dormitory_student_info"],
    ("외박", "외박 신청", "외박신청", "sleepover"): ["action_dorm_apply_sleepover"],
    ("내 좌석", "좌석 예약", "열람실 좌석 예약", "도서관 좌석 예약", "좌석 상태", "내 열람실", "배정된 좌석", "좌석 확인", "좌석 연장", "자리 연장"): [
        "action_lib_get_my_seat",
        "action_lib_renew_seat",
    ],
    ("starinu", "스타인유", "비교과", "마일리지", "유니포인트", "자율비교과", "핵심역량", "6c"): [
        "lookup_campus_sites",
        "campus_client_browse",
    ],
}


def build_exec_context(request: ChatRequest) -> Tuple[Dict[str, Any], str, bool, bool]:
    """요청 컨텍스트에서 실행 컨텍스트, 토큰, 앱 여부, 액션 러너 보유 여부를 반환한다."""
    client_ctx = request.client_context or {}
    is_app = bool(client_ctx.get("isApp", False))
    runner_available = has_action_runner(client_ctx)
    clean_token = extract_token(client_ctx)
    exec_context = {
        "auth": clean_token,
        "authorization": f"Bearer {clean_token}" if clean_token else "",
        "accessToken": clean_token,
        "client": request.client,
        "query": request.message,
    }
    return exec_context, clean_token, is_app, runner_available


async def _ensure_tools_indexed() -> None:
    if tool_registry.list_tools() and tool_retriever.is_indexed:
        return
    async with _get_init_lock():
        if not tool_registry.list_tools():
            await tool_registry.initialize_all_tools()
        if not tool_retriever.is_indexed:
            await tool_retriever.index_tools(tool_registry.list_tools())


async def select_candidate_tools(
    request: ChatRequest,
    *,
    clean_token: str,
    is_app: bool,
    has_action_runner: bool,
) -> List[BaseTool]:
    """의미 기반 검색, 핵심 카테고리 보강, 의도별 동적 주입을 거쳐 후보 도구 목록을 구성한다."""
    await _ensure_tools_indexed()

    candidate_tools = await tool_retriever.retrieve(
        query=request.message,
        history=request.history,
        top_k=8,
    )

    existing_cats = {t.category.upper() for t in candidate_tools}
    existing_names = {t.name for t in candidate_tools}
    for cat in CORE_CATEGORIES:
        if cat not in existing_cats:
            cat_tools = tool_registry.get_tools_by_category(cat)
            if cat_tools:
                candidate_tools.append(cat_tools[0])
                existing_cats.add(cat)
                existing_names.add(cat_tools[0].name)

    q_lower = request.message.lower()
    for keywords, aliases in INTENT_TOOL_MAP.items():
        if any(kw in q_lower for kw in keywords):
            is_front = "starinu" in keywords or "외박" in keywords
            for alias in (reversed(aliases) if is_front else aliases):
                target_t = tool_registry.get_tool(alias)
                if target_t and target_t.name not in existing_names:
                    if is_front:
                        candidate_tools.insert(0, target_t)
                    else:
                        candidate_tools.append(target_t)
                    existing_names.add(target_t.name)

    if is_syllabus_download_query(request.message):
        dl_tool = tool_registry.get_tool("action_portal_download_syllabus")
        if dl_tool:
            candidate_tools = [
                t for t in candidate_tools
                if t.name == dl_tool.name or (t.category.upper() != "COURSE" and "syllabus" not in t.name.lower())
            ]
            candidate_tools.insert(0, dl_tool)
            existing_names.add(dl_tool.name)

    if (
        any(k in q_lower for k in ("신청 메뉴", "사이트 메뉴", "페이지 메뉴", "starinu", "스타인유"))
        and not any(k in q_lower for k in ("학식", "식당", "밥", "식단", "조식", "중식", "석식", "아침", "점심", "저녁"))
    ):
        candidate_tools = [t for t in candidate_tools if t.category.upper() != "CAFETERIA"]

    if not is_app and not clean_token and has_action_runner:
        candidate_tools = [
            t for t in candidate_tools
            if isinstance(t, ClientActionTool) or t.category not in ("TIMETABLE", "TIMETABLE_GAP")
        ]
        if any(k in q_lower for k in ("시간표", "수강신청", "수업시간표", "첫 수업", "수업 시간", "공강")):
            portal_tt_tool = tool_registry.get_tool("action_portal_get_student_timetable")
            if portal_tt_tool:
                candidate_tools = [t for t in candidate_tools if t.name != portal_tt_tool.name]
                candidate_tools.insert(0, portal_tt_tool)
                existing_names.add(portal_tt_tool.name)

    return candidate_tools


def resolve_tool_for_call(fn_name: str, request: ChatRequest) -> Optional[BaseTool]:
    """LLM이 호출한 도구 이름으로 실제 레지스트리 도구를 찾고 필요 시 PDF 다운로드 액션으로 리다이렉트한다."""
    target_tool = tool_registry.get_tool(fn_name)
    if (
        target_tool
        and not isinstance(target_tool, ClientActionTool)
        and (target_tool.category.upper() == "COURSE" or "syllabus" in target_tool.name.lower())
        and is_syllabus_download_query(request.message)
    ):
        if has_action_runner(request.client_context):
            dl_override = tool_registry.get_tool("action_portal_download_syllabus")
            if dl_override:
                logger.info(f"[SYLLABUS_DL_REDIRECT] {target_tool.name} -> {dl_override.name}")
                return dl_override

    if target_tool:
        return target_tool

    fn_lower = fn_name.lower().replace("-", "_")
    for t in tool_registry.list_tools():
        t_name_lower = t.name.lower()
        t_cat_lower = t.category.lower()
        if t_name_lower == fn_lower or t_cat_lower == fn_lower:
            return t
        if ("cafeteria" in fn_lower or "menu" in fn_lower) and ("menu" in t_name_lower or t_cat_lower == "cafeteria"):
            return t
        if ("library" in fn_lower or "seat" in fn_lower or "reading" in fn_lower) and t_name_lower == "library_reading_rooms_status":
            return t
        if ("academic" in fn_lower or "schreg" in fn_lower or "portal" in fn_lower) and "portal_get_academic" in t_name_lower:
            return t
        if ("contact" in fn_lower or "directory" in fn_lower) and (
            "searchdirectory" in t_name_lower or "searchcontacts" in t_name_lower or "directory" in t_name_lower
        ):
            return t
        if ("knowledge" in fn_lower or "inuchat" in fn_lower or "regulation" in fn_lower) and (
            "knowledge" in t_name_lower or t_cat_lower == "inu_ai_knowledge"
        ):
            return t
    return None
