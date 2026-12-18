"""
클라이언트 단말기 액션 및 인증 페이지 백그라운드 탐색 실행기
(Case A-0: CampusClientBrowseTool, Case A-1/A-2: Portal / LMS / Timetable / Direct ClientActionTool)
"""
from datetime import datetime, timedelta, timezone
import re
from typing import Any, AsyncGenerator, Dict, Optional, Tuple
from uuid import uuid4

from app.core.anonymizer import build_anonymized_academic_summary, sanitize_academic_record
from app.core.logging import logger
from app.llm.schemas import AgentStreamEvent, ChatRequest
from app.orchestrator.card_synthesizer import CardSynthesizer
from app.orchestrator.shared import has_action_runner, is_timetable_tool
from app.tools.action_tool import ClientActionTool
from app.tools.base import BaseTool
from app.tools.campus_client_browse import CampusClientBrowseTool
from app.tools.registry import tool_registry


def _status_event(tool_id: str, title: str, category: str, state: str) -> AgentStreamEvent:
    return AgentStreamEvent(
        event_type="STATUS",
        status_id=tool_id,
        status_title=title,
        status_category=category,
        status_state=state,
    )


async def _resolve_syllabus_args(
    resolved_args: Dict[str, Any],
    request: ChatRequest,
    exec_context: Dict[str, Any],
) -> Tuple[Dict[str, Any], str, str]:
    """강의계획서 다운로드에 필요한 subjectCode가 빠진 경우 개설강의 조회로 보완한다."""
    kw = str(resolved_args.get("keyword") or resolved_args.get("courseName") or request.message or "")
    for noise in (
        "강의계획서", "실라버스", "수업계획서", "수업계획", "syllabus",
        "다운로드", "다운받아줘", "다운받", "다운", "pdf", "PDF",
        "파일로", "파일", "저장해줘", "저장", "가능해?", "가능해",
        "해줘", "로줘", "줘", "부탁해", "부탁", "알려줘", "보여줘",
    ):
        kw = kw.replace(noise, " ")
    kw = " ".join(kw.split()).strip()

    course_tool = tool_registry.get_tool("api_getCourseOfferings") or tool_registry.get_tool("course")
    matched_item = None
    if kw and course_tool:
        now_kst = datetime.now(timezone(timedelta(hours=9)))
        default_term = "FIRST" if now_kst.month <= 6 else "SECOND"
        alt_term = "SECOND" if default_term == "FIRST" else "FIRST"
        for try_term in (default_term, alt_term):
            try:
                c_res = await course_tool.execute(
                    {"year": now_kst.year, "term": try_term, "keyword": kw, "size": 5},
                    exec_context,
                )
                c_data = c_res.get("data") if isinstance(c_res, dict) else None
                c_items = (
                    c_data.get("content")
                    if isinstance(c_data, dict)
                    else (c_res.get("content") if isinstance(c_res, dict) else None)
                )
                if isinstance(c_items, list) and c_items:
                    kw_compact = kw.replace(" ", "").lower()
                    exact = [
                        it for it in c_items
                        if isinstance(it, dict) and str(it.get("courseTitle") or "").replace(" ", "").lower() == kw_compact
                    ]
                    matched_item = exact[0] if exact else c_items[0]
                    break
            except Exception as c_ex:
                logger.warning(f"Course lookup for syllabus download failed ({try_term}): {c_ex}")

    resolved_course_title = ""
    if isinstance(matched_item, dict):
        subj_code = str(
            matched_item.get("subjectNumber")
            or matched_item.get("courseCode")
            or matched_item.get("subjectCode")
            or ""
        ).strip()
        if subj_code:
            resolved_args["subjectCode"] = subj_code
            resolved_args["yy"] = str(matched_item.get("year") or datetime.now(timezone(timedelta(hours=9))).year)
            term_val = str(matched_item.get("term") or "").upper()
            resolved_args["tmGbn"] = "1" if term_val == "FIRST" else "2"
            resolved_course_title = str(matched_item.get("courseTitle") or "").strip()

    if not str(resolved_args.get("subjectCode") or "").strip():
        notice = (
            f"\n[SYLLABUS_DOWNLOAD_UNRESOLVED]: 요청하신 '{kw or request.message}' 과목의 정확한 교과목 코드(subjectCode)를 "
            "개설강의 목록에서 찾지 못해 다운로드를 실행할 수 없습니다. 정확한 과목명이나 학수번호를 알려주시거나 포털 종합정보시스템(ERP)에서 직접 확인하도록 안내하세요.\n"
        )
        return resolved_args, "", notice

    return resolved_args, resolved_course_title, ""


async def prepare_client_action_instruction(
    action_tool: ClientActionTool,
    tool_args: Optional[Dict[str, Any]],
    request: ChatRequest,
    exec_context: Dict[str, Any],
) -> Tuple[Any, str]:
    """ClientActionInstruction을 생성하고 강의계획서 다운로드 시 누락된 교과목 코드를 보완한다."""
    resolved_args = dict(tool_args or {})
    resolved_course_title = ""
    if action_tool.name == "action_portal_download_syllabus" and not str(resolved_args.get("subjectCode") or "").strip():
        resolved_args, resolved_course_title, notice = await _resolve_syllabus_args(
            resolved_args, request, exec_context
        )
        if notice:
            return None, notice

    client_inst = await action_tool.execute(resolved_args, exec_context)
    if resolved_course_title and getattr(client_inst, "download_metadata", None) is not None:
        safe_title = re.sub(r'[\\/:*?"<>|]+', "_", resolved_course_title)
        client_inst.download_metadata["file_name"] = f"{safe_title}_강의계획서.pdf"
    return client_inst, ""


async def execute_campus_client_browse(
    tool: CampusClientBrowseTool,
    tool_args: Dict[str, Any],
    request: ChatRequest,
    exec_context: Dict[str, Any],
    emitted_actions: set,
    tool_id: str,
    tool_display_name: str,
) -> AsyncGenerator[Tuple[Any, ...], None]:
    """Case A-0: 인증이 필요한 교내 웹페이지 단말기 백그라운드 탐색 지침을 발송한다."""
    yield (_status_event(tool_id, f"{tool_display_name} 준비 중...", tool.category, "running"), "", None, None)

    target_url = str((tool_args or {}).get("url") or "").strip()
    browse_goal = str((tool_args or {}).get("goal") or "페이지 주요 정보 확인").strip()

    if not has_action_runner(request.client_context):
        yield (
            _status_event(tool_id, f"{tool_display_name} (로그인 환경 필요)", tool.category, "completed"),
            (
                f"\n[CAMPUS_BROWSE_AUTH_REQUIRED]: '{target_url}' 페이지는 인천대학교 통합 로그인이 필요합니다. "
                "현재 환경(일반 웹)에서는 단말기 백그라운드 탐색기를 사용할 수 없으므로, "
                "인천대 캠퍼스 Chrome 확장 프로그램 또는 인팁 앱에서 이용하거나 해당 URL에 직접 접속해 확인하도록 안내하세요.\n"
            ),
            None,
            None,
        )
        return

    action_instruction = await tool.execute({"url": target_url, "goal": browse_goal}, exec_context)
    if isinstance(action_instruction, dict) and "error" in action_instruction:
        yield (
            _status_event(tool_id, f"{tool_display_name} URL 검증 실패", tool.category, "failed"),
            f"\n[CAMPUS_BROWSE_ERROR]: {action_instruction['error']}\n",
            None,
            None,
        )
        return

    resolved_session_id = getattr(request, "session_id", None) or f"sess_{uuid4().hex[:8]}"
    action_instruction.session_id = resolved_session_id
    yield (AgentStreamEvent(event_type="ACTION_REQUIRED", action=action_instruction), "", None, None)
    emitted_actions.add("CAMPUS_BROWSE")

    yield (
        _status_event(tool_id, f"{tool_display_name} 실행 중...", tool.category, "running"),
        f"\n[CAMPUS_BROWSE_DISPATCHED]: 단말기 백그라운드 브라우저에 '{target_url}' (목적: {browse_goal}) 탐색 지침을 전달했습니다.\n",
        None,
        None,
        {
            "_browse_action_dispatched": True,
            "action_id": action_instruction.action_id,
            "session_id": resolved_session_id,
            "url": target_url,
            "goal": browse_goal,
        },
    )


async def execute_direct_client_action(
    tool: ClientActionTool,
    tool_args: Dict[str, Any],
    request: ChatRequest,
    exec_context: Dict[str, Any],
    emitted_cards: set,
    emitted_actions: set,
    tool_id: str,
    tool_display_name: str,
) -> AsyncGenerator[Tuple[Any, ...], None]:
    """Case B-pre: PORTAL/LMS 외 일반 ClientActionTool(예: 도서관 좌석, 강의계획서 다운로드)을 처리한다."""
    if not has_action_runner(request.client_context):
        if tool.category not in emitted_cards:
            auth_card = CardSynthesizer.synthesize_for_domain(
                domain="PORTAL", tool_name=tool.name, data="AUTH_REQUIRED", query=request.message
            )
            if auth_card:
                yield (AgentStreamEvent(event_type="CARD", card=auth_card), "", None, None)
                emitted_cards.add(tool.category)
        yield (
            _status_event(tool_id, f"{tool_display_name} 연동 필요", tool.category, "completed"),
            f"\n[{tool.category}_STATUS]: {tool_display_name} 기능은 포털 계정 연동(모바일 앱 또는 Chrome 확장 프로그램)이 필요합니다. "
            "화면에 표시된 [포털 계정 연동하기] 카드를 통해 1회 연동을 완료한 뒤 이용할 수 있음을 안내하세요.\n",
            None,
            None,
        )
        return

    if tool.category in emitted_actions:
        return

    try:
        client_inst, unresolved_notice = await prepare_client_action_instruction(
            tool, tool_args, request, exec_context
        )
    except Exception as ex:
        logger.warning(f"Failed to execute ClientActionTool {tool.name}: {ex}")
        yield (
            _status_event(tool_id, f"{tool_display_name} 실행 준비 실패", tool.category, "failed"),
            f"\n[{tool.category}_ERROR]: {tool_display_name} 단말기 요청을 준비하지 못했습니다 ({ex}).\n",
            None,
            None,
        )
        return

    if unresolved_notice:
        yield (_status_event(tool_id, f"{tool_display_name} 과목 코드 확인 필요", tool.category, "empty"), unresolved_notice, None, None)
        return

    if hasattr(client_inst, "action_id"):
        if getattr(request, "session_id", None):
            client_inst.session_id = request.session_id
        yield (AgentStreamEvent(event_type="ACTION_REQUIRED", action=client_inst), "", None, None)
        emitted_actions.add(tool.category)
        yield (
            _status_event(tool_id, f"{tool_display_name} 조회 중...", tool.category, "running"),
            f"\n[{tool.category}_STATUS]: 단말기에서 {tool_display_name} 요청을 실행 중입니다.\n",
            None,
            None,
        )


def _extract_preloaded_domain_data(
    tool: BaseTool,
    client_ctx: Dict[str, Any],
    is_academic_tool: bool,
    tt_tool: bool,
) -> Any:
    if tool.category == "PORTAL" and is_academic_tool:
        data = (
            client_ctx.get("academic")
            or client_ctx.get("academicDisplay")
            or client_ctx.get("studentInfo")
            or client_ctx.get("student")
        )
        if not data and ("departmentName" in client_ctx or "advisorProfessorName" in client_ctx):
            return client_ctx
        return data
    if tt_tool:
        return (
            client_ctx.get("studentTimetable")
            or client_ctx.get("timetable")
            or client_ctx.get("courses")
            or client_ctx.get("tlsnTimetable")
        )
    if tool.category == "LMS":
        return client_ctx.get("lms")
    return None


def _summarize_preloaded_data(
    tool: BaseTool,
    domain_data: Any,
    client_ctx: Dict[str, Any],
    tt_tool: bool,
) -> Tuple[str, Dict[str, Any], str, Any]:
    if tt_tool:
        ac_data = domain_data if isinstance(domain_data, dict) else {"items": domain_data}
        classes = domain_data if isinstance(domain_data, list) else (
            domain_data.get("items") or domain_data.get("courses") or domain_data.get("todayClasses") or []
        )
        lines = ["\n[학교 포털 수강신청 시간표 연동 데이터]:"]
        if classes:
            lines.append(f"- 수강신청 완료된 교과목 (총 {len(classes)}과목):")
            for c in classes[:10]:
                if isinstance(c, dict):
                    c_name = c.get("title") or c.get("courseName") or c.get("subject") or c.get("name") or "과목"
                    c_room = c.get("room") or c.get("classroom") or c.get("location") or ""
                    c_time = c.get("time") or c.get("classTime") or ""
                    lines.append(f"  • {c_name} | {c_time} | {c_room}".rstrip(" |"))
        else:
            lines.append("- 현재 학기에 등록된 수강신청 내역이 없습니다.")
        return "\n".join(lines) + "\n", ac_data, "TIMETABLE", domain_data

    if tool.category == "PORTAL" and isinstance(domain_data, dict):
        display_data = client_ctx.get("academicDisplay")
        merged = {**domain_data, **(display_data if isinstance(display_data, dict) else {})}
        clean_academic = sanitize_academic_record(merged)
        return build_anonymized_academic_summary(clean_academic), clean_academic, tool.category, (client_ctx.get("academicDisplay") or domain_data)

    if tool.category == "LMS" and isinstance(domain_data, (dict, list)):
        events = domain_data.get("events") or domain_data.get("assignments") or [] if isinstance(domain_data, dict) else domain_data
        courses = domain_data.get("courses") or [] if isinstance(domain_data, dict) else []
        lines = ["\n[이러닝(LMS) 실제 학생 연동 데이터]:"]
        if events:
            lines.append(f"- 다가오는 과제/시험/일정 (총 {len(events)}건):")
            for ev in events[:8]:
                if isinstance(ev, dict):
                    ev_name = ev.get("name") or ev.get("title") or "과제"
                    c_info = ev.get("course")
                    c_name = c_info.get("fullname") if isinstance(c_info, dict) else str(c_info or "")
                    due_str = ev.get("formattedtime") or "마감일시 미정"
                    lines.append(f"  • {f'[{c_name}] ' if c_name else ''}{ev_name} (마감: {due_str})")
        else:
            lines.append("- 다가오는 마감 예정 과제 및 일정: 없음 (모두 완료 또는 등록된 과제 없음)")
        if courses:
            lines.append(f"- 현재 수강 중인 강좌 (총 {len(courses)}과목):")
            for c in courses[:10]:
                if isinstance(c, dict):
                    c_name = c.get("fullname") or c.get("name") or ""
                    if c_name:
                        lines.append(f"  • {c_name}")
        return "\n".join(lines) + "\n", {}, tool.category, domain_data

    return "", {}, "", None


def _resolve_fallback_action_tool(tool: BaseTool, q_lower: str, tt_tool: bool) -> BaseTool:
    t_lower = tool.name.lower()
    fallback_alias = None
    if tool.category == "PORTAL" and (not isinstance(tool, ClientActionTool) or t_lower == "action_portal_get_academic_record"):
        if "timetable" in t_lower or any(k in q_lower for k in ("시간표", "수강신청", "수업시간표")):
            fallback_alias = "action_portal_get_student_timetable"
        elif "semester_grade" in t_lower or any(k in q_lower for k in ("이번 학기 성적", "이번학기 성적", "학기 성적", "학기별 성적")):
            fallback_alias = "action_portal_get_semester_grades"
        elif "grade" in t_lower or any(k in q_lower for k in ("성적", "성적표", "평점", "gpa", "취득학점")):
            fallback_alias = "action_portal_get_grade_report"
        elif "scholarship" in t_lower or any(k in q_lower for k in ("장학금", "장학")):
            fallback_alias = "action_portal_get_scholarship"
        elif "tuition" in t_lower or any(k in q_lower for k in ("등록금", "고지서", "납부")):
            fallback_alias = "action_portal_get_tuition"
        elif "dorm" in t_lower or any(k in q_lower for k in ("기숙사", "생활관", "사생", "배정 호실")):
            fallback_alias = "action_portal_get_dormitory_student_info"
        elif not isinstance(tool, ClientActionTool):
            fallback_alias = "action_portal_get_academic_record"
    elif not isinstance(tool, ClientActionTool) and tool.category == "LMS":
        fallback_alias = (
            "action_lms_get_courses"
            if any(k in q_lower for k in ("수강 중", "수강중", "과목 목록", "강좌 목록", "듣는 강의", "수강 과목"))
            else "action_lms_get_upcoming_assignments"
        )
    elif not isinstance(tool, ClientActionTool) and (tool.category in ("TIMETABLE", "TIMETABLE_GAP") or tt_tool):
        fallback_alias = "action_portal_get_student_timetable"

    if fallback_alias and fallback_alias != t_lower:
        mapped = tool_registry.get_tool(fallback_alias)
        if mapped:
            logger.info(f"[ACTION_FALLBACK_MAP] {tool.name} -> {mapped.name}")
            return mapped
    return tool


def _auth_required_summary(category: str) -> str:
    if category == "PORTAL":
        return (
            "\n[PORTAL_STATUS]: 현재 세션에는 연동된 학생의 실제 학적 데이터가 없습니다. "
            "대화창에 표시된 [포털 계정 연동하기] 카드를 눌러 1회 연동을 완료하면 즉시 조회가 가능함을 학생에게 친절히 안내하세요. "
            "(⚠️ 중요 지침: 앱의 '설정'이나 '마이페이지' 등 다른 메뉴로 이동하라고 안내하지 마세요! "
            "오직 '화면에 표시된 [포털 계정 연동하기] 카드를 눌러 연동을 진행해 주세요'라고만 정확히 안내해야 합니다.)\n"
        )
    return (
        "\n[LMS_STATUS]: 현재 세션에는 연동된 학생의 실제 이러닝(LMS) 데이터가 없습니다. "
        "대화창에 표시된 [포털 계정 연동하기] 카드를 눌러 1회 연동을 완료하면 이러닝 과제와 학적 조회가 즉시 가능함을 학생에게 친절히 안내하세요. "
        "(⚠️ 중요 지침: 인천대학교 포털, 이러닝(LMS), 도서관은 모두 동일한 포털 계정(학번/비밀번호)을 사용하므로 1회 등록 시 모두 함께 연동됩니다. "
        "앱의 '설정'이나 '마이페이지' 등 다른 메뉴를 안내하지 말고, 오직 '화면에 표시된 [포털 계정 연동하기] 카드를 눌러 연동을 진행해 주세요'라고만 정확히 안내해야 합니다.)\n"
    )


def _portal_fetch_failed_summary(tool_name: str, err_msg: str, *, is_web: bool) -> str:
    t_lower = tool_name.lower()
    if is_web and "tuition" in t_lower:
        return (
            "\n[PORTAL_STATUS]: 현재 챗불이 AI 에이전트 시스템에서는 등록금 납부 고지서의 직접 조회를 지원하지 않습니다 (미지원 학사 영역). "
            "학생의 기기나 세션 문제로 인한 실패가 아니므로 절대 사용자나 세션 탓을 하지 마십시오. "
            "학생에게 '현재 챗불이 AI에서는 등록금 납부 고지서 직접 조회를 지원하지 않습니다. 인천대학교 포털 종합정보시스템(ERP) 웹사이트에서 확인해 주시기 바랍니다'라고 서비스 한계를 솔직하게 안내하세요. (⚠️ 중요 지침: 계정 연동 카드를 누르라고 절대 안내하지 마세요!)\n"
        )
    if is_web and "scholarship" in t_lower:
        return (
            "\n[PORTAL_STATUS]: 현재 챗불이 AI 에이전트 시스템에서는 장학금 수혜 상세 내역의 직접 조회를 지원하지 않습니다 (미지원 학사 영역). "
            "학생의 기기나 세션 문제로 인한 실패가 아니므로 절대 사용자나 세션 탓을 하지 마십시오. "
            "학생에게 '현재 챗불이 AI에서는 장학금 상세 수혜 내역 직접 조회를 지원하지 않습니다. 인천대학교 포털 종합정보시스템 웹사이트에서 확인해 주시기 바랍니다'라고 서비스 한계를 솔직하게 안내하세요. (⚠️ 중요 지침: 계정 연동 카드를 누르라고 절대 안내하지 마세요!)\n"
        )
    if is_web:
        return (
            f"\n[PORTAL_STATUS]: 학생의 포털 계정은 정상 연동되어 있으나, 현재 세션에 동기화된 학적 정보를 불러오지 못했습니다. ({err_msg}) "
            "학생에게 계정 연동은 잘 유지되어 있으니 잠시 후 같은 질문을 다시 시도해 주시거나 인팁 모바일 앱에서 확인해 달라고 친절하게 안내하세요. (⚠️ 중요 지침: 계정 연동 카드를 다시 누르라고 절대 안내하지 마세요!)\n"
        )
    return (
        f"\n[PORTAL_STATUS]: 학생의 포털 계정은 정상 연동되어 있으나, 학교 ERP(종합정보시스템) 응답 지연으로 학적 정보를 일시적으로 불러오지 못했습니다. ({err_msg}) "
        "학생에게 계정 연동은 잘 유지되어 있으니 잠시 후 같은 질문을 다시 시도해 달라고 친절하게 안내하세요. (⚠️ 중요 지침: 계정 연동 카드를 다시 누르라고 절대 안내하지 마세요!)\n"
    )


async def _handle_runner_action_dispatch(
    tool: BaseTool,
    tool_args: Dict[str, Any],
    request: ChatRequest,
    exec_context: Dict[str, Any],
    emitted_cards: set,
    emitted_actions: set,
    tool_id: str,
    tool_display_name: str,
    *,
    is_app: bool,
    tt_tool: bool,
    is_explicit_portal_tt: bool,
    action_category: str,
    is_portal_linked: bool,
    portal_meta: Dict[str, Any],
) -> AsyncGenerator[Tuple[str, bool, Optional[AgentStreamEvent], bool], None]:
    """로컬 액션 러너(앱/확장)가 있을 때 단말기 액션 발송 또는 폴백 카드·안내를 생성한다."""
    has_dispatched = False
    if action_category not in emitted_actions:
        try:
            action_tool = _resolve_fallback_action_tool(tool, request.message.lower(), tt_tool)
            if not is_app and isinstance(action_tool, ClientActionTool) and "student_timetable" in action_tool.name.lower():
                action_category = "PORTAL"
                is_explicit_portal_tt = True

            instruction, unresolved_notice = await prepare_client_action_instruction(
                action_tool, tool_args, request, exec_context
            )
            if unresolved_notice:
                yield (
                    unresolved_notice,
                    False,
                    _status_event(tool_id, f"{tool_display_name} 과목 코드 확인 필요", tool.category, "empty"),
                    True,
                )
                return
            if hasattr(instruction, "action_id"):
                if getattr(request, "session_id", None):
                    instruction.session_id = request.session_id
                logger.info(
                    f"[ACTION_DISPATCHED] action_id={instruction.action_id} domain={instruction.auth_domain} "
                    f"target={instruction.request.url if instruction.request else 'none'} session_id={instruction.session_id}"
                )
                yield ("", False, AgentStreamEvent(event_type="ACTION_REQUIRED", action=instruction), False)
                emitted_actions.add(action_category)
                has_dispatched = True
        except Exception as ex:
            logger.warning(f"Failed to generate client action for {tool.name}: {ex}")

    if has_dispatched:
        if tt_tool and not is_explicit_portal_tt:
            summary = (
                f"\n[TIMETABLE_STATUS]: 학생의 모바일 단말기(앱)에 최신 학교 시스템 조회 지침(Action: {tool.name})을 전달했습니다. "
                "현재 세션에 사전 동기화된 이번 학기 수강신청/시간표 데이터가 없습니다. "
                "(⚠️ 최우선 핵심 지침: 임의의 과목명이나 강의실을 절대로 지어내지 마세요! "
                "또한 단일 대화 턴이므로 '잠시만 기다려 주세요' 또는 '불러오는 중입니다'라는 말로만 답변을 끝내지 마십시오. "
                "'현재 인팁에 동기화된 이번 학기 수강신청 시간표가 등록되어 있지 않습니다. 인팁 앱의 [시간표] 탭에서 시간표를 추가하거나 관리할 수 있습니다'라고 대안과 함께 친절하고 명확하게 안내하세요.)\n"
            )
            if "TIMETABLE" not in emitted_cards:
                fb_card = CardSynthesizer.synthesize_for_domain(
                    domain="TIMETABLE", tool_name=tool.name, data=None, query=request.message, is_app=is_app
                )
                if fb_card:
                    emitted_cards.add("TIMETABLE")
                    yield ("", True, AgentStreamEvent(event_type="CARD", card=fb_card), False)
            yield (summary, True, None, False)
            return
        summary = (
            f"\n[{tool.category}_STATUS]: 학생의 모바일 단말기(앱)에 최신 학교 시스템 조회 지침(Action: {tool.name})을 하달했습니다. "
            "현재 단말기가 학교 종합정보시스템(ERP)과 직접 통신하여 최신 학적 내역을 확인하고 있습니다. "
            "(⚠️ 최우선 핵심 지침: 단말기 조회가 완료되기 전까지 시스템 조회 데이터에 정보가 없으므로, 임의의 정보를 절대로 지어내거나 추측하지 마세요! "
            "계정 연동 카드를 누르라고 안내하지 말고, '기기에서 학교 포털 종합정보시스템(ERP)에 접속하여 최신 학적 정보를 불러오는 중입니다'라고 안내하세요.)\n"
        )
        yield (summary, True, None, False)
        return

    if tool.category == "PORTAL" and is_portal_linked:
        err_msg = portal_meta.get("academicErrorMessage") or "포털 또는 ERP 응답을 확인하지 못했습니다."
        target_domain = "TIMETABLE" if tt_tool else "PORTAL"
        if target_domain not in emitted_cards:
            card_payload = None if tt_tool else {"status": "FETCH_FAILED", "message": err_msg}
            fail_card = CardSynthesizer.synthesize_for_domain(
                domain=target_domain, tool_name=tool.name, data=card_payload, query=request.message,
                is_app=is_app if tt_tool else False,
            )
            if fail_card:
                emitted_cards.add(target_domain)
                emitted_cards.add(tool.category)
                yield ("", False, AgentStreamEvent(event_type="CARD", card=fail_card), False)
        yield (_portal_fetch_failed_summary(tool.name, err_msg, is_web=False), False, None, False)
        return

    if tool.category not in emitted_cards:
        auth_card = CardSynthesizer.synthesize_for_domain(
            domain=tool.category, tool_name=tool.name, data="AUTH_REQUIRED", query=request.message
        )
        if auth_card:
            emitted_cards.add(tool.category)
            yield ("", False, AgentStreamEvent(event_type="CARD", card=auth_card), False)
    yield (_auth_required_summary(tool.category), False, None, False)


async def _handle_web_fallback(
    tool: BaseTool,
    request: ChatRequest,
    emitted_cards: set,
    *,
    is_app: bool,
    tt_tool: bool,
    is_portal_linked: bool,
    portal_meta: Dict[str, Any],
) -> AsyncGenerator[Tuple[str, Optional[AgentStreamEvent]], None]:
    """웹 환경에서 사전 동기화 데이터가 없을 때 카드 및 안내 문구를 생성한다."""
    if tt_tool and not is_portal_linked and not is_app:
        if "PORTAL" not in emitted_cards:
            auth_card = CardSynthesizer.synthesize_for_domain(
                domain="PORTAL", tool_name=tool.name, data="AUTH_REQUIRED", query=request.message
            )
            if auth_card:
                emitted_cards.add("PORTAL")
                yield ("", AgentStreamEvent(event_type="CARD", card=auth_card))
        yield (
            "\n[PORTAL_STATUS]: 현재 웹 세션에는 포털 계정이 연동되어 있지 않아 시간표를 조회할 수 없습니다. "
            "화면에 표시된 [포털 계정 연동하기] 카드를 눌러 1회 연동을 완료하면 시간표를 바로 확인할 수 있음을 안내하세요.\n",
            None,
        )
        return

    if tt_tool:
        if "TIMETABLE" not in emitted_cards:
            fb_card = CardSynthesizer.synthesize_for_domain(
                domain="TIMETABLE", tool_name=tool.name, data=None, query=request.message
            )
            if fb_card:
                emitted_cards.add("TIMETABLE")
                yield ("", AgentStreamEvent(event_type="CARD", card=fb_card))
        yield (
            "\n[TIMETABLE_STATUS]: 현재 세션에는 동기화된 이번 학기 수강신청/시간표 데이터가 없습니다. (등록된 수업 없음) "
            "(⚠️ 최우선 핵심 지침: 임의의 과목명이나 강의실을 절대로 지어내지 마세요! "
            "사용자에게 '현재 인팁에 동기화된 이번 학기 수강신청 시간표가 등록되어 있지 않습니다. 인팁 앱의 [시간표] 탭에서 시간표를 추가하거나 관리할 수 있으며, 또는 포털 종합정보시스템의 수강신청 내역에서 확인하실 수 있습니다'라고 대안과 함께 친절하고 명확하게 안내하세요.)\n",
            None,
        )
        return

    if tool.category == "PORTAL" and is_portal_linked:
        err_msg = portal_meta.get("academicErrorMessage") or "현재 세션에 동기화된 학적 정보가 없습니다."
        if "PORTAL" not in emitted_cards:
            fail_card = CardSynthesizer.synthesize_for_domain(
                domain="PORTAL", tool_name=tool.name, data={"status": "FETCH_FAILED", "message": err_msg}, query=request.message
            )
            if fail_card:
                emitted_cards.add("PORTAL")
                emitted_cards.add(tool.category)
                yield ("", AgentStreamEvent(event_type="CARD", card=fail_card))
        yield (_portal_fetch_failed_summary(tool.name, err_msg, is_web=True), None)
        return

    if tool.category not in emitted_cards:
        auth_card = CardSynthesizer.synthesize_for_domain(
            domain=tool.category, tool_name=tool.name, data="AUTH_REQUIRED", query=request.message
        )
        if auth_card:
            emitted_cards.add(tool.category)
            yield ("", AgentStreamEvent(event_type="CARD", card=auth_card))
    yield (_auth_required_summary(tool.category), None)


async def execute_client_action_flow(
    tool: BaseTool,
    tool_args: Dict[str, Any],
    request: ChatRequest,
    exec_context: Dict[str, Any],
    emitted_cards: set,
    emitted_actions: set,
    tool_id: str,
    tool_display_name: str,
) -> AsyncGenerator[Tuple[Any, ...], None]:
    """Case A: 포털/LMS/미인증 시간표 조회 및 P2P 단말기 액션 발송/웹 폴백을 처리한다."""
    yield (_status_event(tool_id, f"{tool_display_name} 조회 중...", tool.category, "running"), "", None, None)

    client_ctx = request.client_context or {}
    is_app = bool(client_ctx.get("isApp", False))
    has_runner = has_action_runner(client_ctx)
    portal_meta = client_ctx.get("portal") if isinstance(client_ctx.get("portal"), dict) else {}
    is_portal_linked = portal_meta.get("linked") is True

    is_academic_tool = "academic" in tool.name.lower() or "grade" in tool.name.lower()
    tt_tool = is_timetable_tool(tool)
    domain_data = _extract_preloaded_domain_data(tool, client_ctx, is_academic_tool, tt_tool)

    summary_out = ""
    ac_data_out: Dict[str, Any] = {}
    has_dispatched = False

    if domain_data and isinstance(domain_data, (dict, list)):
        summary_out, ac_data_out, card_domain, card_src = _summarize_preloaded_data(
            tool, domain_data, client_ctx, tt_tool
        )
        if card_domain and card_domain not in emitted_cards:
            card = CardSynthesizer.synthesize_for_domain(
                domain=card_domain, tool_name=tool.name, data=card_src, query=request.message,
                is_app=is_app if card_domain == "TIMETABLE" else False,
            )
            if card:
                yield (AgentStreamEvent(event_type="CARD", card=card), "", None, None)
                emitted_cards.add(card_domain)
    else:
        q_lower = request.message.lower()
        is_explicit_portal_tt = not is_app and (
            (isinstance(tool, ClientActionTool) and "student_timetable" in tool.name.lower())
            or (tool.category == "PORTAL" and any(k in q_lower for k in ("시간표", "수강신청", "수업시간표")))
            or (tt_tool and not exec_context.get("auth"))
        )
        action_category = "PORTAL" if is_explicit_portal_tt else ("TIMETABLE" if tt_tool else tool.category)

        if has_runner and (not tt_tool or is_explicit_portal_tt):
            async for seg_summary, dispatched, ev, early_return in _handle_runner_action_dispatch(
                tool, tool_args, request, exec_context, emitted_cards, emitted_actions,
                tool_id, tool_display_name, is_app=is_app, tt_tool=tt_tool,
                is_explicit_portal_tt=is_explicit_portal_tt, action_category=action_category,
                is_portal_linked=is_portal_linked, portal_meta=portal_meta,
            ):
                if ev:
                    yield (ev, seg_summary if early_return else "", None, None)
                if early_return:
                    return
                if seg_summary:
                    summary_out = seg_summary
                if dispatched:
                    has_dispatched = True
        else:
            async for seg_summary, ev in _handle_web_fallback(
                tool, request, emitted_cards, is_app=is_app, tt_tool=tt_tool,
                is_portal_linked=is_portal_linked, portal_meta=portal_meta,
            ):
                if ev:
                    yield (ev, "", None, None)
                if seg_summary:
                    summary_out = seg_summary

    if has_dispatched:
        status_state, status_title = "running", f"{tool_display_name} 조회 중..."
    elif domain_data or (not has_runner and tt_tool) or (not has_runner and is_portal_linked):
        status_state, status_title = "completed", f"{tool_display_name} 확인 완료"
    elif not has_runner and not is_portal_linked:
        status_state, status_title = "completed", f"{tool_display_name} 연동 안내"
    else:
        status_state, status_title = "failed", f"{tool_display_name} 조회 실패"

    yield (_status_event(tool_id, status_title, tool.category, status_state), summary_out, ac_data_out, None)
