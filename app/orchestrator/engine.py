"""
Core Agent Orchestration Engine
Integrates Tool Registry, Tool Pruner (Gemma 27B optimization), and ReAct execution with SSE streaming.
"""
from typing import AsyncGenerator, List, Dict, Any, Optional
from datetime import datetime, timezone, timedelta
import json
import re

from app.core.logging import logger
from app.core.anonymizer import (
    sanitize_text,
    sanitize_academic_record,
    build_anonymized_academic_summary,
)
from app.core.ssv_parser import normalize_action_callback_data
from app.llm.client import llm_client
from app.llm.schemas import ChatRequest, AgentStreamEvent, ChatActionCallbackRequest
from app.orchestrator.prompts import (
    get_tool_orchestration_prompt,
    get_system_prompt_for_client,
    classify_out_of_scope,
    get_out_of_scope_refusal_message,
    is_out_of_scope_question,
    OUT_OF_SCOPE_REFUSAL_MESSAGE,
)
from app.orchestrator.retriever import tool_retriever
from app.orchestrator.card_synthesizer import CardSynthesizer
from app.orchestrator.router import AgentRouter
from app.tools.base import BaseTool
from app.tools.action_tool import ClientActionTool
from app.tools.campus_client_browse import CampusClientBrowseTool
from app.tools.registry import tool_registry
from app.tools.coercer import SchemaCoercer
from app.orchestrator.drill_down import DrillDownEvaluator
from app.orchestrator.slot_filler import SlotFillingValidator
from app.orchestrator.serializer import GenericMcpDataSerializer
from app.orchestrator.session_store import action_session_store


def resolve_tool_display_name(category: str, name: str) -> str:
    name_lower = name.lower()
    if "student_timetable" in name_lower:
        return "포털 수강신청 시간표"
    elif "semester_grade" in name_lower:
        return "포털 이번 학기 성적"
    elif "grade_report" in name_lower:
        return "포털 성적표 및 취득학점"
    elif "scholarship" in name_lower:
        return "포털 장학금 수혜 내역"
    elif "tuition" in name_lower:
        return "포털 등록금 납부 내역"
    elif "dormitory" in name_lower or "sleepover" in name_lower:
        return "포털 생활원(기숙사) 정보"
    elif "my_seat" in name_lower:
        return "학산도서관 내 좌석 정보"
    elif "lms_get_courses" in name_lower:
        return "이러닝(LMS) 수강 강좌 목록"
    elif name_lower == "lookup_campus_sites":
        return "인천대학교 공식 사이트 지도"
    elif name_lower == "campus_web_fetch":
        return "인천대학교 공개 웹페이지 탐색"
    elif name_lower == "campus_client_browse":
        return "인천대학교 인증 페이지 백그라운드 탐색"

    category_map = {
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
    if category in category_map:
        return category_map[category]

    if "unified" in name_lower or "search" in name_lower:
        return "인천대학교 전 도메인 고도화 통합 검색"
    elif "watch" in name_lower or "sniper" in name_lower:
        return "학산도서관 실시간 빈자리 알림 예약"
    elif "timetable" in name_lower:
        return "학사 강의 시간표 정보"
    elif "cafeteria" in name_lower or "menu" in name_lower:
        return "학생식당 메뉴 정보"
    elif "syllabus" in name_lower or "course" in name_lower:
        return "개설 교과목 및 강의계획서"
    elif "bus" in name_lower and "syllabus" not in name_lower:
        return "인천시 실시간 시내버스 도착 정보"
    elif "notice" in name_lower:
        return "학교 공식 공지사항"
    elif "weather" in name_lower:
        return "캠퍼스 날씨 정보"
    elif "directory" in name_lower or "contact" in name_lower:
        return "교내 부서 및 연락처"
    elif "library" in name_lower or "seat" in name_lower:
        return "학산도서관 시스템"

    return name


class AgentOrchestrator:
    async def run_stream(self, request: ChatRequest) -> AsyncGenerator[AgentStreamEvent, None]:
        """
        Execute streaming chat with Native OpenAI Tool Calling, autonomous ReAct chaining,
        SDUI generative card synthesis, and INUChat direct pass-through.
        """
        # 0. Out-of-scope hard guardrail (Coding, pure math, unrelated universities)
        out_of_scope_reason = classify_out_of_scope(request.message)
        if out_of_scope_reason is not None:
            logger.info(f"Out-of-scope question detected ({out_of_scope_reason}): '{request.message[:30]}...' -> streaming refusal.")
            yield AgentStreamEvent(event_type="TOKEN", content=get_out_of_scope_refusal_message(out_of_scope_reason))
            yield AgentStreamEvent(event_type="DONE")
            return

        # 1. Index and retrieve candidate tools
        if not tool_registry.list_tools():
            await tool_registry.initialize_all_tools()
        if not tool_retriever.is_indexed:
            await tool_retriever.index_tools(tool_registry.list_tools())

        candidate_tools = await tool_retriever.retrieve(
            query=request.message,
            history=request.history,
            top_k=8,
        )

        # Ensure essential core domain tools are available in the candidate pool
        core_categories = [
            "SEARCH", "PORTAL", "LMS", "DIRECTORY", "INU_AI_KNOWLEDGE", "LIBRARY",
            "CAFETERIA", "BUS", "TIMETABLE", "CAMPUS_WATCH", "NOTICE", "SCHEDULE",
            "COURSE", "WEATHER", "CLUB", "LOST_PROPERTY", "CAMPUS_BROWSE"
        ]
        existing_cats = {t.category.upper() for t in candidate_tools}
        existing_tool_names = {t.name for t in candidate_tools}

        for cat in core_categories:
            if cat not in existing_cats:
                cat_tools = tool_registry.get_tools_by_category(cat)
                if cat_tools:
                    candidate_tools.append(cat_tools[0])
                    existing_cats.add(cat)
                    existing_tool_names.add(cat_tools[0].name)

        # Dynamic Intent-driven Tool Injections to guarantee critical domain tools are never starved
        q_lower = request.message.lower()
        intent_tool_map = {
            ("등록금", "고지서", "납부", "tuition"): ["action_portal_get_tuition"],
            ("장학금", "장학", "scholarship"): ["action_portal_get_scholarship"],
            ("과제", "이러닝", "lms", "마감", "assignment", "사이버강의", "싸강"): ["action_lms_get_courses", "action_lms_get_upcoming_assignments"],
            ("강의계획서", "실라버스", "수업계획", "syllabus"): ["api_getCourseOfferings", "api_getSyllabus", "action_portal_download_syllabus"],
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
            ("내 좌석", "좌석 예약", "열람실 좌석 예약", "도서관 좌석 예약", "좌석 상태", "내 열람실", "배정된 좌석", "좌석 확인", "좌석 연장", "자리 연장"): ["action_lib_get_my_seat", "action_lib_renew_seat"],
            ("starinu", "스타인유", "비교과", "마일리지", "유니포인트", "자율비교과", "핵심역량", "6c"): ["lookup_campus_sites", "campus_client_browse"],
        }
        for keywords, tool_aliases in intent_tool_map.items():
            if any(kw in q_lower for kw in keywords):
                is_front_priority = "starinu" in keywords or "외박" in keywords
                for tool_alias in reversed(tool_aliases) if is_front_priority else tool_aliases:
                    target_t = tool_registry.get_tool(tool_alias)
                    if target_t and target_t.name not in existing_tool_names:
                        if is_front_priority:
                            candidate_tools.insert(0, target_t)
                        else:
                            candidate_tools.append(target_t)
                        existing_tool_names.add(target_t.name)

        if (
            any(k in q_lower for k in ["강의계획서", "실라버스", "수업계획", "syllabus"])
            and any(k in q_lower for k in ["다운로드", "다운", "pdf", "저장", "다운받"])
        ):
            dl_tool = tool_registry.get_tool("action_portal_download_syllabus")
            if dl_tool:
                candidate_tools = [
                    t for t in candidate_tools
                    if t.name == dl_tool.name or (
                        t.category.upper() != "COURSE" and "syllabus" not in t.name.lower()
                    )
                ]
                candidate_tools.insert(0, dl_tool)
                existing_tool_names.add(dl_tool.name)

        if (
            any(k in q_lower for k in ["신청 메뉴", "사이트 메뉴", "페이지 메뉴", "starinu", "스타인유"])
            and not any(k in q_lower for k in ["학식", "식당", "밥", "식단", "조식", "중식", "석식", "아침", "점심", "저녁"])
        ):
            candidate_tools = [t for t in candidate_tools if t.category.upper() != "CAFETERIA"]

        client_ctx = request.client_context or {}
        is_app = bool(client_ctx.get("isApp", False))
        has_action_runner = bool(
            client_ctx.get("hasActionRunner")
            or client_ctx.get("hasExtension")
            or is_app
        )
        raw_token = (
            client_ctx.get("auth")
            or client_ctx.get("authorization")
            or client_ctx.get("accessToken")
            or client_ctx.get("access_token")
            or client_ctx.get("token")
            or client_ctx.get("jwt")
            or ""
        )
        clean_token = str(raw_token).replace("Bearer ", "").strip() if raw_token else ""

        if not is_app and not clean_token and has_action_runner:
            candidate_tools = [
                t for t in candidate_tools
                if isinstance(t, ClientActionTool) or t.category not in ("TIMETABLE", "TIMETABLE_GAP")
            ]
            if any(k in q_lower for k in ["시간표", "수강신청", "수업시간표", "첫 수업", "수업 시간", "공강"]):
                portal_tt_tool = tool_registry.get_tool("action_portal_get_student_timetable")
                if portal_tt_tool:
                    candidate_tools = [t for t in candidate_tools if t.name != portal_tt_tool.name]
                    candidate_tools.insert(0, portal_tt_tool)
                    existing_tool_names.add(portal_tt_tool.name)

        portal_meta = client_ctx.get("portal") if isinstance(client_ctx.get("portal"), dict) else {}
        logger.info(
            f"[AGENT_START] client={request.client} query='{request.message[:60]}' "
            f"auth={bool(clean_token)} portal_linked={portal_meta.get('linked')} "
            f"context_keys={list(client_ctx.keys())}"
        )
        logger.info(
            f"[TOOL_RETRIEVAL] candidates={[f'{t.name}({t.category})' for t in candidate_tools]}"
        )

        exec_context = {
            "auth": clean_token,
            "authorization": f"Bearer {clean_token}" if clean_token else "",
            "accessToken": clean_token,
            "client": request.client,
            "query": request.message,
        }


        # 2. Build initial conversation messages & OpenAI tool schemas
        openai_tools = [t.get_schema() for t in candidate_tools]

        orchestration_prompt = get_tool_orchestration_prompt(request.client)

        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": orchestration_prompt}
        ]

        if request.history:
            for h in request.history[-6:]:
                role = getattr(h, "role", None) or (h.get("role") if isinstance(h, dict) else "user")
                content = getattr(h, "content", None) or (h.get("content") if isinstance(h, dict) else "")
                if content:
                    clean_role = "assistant" if role == "assistant" else "user"
                    messages.append({"role": clean_role, "content": content})

        messages.append({"role": "user", "content": request.message})

        executed_categories = set()
        executed_tool_names = set()
        emitted_cards = set()
        emitted_actions = set()
        tool_summary_text = ""
        academic_data_dict = {}
        inuchat_rag_data = None
        dispatched_browse_meta: Optional[Dict[str, Any]] = None
        visited_browse_urls: List[str] = []
        executed_tool_signatures = set()
        successful_search_queries = set()
        failed_tool_categories: Dict[str, str] = {}
        empty_directory_queries: Set[str] = set()
        empty_tool_categories: Dict[str, str] = {}
        directory_found_results: bool = False

        # 3. Native Tool Calling ReAct Loop (Autonomous Multi-Hop with Streaming Thought)
        MAX_HOPS = 4
        from unittest.mock import Mock
        for hop in range(MAX_HOPS):
            response = None
            streamed_any_thought = False
            if isinstance(llm_client.chat_with_tools, Mock):
                try:
                    response = await llm_client.chat_with_tools(
                        messages=messages,
                        tools=openai_tools,
                        tool_choice="auto",
                        temperature=0.1,
                    )
                except Exception as ex:
                    logger.warning(f"Mocked tool calling failed: {ex}")
                    break
            else:
                try:
                    async for event_type, data in llm_client.stream_chat_with_tools(
                        messages=messages,
                        tools=openai_tools,
                        tool_choice="auto",
                        temperature=0.1,
                    ):
                        if event_type == "thinking_chunk" and data:
                            streamed_any_thought = True
                            yield AgentStreamEvent(
                                event_type="THINKING",
                                thinking=data,
                            )
                        elif event_type == "done":
                            response = data
                except Exception as ex:
                    logger.warning(f"LLM streaming tool calling step {hop + 1} failed: {ex}. Trying non-streaming fallback...")
                    try:
                        response = await llm_client.chat_with_tools(
                            messages=messages,
                            tools=openai_tools,
                            tool_choice="auto",
                            temperature=0.1,
                        )
                    except Exception as fb_ex:
                        logger.warning(f"Fallback also failed: {fb_ex}")
                        break

            if not response:
                break

            thought = response.get("thought") or ""
            content = response.get("content") or ""
            tool_calls = response.get("tool_calls") or []

            logger.info(
                f"[REACT_HOP_{hop + 1}] thought='{thought[:80]}...' "
                f"tool_calls={[tc.get('function', {}).get('name') for tc in tool_calls]}"
            )

            # If thought was not streamed token-by-token, yield it now
            if thought and not streamed_any_thought:
                yield AgentStreamEvent(
                    event_type="THINKING",
                    thinking=thought,
                )

            if not tool_calls:
                # Deterministic Multi-Hop 1: 지도교수 연락처 질의 시 학적 조회 후 api_directory 미실행 상태면 자동 연쇄 호출
                is_contact_query = any(kw in request.message for kw in ["연락처", "전화번호", "전화", "연구실", "번호", "이메일", "메일", "교수님", "교수", "담임교수", "지도교수", "과사", "사무실", "찾아줘"])
                advisor_name = academic_data_dict.get("advisor") or academic_data_dict.get("advisorProfessorName")
                if not advisor_name and request.client_context:
                    acad_disp = request.client_context.get("academicDisplay")
                    if isinstance(acad_disp, dict):
                        advisor_name = acad_disp.get("advisorProfessorName") or acad_disp.get("profNm")

                # Deterministic Multi-Hop 2: 강의계획서 질의 시 개설강좌 ID 확보 후 api_getSyllabus 미실행 상태면 자동 연쇄 호출
                # (단, PDF 다운로드/저장 요청은 ClientActionTool action_portal_download_syllabus로 처리하므로 제외)
                is_syllabus_dl = (
                    any(kw in request.message.lower() for kw in ["강의계획서", "실라버스", "수업계획", "syllabus"])
                    and any(kw in request.message.lower() for kw in ["다운로드", "다운", "pdf", "저장", "다운받"])
                )
                is_syllabus_query = (
                    not is_syllabus_dl
                    and any(kw in request.message for kw in ["강의계획서", "실라버스", "수업계획", "주차별", "평가비율", "평가 비율", "수업 계획", "교재"])
                )
                target_cid = academic_data_dict.get("courseOfferingId")

                if is_contact_query and advisor_name and "DIRECTORY" not in executed_categories and "api_directory" not in executed_tool_names:
                    logger.info(f"Deterministic Multi-Hop: Chaining to api_directory for advisor '{advisor_name}'")
                    dir_tool = tool_registry.get_tool("api_directory")
                    if dir_tool:
                        yield AgentStreamEvent(
                            event_type="THINKING",
                            thinking=f"학적 정보에서 확인된 지도교수({advisor_name} 교수님)의 연락처 및 연구실 정보를 확인하기 위해 교내 전화번호부(api_directory)를 조회합니다.",
                        )
                        from uuid import uuid4
                        tool_calls = [{
                            "id": f"call_auto_dir_{uuid4().hex[:6]}",
                            "type": "function",
                            "function": {
                                "name": "api_directory",
                                "arguments": {"query": advisor_name},
                            }
                        }]
                elif is_syllabus_query and target_cid and "api_getSyllabus" not in executed_tool_names:
                    s_tool = tool_registry.get_tool("api_getSyllabus")
                    if s_tool:
                        logger.info(f"Deterministic Multi-Hop: Chaining to api_getSyllabus for courseOfferingId '{target_cid}'")
                        yield AgentStreamEvent(
                            event_type="THINKING",
                            thinking=f"개설 강의 정보에서 확인된 교과목(강좌 ID: {target_cid})의 상세 강의계획서(평가 비율, 주차별 계획)를 조회하기 위해 {s_tool.name}을 호출합니다.",
                        )
                        from uuid import uuid4
                        tool_calls = [{
                            "id": f"call_auto_syllabus_{uuid4().hex[:6]}",
                            "type": "function",
                            "function": {
                                "name": s_tool.name,
                                "arguments": {"courseOfferingId": int(target_cid)},
                            }
                        }]
                elif any(kw in request.message for kw in ["개설과목", "개설 과목", "개설강의", "수업 뭐", "강의 뭐", "열렸어", "열려", "과목 목록"]) and "api_getCourseOfferings" not in executed_tool_names:
                    course_tool = tool_registry.get_tool("api_getCourseOfferings") or tool_registry.get_tool("api_course_offerings")
                    if course_tool:
                        from app.tools.coercer import KOREAN_DEPARTMENTS
                        dept_candidate = None
                        for canon, aliases in KOREAN_DEPARTMENTS.items():
                            if any(a in request.message for a in [canon] + aliases):
                                dept_candidate = canon
                                break
                        args_to_chain = {}
                        if dept_candidate:
                            args_to_chain["deptName"] = dept_candidate
                        
                        prof_m = re.search(r"([가-힣]{2,4})\s*(?:교수님|교수|선생님)", request.message)
                        if prof_m:
                            args_to_chain["keyword"] = prof_m.group(1)
                        else:
                            from app.tools.coercer import COMMON_COURSE_ALIASES
                            for alias, canon_title in COMMON_COURSE_ALIASES.items():
                                if alias in request.message:
                                    args_to_chain["keyword"] = canon_title
                                    break
                        logger.info(f"Deterministic Multi-Hop: Chaining to {course_tool.name} for course offerings query with args={args_to_chain}")
                        yield AgentStreamEvent(
                            event_type="THINKING",
                            thinking=f"사용자가 문의한 개설 과목/수업 목록을 조회하기 위해 {course_tool.name}을 호출합니다.",
                        )
                        from uuid import uuid4
                        tool_calls = [{
                            "id": f"call_auto_course_{uuid4().hex[:6]}",
                            "type": "function",
                            "function": {
                                "name": course_tool.name,
                                "arguments": args_to_chain,
                            }
                        }]
                elif "SEARCH" in failed_tool_categories and "NOTICE" not in executed_categories and "api_notice" not in executed_tool_names:
                    search_query = failed_tool_categories.get("SEARCH") or request.message
                    logger.info(f"Deterministic Multi-Hop: Chaining from failed SEARCH to api_notice for query '{search_query}'")
                    notice_tool = tool_registry.get_tool("api_notice") or tool_registry.get_tool("notice") or tool_registry.get_tool("action_portal_search_notices")
                    if notice_tool:
                        clean_q = AgentRouter._clean_entity_query(search_query) or search_query
                        yield AgentStreamEvent(
                            event_type="THINKING",
                            thinking=f"통합 검색 서버 응답 지연으로 인해, 학교 공지사항 검색({notice_tool.name})을 통해 '{clean_q}' 관련 정보를 대체 조회합니다.",
                        )
                        from uuid import uuid4
                        tool_calls = [{
                            "id": f"call_auto_notice_{uuid4().hex[:6]}",
                            "type": "function",
                            "function": {
                                "name": notice_tool.name,
                                "arguments": {"query": clean_q},
                            }
                        }]
                    else:
                        break
                elif ("DIRECTORY" in executed_categories or "api_directory" in executed_tool_names or any("directory" in n.lower() or "contact" in n.lower() for n in executed_tool_names)) and (empty_directory_queries or "DIRECTORY" in failed_tool_categories) and "SEARCH" not in executed_categories:
                    search_tools = tool_registry.get_tools_by_category("SEARCH")
                    search_tool = search_tools[0] if search_tools else (
                        tool_registry.get_tool("api_unifiedSearch") or tool_registry.get_tool("api_unified_search") or tool_registry.get_tool("unifiedSearch") or tool_registry.get_tool("unified_search")
                    )
                    if search_tool:
                        fallback_q = (list(empty_directory_queries)[0] if empty_directory_queries else None) or failed_tool_categories.get("DIRECTORY") or request.message
                        clean_q = AgentRouter._clean_entity_query(fallback_q) or fallback_q
                        logger.info(f"Deterministic Multi-Hop: Chaining from empty/failed DIRECTORY to {search_tool.name} for query '{clean_q}'")
                        yield AgentStreamEvent(
                            event_type="THINKING",
                            thinking=f"교내 전화번호부에서 '{clean_q}' 관련 연락처가 확인되지 않거나 조회에 실패하여, 인천대학교 전 도메인 고도화 통합 검색({search_tool.name})을 통해 학교 공식 웹페이지 및 부서 안내에서 연락처와 위치를 추가 탐색합니다.",
                        )
                        from uuid import uuid4
                        tool_calls = [{
                            "id": f"call_auto_search_{uuid4().hex[:6]}",
                            "type": "function",
                            "function": {
                                "name": search_tool.name,
                                "arguments": {"q": clean_q, "query": clean_q},
                            }
                        }]
                    else:
                        break
                elif any(cat in failed_tool_categories or cat in empty_tool_categories for cat in ["COURSE", "NOTICE", "SCHEDULE", "CLUB", "LOST_PROPERTY", "TIMETABLE_GAP", "INTIP"]) and "SEARCH" not in executed_categories:
                    search_tools = tool_registry.get_tools_by_category("SEARCH")
                    search_tool = search_tools[0] if search_tools else (
                        tool_registry.get_tool("api_unified_search") or tool_registry.get_tool("unifiedSearch") or tool_registry.get_tool("unified_search")
                    )
                    if search_tool:
                        hit_cat = next(cat for cat in ["COURSE", "NOTICE", "SCHEDULE", "CLUB", "LOST_PROPERTY", "TIMETABLE_GAP", "INTIP"] if cat in failed_tool_categories or cat in empty_tool_categories)
                        fallback_q = failed_tool_categories.get(hit_cat) or empty_tool_categories.get(hit_cat) or request.message
                        clean_q = AgentRouter._clean_entity_query(fallback_q) or fallback_q
                        logger.info(f"Deterministic Multi-Hop: Chaining from empty/failed {hit_cat} to {search_tool.name} for query '{clean_q}'")
                        if hit_cat == "COURSE":
                            thinking_msg = f"개설 강의 직접 조회에 실패하거나 결과가 없어, 인천대학교 전 도메인 고도화 통합 검색({search_tool.name})을 통해 '{clean_q}' 관련 개설 강의 및 수업 정보를 대체 탐색합니다."
                            search_args = {"q": clean_q, "query": clean_q, "tab": "COURSE"}
                        else:
                            thinking_msg = f"해당 분야({hit_cat})에서 결과를 찾지 못해, 인천대학교 전 도메인 고도화 통합 검색({search_tool.name})을 통해 '{clean_q}' 관련 정보를 추가 탐색합니다."
                            search_args = {"q": clean_q, "query": clean_q}

                        yield AgentStreamEvent(
                            event_type="THINKING",
                            thinking=thinking_msg,
                        )
                        from uuid import uuid4
                        tool_calls = [{
                            "id": f"call_auto_search_{uuid4().hex[:6]}",
                            "type": "function",
                            "function": {
                                "name": search_tool.name,
                                "arguments": search_args,
                            }
                        }]
                    else:
                        break
                else:
                    # Deterministic Multi-Hop: Multi-Intent Intent Recovery
                    # If the user asked a composite query with multiple distinct domains (e.g. Timetable + Bus, Cafeteria + Weather)
                    # and one domain has not been executed yet, chain to it instead of prematurely quitting!
                    is_bus_query = any(kw in request.message for kw in ["버스", "인천대입구", "정류장", "노선", "순환", "배차", "도착"])
                    is_site_menu_query = (
                        any(kw in request.message.lower() for kw in ["신청 메뉴", "사이트 메뉴", "페이지 메뉴", "starinu", "스타인유"])
                        and not any(kw in request.message for kw in ["학식", "식단", "밥", "식당", "조식", "중식", "석식", "아침", "점심", "저녁"])
                    )
                    is_caf_query = not is_site_menu_query and (
                        any(kw in request.message for kw in ["학식", "식단", "메뉴", "밥", "식당", "조식", "중식", "석식"]) or (
                            any(kw in request.message for kw in ["점심", "저녁", "아침"]) and any(kw in request.message for kw in ["먹", "나와", "뭐 나와", "식사"])
                        )
                    )
                    is_weather_query = any(kw in request.message for kw in ["날씨", "미세먼지", "기온", "온도", "비 와", "우산"])

                    if is_bus_query and "BUS" not in executed_categories and not any("bus" in n.lower() for n in executed_tool_names):
                        bus_tools = tool_registry.get_tools_by_category("BUS")
                        bus_tool = next((t for t in bus_tools if "arrival" in t.name.lower()), bus_tools[0] if bus_tools else None)
                        if not bus_tool:
                            bus_tool = tool_registry.get_tool("api_getBusArrivals") or tool_registry.get_tool("getBusArrivals")
                        if bus_tool:
                            from app.orchestrator.router import DynamicBusMatcher
                            bstop_id, stop_name, tab_name, valid_routes = await DynamicBusMatcher.resolve_stop_and_routes(request.message)
                            resolved_stop = stop_name or "인천대입구역 방면"
                            logger.info(f"Deterministic Multi-Hop: Chaining to {bus_tool.name} for unfulfilled bus intent (stop: {resolved_stop})")
                            yield AgentStreamEvent(
                                event_type="THINKING",
                                thinking=f"사용자의 복합 질문에 포함된 {resolved_stop} 버스 실시간 도착 정보를 확인하기 위해 {bus_tool.name}을 호출합니다.",
                            )
                            from uuid import uuid4
                            tool_calls = [{
                                "id": f"call_auto_bus_{uuid4().hex[:6]}",
                                "type": "function",
                                "function": {
                                    "name": bus_tool.name,
                                    "arguments": {"bstopId": bstop_id or "164000395"},
                                }
                            }]
                    elif is_caf_query and "CAFETERIA" not in executed_categories and not any("cafeteria" in n.lower() for n in executed_tool_names):
                        caf_tools = tool_registry.get_tools_by_category("CAFETERIA")
                        caf_tool = caf_tools[0] if caf_tools else (tool_registry.get_tool("api_getCafeteriaMenu") or tool_registry.get_tool("getCafeteriaMenu"))
                        if caf_tool:
                            logger.info(f"Deterministic Multi-Hop: Chaining to {caf_tool.name} for unfulfilled cafeteria intent")
                            yield AgentStreamEvent(
                                event_type="THINKING",
                                thinking=f"사용자의 복합 질문에 포함된 학식 식단 정보를 확인하기 위해 {caf_tool.name}을 호출합니다.",
                            )
                            from uuid import uuid4
                            tool_calls = [{
                                "id": f"call_auto_caf_{uuid4().hex[:6]}",
                                "type": "function",
                                "function": {
                                    "name": caf_tool.name,
                                    "arguments": {"cafeteria": "학생식당"},
                                }
                            }]
                    elif is_weather_query and "WEATHER" not in executed_categories and not any("weather" in n.lower() for n in executed_tool_names):
                        w_tools = tool_registry.get_tools_by_category("WEATHER")
                        w_tool = w_tools[0] if w_tools else tool_registry.get_tool("api_getWeather")
                        if w_tool:
                            logger.info(f"Deterministic Multi-Hop: Chaining to {w_tool.name} for unfulfilled weather intent")
                            yield AgentStreamEvent(
                                event_type="THINKING",
                                thinking=f"사용자의 복합 질문에 포함된 캠퍼스 날씨 정보를 확인하기 위해 {w_tool.name}을 호출합니다.",
                            )
                            from uuid import uuid4
                            tool_calls = [{
                                "id": f"call_auto_weather_{uuid4().hex[:6]}",
                                "type": "function",
                                "function": {
                                    "name": w_tool.name,
                                    "arguments": {},
                                }
                            }]
                    elif (
                        has_action_runner
                        and any(kw in q_lower for kw in ["starinu", "스타인유", "비교과", "마일리지", "유니포인트", "자율비교과", "핵심역량", "6c"])
                        and "campus_client_browse" not in executed_tool_names
                        and "CAMPUS_BROWSE" not in executed_categories
                    ):
                        browse_tool = tool_registry.get_tool("campus_client_browse")
                        if browse_tool:
                            logger.info("Deterministic Multi-Hop: Chaining to campus_client_browse for STARinU/extracurricular intent")
                            yield AgentStreamEvent(
                                event_type="THINKING",
                                thinking="일반 공지 검색만으로는 STARinU 실시간 모집 목록과 개인 정보를 확인할 수 없어, 단말기 백그라운드 브라우저로 STARinU 사이트를 직접 탐색합니다.",
                            )
                            from uuid import uuid4
                            tool_calls = [{
                                "id": f"call_auto_starinu_{uuid4().hex[:6]}",
                                "type": "function",
                                "function": {
                                    "name": browse_tool.name,
                                    "arguments": {
                                        "url": "https://starinu.inu.ac.kr/index.do?paramStart=paramStart",
                                        "goal": request.message,
                                    },
                                }
                            }]
                    else:
                        # No more tools needed, proceed to final response
                        break


            # Deduplication & Loop Prevention Guardrail:
            # 1. Check if all proposed tool calls in this hop are identical repeats of already executed calls
            all_repeated = True
            for tc in tool_calls:
                fn = tc.get("function", {})
                fn_name = fn.get("name", "")
                fn_args = fn.get("arguments", {})
                sig = f"{fn_name}:{json.dumps(fn_args, sort_keys=True)}"
                if sig not in executed_tool_signatures:
                    all_repeated = False
                    break

            if all_repeated:
                logger.info(f"ReAct Loop break: All tool calls in hop {hop + 1} were identical repeats. Proceeding to synthesis.")
                break

            # 2. Filter out redundant search calls if a search has already succeeded with results
            filtered_calls = []
            for tc in tool_calls:
                fn = tc.get("function", {})
                fn_name = fn.get("name", "")
                fn_args = fn.get("arguments", {})
                sig = f"{fn_name}:{json.dumps(fn_args, sort_keys=True)}"
                target_tool_check = tool_registry.get_tool(fn_name)
                is_search = target_tool_check and (target_tool_check.category == "SEARCH" or "unifiedsearch" in target_tool_check.name.lower())
                q_arg = fn_args.get("q", "")
                if is_search and q_arg in successful_search_queries:
                    logger.info(f"Skipping redundant search call for already satisfied query '{q_arg}'")
                    continue
                filtered_calls.append(tc)
                executed_tool_signatures.add(sig)

            if not filtered_calls:
                logger.info("ReAct Loop break: No new non-redundant tool calls remaining. Proceeding to synthesis.")
                break

            tool_calls = filtered_calls

            # Fast-Path: Pure INU_AI_KNOWLEDGE single call -> skip blocking execute() and stream immediately
            if len(tool_calls) == 1:
                single_fn = tool_calls[0].get("function", {}).get("name", "")
                single_fn_lower = single_fn.lower().replace("-", "_")
                single_tool = tool_registry.get_tool(single_fn)
                is_single_inuchat = (
                    (single_tool is not None and single_tool.category.upper() == "INU_AI_KNOWLEDGE")
                    or any(k in single_fn_lower for k in ["inuchat", "knowledge", "regulation"])
                )
                other_campus_set = {
                    "BUS", "CAFETERIA", "TIMETABLE", "WEATHER", "LIBRARY", "DIRECTORY", "CAMPUS_WATCH",
                    "REMINDER", "DAILY_BRIEF", "KEYWORD", "SETTINGS"
                }
                has_composite_campus_kw = any(
                    kw in request.message
                    for kw in ["학식", "식단", "버스", "시간표", "날씨", "열람실", "좌석"]
                )
                if (
                    is_single_inuchat
                    and not executed_categories.intersection(other_campus_set)
                    and not has_composite_campus_kw
                ):
                    executed_categories.add("INU_AI_KNOWLEDGE")
                    logger.info(
                        "Fast-path: Pure INU_AI_KNOWLEDGE selected. Skipping execute() and streaming directly via stream_execute()."
                    )
                    break

            # Append assistant's tool-calling message to history
            raw_msg = response.get("raw_message") or {
                "role": "assistant",
                "content": content,
                "tool_calls": tool_calls,
            }
            messages.append(raw_msg)

            # Execute all requested tool calls in this hop
            for tc in tool_calls:
                tc_id = tc.get("id")
                fn = tc.get("function", {})
                fn_name = fn.get("name", "")
                fn_args = fn.get("arguments", {})

                # Match tool from registry (Direct, Case-Insensitive, Category, or Alias)
                target_tool = tool_registry.get_tool(fn_name)
                # Redirect server-side syllabus/course tool calls to ClientActionTool when syllabus PDF download is requested
                _dl_q = request.message.lower()
                if (
                    target_tool
                    and not isinstance(target_tool, ClientActionTool)
                    and (target_tool.category.upper() == "COURSE" or "syllabus" in target_tool.name.lower())
                    and any(k in _dl_q for k in ["강의계획서", "실라버스", "수업계획", "syllabus"])
                    and any(k in _dl_q for k in ["다운로드", "다운", "pdf", "저장", "다운받"])
                ):
                    _client_ctx_dl = request.client_context or {}
                    if _client_ctx_dl.get("hasActionRunner") or _client_ctx_dl.get("hasExtension") or _client_ctx_dl.get("isApp"):
                        _dl_override = tool_registry.get_tool("action_portal_download_syllabus")
                        if _dl_override:
                            logger.info(f"[SYLLABUS_DL_REDIRECT] {target_tool.name} -> {_dl_override.name}")
                            target_tool = _dl_override
                if not target_tool:
                    fn_lower = fn_name.lower().replace("-", "_")
                    for t in tool_registry.list_tools():
                        t_name_lower = t.name.lower()
                        t_cat_lower = t.category.lower()
                        if t_name_lower == fn_lower or t_cat_lower == fn_lower:
                            target_tool = t
                            break
                        # Domain alias matching
                        if "cafeteria" in fn_lower or "menu" in fn_lower:
                            if "menu" in t_name_lower or t_cat_lower == "cafeteria":
                                target_tool = t
                                break
                        elif "library" in fn_lower or "seat" in fn_lower or "reading" in fn_lower:
                            if t_name_lower == "library_reading_rooms_status":
                                target_tool = t
                                break
                        elif "academic" in fn_lower or "schreg" in fn_lower or "portal" in fn_lower:
                            if "portal_get_academic" in t_name_lower:
                                target_tool = t
                                break
                        elif "contact" in fn_lower or "directory" in fn_lower:
                            if "searchdirectory" in t_name_lower or "searchcontacts" in t_name_lower or "directory" in t_name_lower:
                                target_tool = t
                                break
                        elif "knowledge" in fn_lower or "inuchat" in fn_lower or "regulation" in fn_lower:
                            if "knowledge" in t_name_lower or t_cat_lower == "inu_ai_knowledge":
                                target_tool = t
                                break

                if not target_tool:
                    logger.warning(f"Tool {fn_name} not found in registry")
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "name": fn_name,
                        "content": json.dumps({"error": f"Tool {fn_name} not found"}, ensure_ascii=False),
                    })
                    continue

                tool_obs = ""
                last_tool_raw = None
                async for res_tuple in self._execute_tool(
                    tool=target_tool,
                    tool_args=fn_args,
                    request=request,
                    exec_context=exec_context,
                    emitted_cards=emitted_cards,
                    emitted_actions=emitted_actions,
                    academic_context=academic_data_dict,
                ):
                    event = res_tuple[0]
                    summary = res_tuple[1]
                    ac_data = res_tuple[2]
                    rag_data = res_tuple[3]
                    raw_data = res_tuple[4] if len(res_tuple) > 4 else None

                    if event:
                        yield event
                        if getattr(event, "event_type", None) == "STATUS":
                            st_state = getattr(event, "status_state", None)
                            if st_state == "failed":
                                q_val = fn_args.get("query") or fn_args.get("q") or request.message
                                failed_tool_categories[target_tool.category.upper()] = str(q_val)
                                if target_tool.category.upper() == "DIRECTORY":
                                    empty_directory_queries.add(str(q_val))
                            elif st_state == "empty":
                                q_val = fn_args.get("query") or fn_args.get("q") or request.message
                                empty_tool_categories[target_tool.category.upper()] = str(q_val)
                                if target_tool.category.upper() == "DIRECTORY":
                                    empty_directory_queries.add(str(q_val))
                            elif st_state == "completed" and target_tool.category.upper() == "DIRECTORY":
                                directory_found_results = True
                    if summary:
                        tool_summary_text += summary
                        tool_obs += summary
                    if ac_data:
                        academic_data_dict.update(ac_data)
                    if rag_data:
                        inuchat_rag_data = rag_data
                    if raw_data:
                        last_tool_raw = raw_data
                        if isinstance(raw_data, dict) and raw_data.get("_browse_action_dispatched"):
                            dispatched_browse_meta = raw_data
                            if raw_data.get("url"):
                                visited_browse_urls.append(str(raw_data["url"]))

                executed_categories.add(target_tool.category.upper())
                executed_tool_names.add(target_tool.name)

                if (target_tool.category == "SEARCH" or "unifiedsearch" in target_tool.name.lower()) and "총 0건" not in tool_obs:
                    q_val = fn_args.get("q", "")
                    if q_val:
                        successful_search_queries.add(q_val)

                # Autonomous Parallel Deep Drill-Down Engine
                if (
                    target_tool.category in ["SEARCH", "NOTICE", "COURSE"]
                    or "search" in target_tool.name.lower()
                    or "notice" in target_tool.name.lower()
                ) and DrillDownEvaluator.should_drill_down(request.message, target_tool.name, hop):
                    raw_to_eval = last_tool_raw if last_tool_raw is not None else {}
                    top_candidates = DrillDownEvaluator.extract_top_candidates(
                        tool_name=target_tool.name,
                        tool_category=target_tool.category,
                        raw_data=raw_to_eval,
                        max_k=3,
                    )
                    if top_candidates:
                        logger.info(f"[DRILL_DOWN] Triggering parallel deep drill-down for {len(top_candidates)} candidates: {top_candidates}")
                        candidate_titles = ", ".join(t[2] for t in top_candidates[:2])
                        yield AgentStreamEvent(
                            event_type="THINKING",
                            thinking=f"검색 결과에서 확인된 주요 항목({candidate_titles} 등 {len(top_candidates)}건)의 세부 본문 및 신청 기준을 심층 확인하기 위해 세부 정보를 병렬 조회합니다.",
                        )
                        detail_docs = await DrillDownEvaluator.fetch_details_in_parallel(top_candidates, exec_context)
                        if detail_docs:
                            drill_summary = DrillDownEvaluator.format_drill_down_summary(detail_docs)
                            tool_summary_text += drill_summary
                            tool_obs += drill_summary

                if not tool_obs:
                    tool_obs = json.dumps(
                        academic_data_dict if target_tool.category == "PORTAL" else {"status": "success"},
                        ensure_ascii=False
                    )

                messages.append({
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "name": fn_name,
                    "content": tool_obs,
                })

            # If a contact query has now executed api_directory / DIRECTORY and actually found results, multi-hop info is gathered.
            is_contact_query = any(kw in request.message for kw in ["연락처", "전화번호", "전화", "연구실", "번호", "이메일", "메일", "교수님", "교수", "담임교수", "지도교수", "과사", "사무실", "찾아줘"])
            if is_contact_query and directory_found_results:
                logger.info("Multi-hop contact lookup successfully found results in Directory. Proceeding directly to synthesis.")
                break

            # On-demand P2P Action이 발송되었으면 추가 ReAct hop을 돌지 않고 즉시 클라이언트 콜백 대기로 전환
            if dispatched_browse_meta and dispatched_browse_meta.get("session_id") and dispatched_browse_meta.get("action_id"):
                safe_ctx = {
                    k: v
                    for k, v in (request.client_context or {}).items()
                    if k not in ("auth", "authorization", "accessToken", "access_token", "token", "jwt")
                }
                await action_session_store.save(
                    session_id=str(dispatched_browse_meta["session_id"]),
                    action_id=str(dispatched_browse_meta["action_id"]),
                    state={
                        "original_message": request.message,
                        "messages": messages,
                        "hop": hop + 1,
                        "visited_urls": visited_browse_urls,
                        "tool_summary_text": tool_summary_text,
                        "client": request.client,
                        "client_context": safe_ctx,
                    },
                )
                logger.info(
                    f"[BROWSE_SUSPENDED] Saved state for session={dispatched_browse_meta['session_id']} "
                    f"action={dispatched_browse_meta['action_id']} hop={hop + 1}"
                )
                break

            if has_action_runner and any(c != "TIMETABLE" for c in emitted_actions):
                logger.info(f"P2P action(s) {list(emitted_actions)} dispatched. Breaking ReAct loop to await client callback.")
                break

        # 4. Response Streaming Strategy
        # Case 1: Pure Academic Regulation / Graduation query -> INUChat Direct Pass-through
        other_campus_domains = {
            "BUS", "CAFETERIA", "TIMETABLE", "WEATHER", "LIBRARY", "DIRECTORY", "CAMPUS_WATCH",
            "REMINDER", "DAILY_BRIEF", "KEYWORD", "SETTINGS"
        }
        has_other_campus_tools = bool(executed_categories.intersection(other_campus_domains))
        has_inuchat = "INU_AI_KNOWLEDGE" in executed_categories or inuchat_rag_data is not None

        if has_inuchat and not has_other_campus_tools:
            logger.info("Executing INUChat Direct Pass-through (Pure Academic/Regulation query)")
            yield AgentStreamEvent(
                event_type="THINKING",
                thinking="인천대학교 공식 학칙 및 졸업 규정 지식베이스의 정확한 내용을 전달합니다.",
            )

            cached_answer = (
                str(inuchat_rag_data.get("rag_answer") or "").strip()
                if isinstance(inuchat_rag_data, dict)
                else ""
            )
            if cached_answer:
                yield AgentStreamEvent(event_type="TOKEN", content=cached_answer)
                cached_citations = (
                    inuchat_rag_data.get("citations") or []
                    if isinstance(inuchat_rag_data, dict)
                    else []
                )
                if cached_citations and "INU_AI_KNOWLEDGE" not in emitted_cards:
                    card = CardSynthesizer.synthesize_for_domain(
                        domain="INU_AI_KNOWLEDGE",
                        data={"citations": cached_citations, "rag_answer": cached_answer},
                        query=request.message,
                    )
                    if card:
                        yield AgentStreamEvent(event_type="CARD", card=card)
                        emitted_cards.add("INU_AI_KNOWLEDGE")
                yield AgentStreamEvent(event_type="DONE")
                return

            # Build enriched question with anonymized academic context (Strict Zero-PII)
            clean_message = sanitize_text(request.message)
            inu_question = clean_message
            if academic_data_dict:
                ac_parts = []
                if academic_data_dict.get("entryYear"):
                    ac_parts.append(f"입학연도={academic_data_dict['entryYear']}학번")
                if academic_data_dict.get("departmentName"):
                    ac_parts.append(f"학과={academic_data_dict['departmentName']}")
                if academic_data_dict.get("enrollmentStatus"):
                    ac_parts.append(f"학적상태={academic_data_dict['enrollmentStatus']}")
                if academic_data_dict.get("acquiredCredits"):
                    ac_parts.append(f"취득학점={academic_data_dict['acquiredCredits']}학점")
                if academic_data_dict.get("gradeAverage"):
                    ac_parts.append(f"평점평균={academic_data_dict['gradeAverage']}")

                if ac_parts:
                    inu_question = f"{clean_message}\n\n[비식별 학적 참고정보: {', '.join(ac_parts)}]"

            # Find inuchat tool
            inuchat_tool = None
            for t in tool_registry.list_tools():
                if t.category.upper() == "INU_AI_KNOWLEDGE":
                    inuchat_tool = t
                    break

            tokens_emitted = 0
            if inuchat_tool and hasattr(inuchat_tool, "stream_execute"):
                yield AgentStreamEvent(
                    event_type="STATUS",
                    status_id="tool_inuchat",
                    status_title="인천대학교 학칙·규정 지식베이스 검색 중...",
                    status_category="INU_AI_KNOWLEDGE",
                    status_state="running",
                )
                async for token, is_done, full_acc, citations in inuchat_tool.stream_execute(
                    {"question": inu_question},
                    context={"history": request.history, "session_id": request.session_id},
                ):
                    if token:
                        tokens_emitted += 1
                        yield AgentStreamEvent(event_type="TOKEN", content=token)
                    if is_done:
                        yield AgentStreamEvent(
                            event_type="STATUS",
                            status_id="tool_inuchat",
                            status_title="인천대학교 학칙·규정 지식베이스 확인 완료",
                            status_category="INU_AI_KNOWLEDGE",
                            status_state="completed",
                        )
                        if citations and "INU_AI_KNOWLEDGE" not in emitted_cards:
                            card = CardSynthesizer.synthesize_for_domain(
                                domain="INU_AI_KNOWLEDGE",
                                data={"citations": citations, "rag_answer": full_acc},
                                query=request.message,
                            )
                            if card:
                                yield AgentStreamEvent(event_type="CARD", card=card)
                                emitted_cards.add("INU_AI_KNOWLEDGE")

                if tokens_emitted == 0:
                    yield AgentStreamEvent(
                        event_type="TOKEN",
                        content="인천대학교 공식 학사 규정 지식베이스 조회를 완료하였습니다.",
                    )

                yield AgentStreamEvent(event_type="DONE")
                return

        # Case 2: On-Demand P2P Action Dispatched -> Complete first stream and await Client Callback (Native App only)
        # Note: TIMETABLE is excluded from pausing the stream so that fallback card + alternative guidance text is immediately synthesized!
        action_wait_cats = [c for c in emitted_actions if c != "TIMETABLE"]
        if has_action_runner and action_wait_cats:
            first_action_cat = action_wait_cats[0]
            logger.info(
                f"[WAITING_FOR_ACTION_CALLBACK] query='{request.message[:40]}' "
                f"actions={action_wait_cats}. Pausing stream for client callback."
            )
            yield AgentStreamEvent(
                event_type="STATUS",
                status_id="p2p_action_waiting",
                status_title="단말기 보안 영역에서 학교 공식 시스템 데이터를 안전하게 확인 중입니다...",
                status_category=first_action_cat,
                status_state="running",
            )
            # Zero-Silence Guarantee: Always stream informative guidance tokens so the chat UI never stays blank while awaiting callback
            yield AgentStreamEvent(
                event_type="TOKEN",
                content="🔒 단말기 보안 영역(P2P)에서 학교 공식 시스템과 안전하게 통신하여 최신 학적 데이터를 확인하고 있습니다. 잠시만 기다려 주세요...",
            )
            yield AgentStreamEvent(event_type="DONE")
            return

        # Case 3: Composite Query or General Campus Tools -> Synthesis LLM
        additional_guideline = ""
        if has_inuchat:
            additional_guideline = (
                "\n\n[INUChat 학사 규정 답변 우선 및 온전한 보존 지침]:\n"
                "학사 규정, 졸업 요건, 학칙에 관한 내용은 [인천대학교 공식 학칙/규정 지식베이스]의 내용을 주 축(Core Grounding)으로 삼아 "
                "절대로 임의 축소하거나 왜곡하지 말고 최대한 원문 내용을 사용자에게 손상 없이 전달하세요. "
                "함께 조회된 다른 도구(학식, 버스 등)의 추가적인 팩트는 자연스럽게 곁들여서 하나의 친절하고 완성된 답변으로 작성하세요."
            )

        final_system_prompt = get_system_prompt_for_client(
            request.client, tool_summary=tool_summary_text, is_app=is_app
        ) + additional_guideline

        synthesis_messages = [
            {"role": "system", "content": final_system_prompt}
        ]

        if request.history:
            for h in request.history[-6:]:
                role = getattr(h, "role", None) or (h.get("role") if isinstance(h, dict) else "user")
                content = getattr(h, "content", None) or (h.get("content") if isinstance(h, dict) else "")
                if content:
                    clean_role = "assistant" if role == "assistant" else "user"
                    synthesis_messages.append({"role": clean_role, "content": content})

        synthesis_messages.append({"role": "user", "content": request.message})

        logger.info(
            f"[GROUNDING_STATUS] query='{request.message[:40]}' "
            f"executed_tools={list(executed_tool_names)} "
            f"categories={list(executed_categories)} "
            f"has_grounding={bool(tool_summary_text.strip())} "
            f"summary_len={len(tool_summary_text)}"
        )

        try:
            logger.info(
                f"Starting synthesis stream for '{request.message[:30]}...' (Categories: {executed_categories})"
            )

            tokens_emitted = 0
            async for token in llm_client.stream_chat(messages=synthesis_messages):
                tokens_emitted += 1
                yield AgentStreamEvent(event_type="TOKEN", content=token)

            if tokens_emitted == 0:
                fallback_msg = "조회된 정보를 확인하였으나 세부 안내 문장을 생성하지 못했습니다. 질문을 다시 한번 입력해 주세요."
                yield AgentStreamEvent(event_type="TOKEN", content=fallback_msg)

            # Debug metadata event for troubleshooting and diagnostic trace
            if client_ctx.get("debug") or client_ctx.get("show_debug"):
                from app.orchestrator.prompts import get_current_semester
                yield AgentStreamEvent(
                    event_type="DEBUG",
                    debug={
                        "query": request.message,
                        "client": request.client,
                        "semester": get_current_semester(datetime.now()),
                        "candidate_tools": [t.name for t in candidate_tools],
                        "executed_tools": list(executed_tool_names),
                        "executed_categories": list(executed_categories),
                        "dispatched_actions": list(emitted_actions),
                        "emitted_cards": list(emitted_cards),
                        "grounding_data_length": len(tool_summary_text),
                        "has_grounded_data": bool(tool_summary_text.strip()),
                    }
                )

            # Optional inline debug footer in response text if requested
            if client_ctx.get("show_debug_footer"):
                debug_footer = (
                    f"\n\n---\n`[DEBUG TRACE]`\n"
                    f"- **도구 후보군**: {', '.join(t.name for t in candidate_tools)}\n"
                    f"- **실행된 도구**: {', '.join(executed_tool_names) or '없음'}\n"
                    f"- **조회 데이터 수신**: {'성공 (데이터 있음)' if tool_summary_text.strip() else '없음 (0건 또는 미조회)'}\n"
                )
                yield AgentStreamEvent(event_type="TOKEN", content=debug_footer)

            yield AgentStreamEvent(event_type="DONE")
        except Exception as e:
            logger.error(f"[AGENT_ERROR] Error in orchestrator stream: {e}", exc_info=True)
            yield AgentStreamEvent(event_type="ERROR", error=str(e))

    async def _prepare_client_action_instruction(
        self,
        action_tool: ClientActionTool,
        tool_args: Optional[Dict[str, Any]],
        request: ChatRequest,
        exec_context: Dict[str, Any],
    ):
        """
        Build a ClientActionInstruction and resolve missing syllabus subjectCode via course offerings when needed.
        Returns (instruction, unresolved_notice).
        """
        resolved_args = dict(tool_args or {})
        resolved_course_title = ""

        if action_tool.name == "action_portal_download_syllabus" and not str(resolved_args.get("subjectCode") or "").strip():
            kw = str(
                resolved_args.get("keyword")
                or resolved_args.get("courseName")
                or request.message
                or ""
            )
            for noise in [
                "강의계획서", "실라버스", "수업계획서", "수업계획", "syllabus",
                "다운로드", "다운받아줘", "다운받", "다운", "pdf", "PDF",
                "파일로", "파일", "저장해줘", "저장", "가능해?", "가능해",
                "해줘", "로줘", "줘", "부탁해", "부탁", "알려줘", "보여줘",
            ]:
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
                return None, notice

        client_inst = await action_tool.execute(resolved_args, exec_context)
        if resolved_course_title and getattr(client_inst, "download_metadata", None) is not None:
            safe_title = re.sub(r'[\\/:*?"<>|]+', "_", resolved_course_title)
            client_inst.download_metadata["file_name"] = f"{safe_title}_강의계획서.pdf"
        return client_inst, ""

    async def _execute_tool(
        self,
        tool: BaseTool,
        tool_args: Dict[str, Any],
        request: ChatRequest,
        exec_context: Dict[str, Any],
        emitted_cards: set,
        emitted_actions: set,
        academic_context: Optional[Dict[str, Any]] = None,
    ):
        """
        Helper generator to execute a single tool, emitting status events and returning (event, summary, academic_data, rag_data).
        """
        tool_display_name = resolve_tool_display_name(tool.category, tool.name)
        if tool.category in ["LMS", "PORTAL"]:
            tool_id = f"tool_{tool.category.lower()}"
        else:
            tool_id = f"tool_{tool.category.lower()}_{abs(hash(tool.name)) % 10000}"

        summary_out = ""
        ac_data_out = {}
        rag_data_out = None
        domain_data = None
        is_timetable_tool = tool.category == "TIMETABLE" or "timetable" in tool.name.lower() or "sukang" in tool.name.lower() or "tlsn" in tool.name.lower()


        logger.info(f"[TOOL_EXEC_START] tool={tool.name} category={tool.category} args={tool_args}")

        # Slot-Filling Interception: Detect missing mandatory parameters for action/mutation intents
        needs_intercept, missing_slots, clarif_prompt = SlotFillingValidator.should_intercept_action(
            tool_name=tool.name,
            tool_category=tool.category,
            args=tool_args or {}
        )
        if needs_intercept:
            logger.info(f"[SLOT_FILLER] Intercepted {tool.name} due to missing slots: {missing_slots}")
            chips, clarif_card = await SlotFillingValidator.prefetch_options_for_clarification(
                tool_name=tool.name,
                exec_context=exec_context
            )
            clarif_text = f"\n[입력 정보 확인 요청 ({tool_display_name})]:\n{clarif_prompt}\n"
            if chips:
                clarif_text += f"- 추천 선택지: {', '.join(chips)}\n"
            clarif_text += "💡 지침: 사용자에게 필요한 정보(시간, 방 번호 등)를 친절히 물어보고, 선택할 수 있는 보기나 양식을 안내하세요.\n"
            yield (
                AgentStreamEvent(
                    event_type="STATUS",
                    status_id=tool_id,
                    status_title=f"{tool_display_name} 추가 정보 확인 필요",
                    status_category=tool.category,
                    status_state="completed",
                ),
                clarif_text,
                None,
                None,
            )
            return

        # Case A-0: Authenticated Client Background Browse Tool (STARinU, Portal, LMS, etc.)
        if isinstance(tool, CampusClientBrowseTool):
            yield (
                AgentStreamEvent(
                    event_type="STATUS",
                    status_id=tool_id,
                    status_title=f"{tool_display_name} 준비 중...",
                    status_category=tool.category,
                    status_state="running",
                ),
                "",
                None,
                None,
            )
            client_ctx = request.client_context or {}
            is_app = bool(client_ctx.get("isApp", False))
            has_action_runner = bool(
                client_ctx.get("hasActionRunner")
                or client_ctx.get("hasExtension")
                or is_app
            )
            target_url = str((tool_args or {}).get("url") or "").strip()
            browse_goal = str((tool_args or {}).get("goal") or "페이지 주요 정보 확인").strip()

            if not has_action_runner:
                yield (
                    AgentStreamEvent(
                        event_type="STATUS",
                        status_id=tool_id,
                        status_title=f"{tool_display_name} (로그인 환경 필요)",
                        status_category=tool.category,
                        status_state="completed",
                    ),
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
                    AgentStreamEvent(
                        event_type="STATUS",
                        status_id=tool_id,
                        status_title=f"{tool_display_name} URL 검증 실패",
                        status_category=tool.category,
                        status_state="failed",
                    ),
                    f"\n[CAMPUS_BROWSE_ERROR]: {action_instruction['error']}\n",
                    None,
                    None,
                )
                return

            from uuid import uuid4
            resolved_session_id = getattr(request, "session_id", None) or f"sess_{uuid4().hex[:8]}"
            action_instruction.session_id = resolved_session_id

            yield (
                AgentStreamEvent(event_type="ACTION_REQUIRED", action=action_instruction),
                "",
                None,
                None,
            )
            emitted_actions.add("CAMPUS_BROWSE")

            yield (
                AgentStreamEvent(
                    event_type="STATUS",
                    status_id=tool_id,
                    status_title=f"{tool_display_name} 실행 중...",
                    status_category=tool.category,
                    status_state="running",
                ),
                (
                    f"\n[CAMPUS_BROWSE_DISPATCHED]: 단말기 백그라운드 브라우저에 '{target_url}' "
                    f"(목적: {browse_goal}) 탐색 지침을 전달했습니다.\n"
                ),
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
            return

        # Case A: Client Action (LMS, Portal ERP, or Web unauthenticated timetable queries)
        _pre_ctx = request.client_context or {}
        _pre_is_app = bool(_pre_ctx.get("isApp", False))
        _pre_has_runner = bool(_pre_ctx.get("hasActionRunner") or _pre_ctx.get("hasExtension") or _pre_is_app)
        _pre_has_token = bool(exec_context.get("auth"))
        _is_tt_candidate = (
            tool.category in ["TIMETABLE", "TIMETABLE_GAP"]
            or "timetable" in tool.name.lower()
            or "sukang" in tool.name.lower()
            or "tlsn" in tool.name.lower()
        )
        if tool.category in ["LMS", "PORTAL"] or (
            not _pre_is_app and not _pre_has_token and _pre_has_runner and _is_tt_candidate
        ):
            yield (
                AgentStreamEvent(
                    event_type="STATUS",
                    status_id=tool_id,
                    status_title=f"{tool_display_name} 조회 중...",
                    status_category=tool.category,
                    status_state="running",
                ),
                "",
                None,
                None,
            )

            client_ctx = request.client_context or {}
            is_app = bool(client_ctx.get("isApp", False))
            has_action_runner = bool(
                client_ctx.get("hasActionRunner")
                or client_ctx.get("hasExtension")
                or is_app
            )
            portal_meta = client_ctx.get("portal") if isinstance(client_ctx.get("portal"), dict) else {}
            is_portal_linked = portal_meta.get("linked") is True

            domain_data = None
            has_dispatched_action = False
            is_academic_tool = "academic" in tool.name.lower() or "grade" in tool.name.lower()
            is_timetable_tool = "timetable" in tool.name.lower() or "sukang" in tool.name.lower() or "tlsn" in tool.name.lower()

            if tool.category == "PORTAL" and is_academic_tool:
                domain_data = (
                    client_ctx.get("academic")
                    or client_ctx.get("academicDisplay")
                    or client_ctx.get("studentInfo")
                    or client_ctx.get("student")
                )
                if not domain_data and ("departmentName" in client_ctx or "advisorProfessorName" in client_ctx):
                    domain_data = client_ctx
            elif is_timetable_tool:
                domain_data = (
                    client_ctx.get("studentTimetable")
                    or client_ctx.get("timetable")
                    or client_ctx.get("courses")
                    or client_ctx.get("tlsnTimetable")
                )
            elif tool.category == "LMS":
                domain_data = client_ctx.get("lms")

            if domain_data and isinstance(domain_data, (dict, list)):
                if is_timetable_tool:
                    ac_data_out = domain_data if isinstance(domain_data, dict) else {"items": domain_data}
                    classes = domain_data if isinstance(domain_data, list) else (
                        domain_data.get("items") or domain_data.get("courses") or domain_data.get("todayClasses") or []
                    )
                    tt_lines = ["\n[학교 포털 수강신청 시간표 연동 데이터]:"]
                    if classes:
                        tt_lines.append(f"- 수강신청 완료된 교과목 (총 {len(classes)}과목):")
                        for c in classes[:10]:
                            if isinstance(c, dict):
                                c_name = c.get("title") or c.get("courseName") or c.get("subject") or c.get("name") or "과목"
                                c_room = c.get("room") or c.get("classroom") or c.get("location") or ""
                                c_time = c.get("time") or c.get("classTime") or ""
                                tt_lines.append(f"  • {c_name} | {c_time} | {c_room}".rstrip(" |"))
                    else:
                        tt_lines.append("- 현재 학기에 등록된 수강신청 내역이 없습니다.")
                    summary_out = "\n".join(tt_lines) + "\n"

                    if "TIMETABLE" not in emitted_cards:
                        card = CardSynthesizer.synthesize_for_domain(
                            domain="TIMETABLE",
                            tool_name=tool.name,
                            data=domain_data,
                            query=request.message,
                            is_app=is_app,
                        )
                        if card:
                            yield (AgentStreamEvent(event_type="CARD", card=card), "", None, None)
                            emitted_cards.add("TIMETABLE")
                elif tool.category == "PORTAL" and isinstance(domain_data, dict):
                    display_data = client_ctx.get("academicDisplay")
                    merged_portal = {**domain_data, **(display_data if isinstance(display_data, dict) else {})}

                    # 100% Zero-PII: Sanitize record (no names, no full student IDs, no personal phone numbers)
                    clean_academic = sanitize_academic_record(merged_portal)
                    ac_data_out = clean_academic
                    summary_out = build_anonymized_academic_summary(clean_academic)

                    if tool.category not in emitted_cards:
                        card_source = (client_ctx.get("academicDisplay") or domain_data)
                        card = CardSynthesizer.synthesize_for_domain(
                            domain=tool.category,
                            tool_name=tool.name,
                            data=card_source,
                            query=request.message,
                        )
                        if card:
                            yield (AgentStreamEvent(event_type="CARD", card=card), "", None, None)
                            emitted_cards.add(tool.category)
                elif tool.category == "LMS" and isinstance(domain_data, (dict, list)):
                    events = []
                    courses = []
                    if isinstance(domain_data, dict):
                        events = domain_data.get("events") or domain_data.get("assignments") or []
                        courses = domain_data.get("courses") or []
                    elif isinstance(domain_data, list):
                        events = domain_data

                    lms_lines = ["\n[이러닝(LMS) 실제 학생 연동 데이터]:"]
                    if events:
                        lms_lines.append(f"- 다가오는 과제/시험/일정 (총 {len(events)}건):")
                        for ev in events[:8]:
                            if isinstance(ev, dict):
                                ev_name = ev.get("name") or ev.get("title") or "과제"
                                c_info = ev.get("course")
                                c_name = c_info.get("fullname") if isinstance(c_info, dict) else str(c_info or "")
                                due_str = ev.get("formattedtime") or "마감일시 미정"
                                c_prefix = f"[{c_name}] " if c_name else ""
                                lms_lines.append(f"  • {c_prefix}{ev_name} (마감: {due_str})")
                    else:
                        lms_lines.append("- 다가오는 마감 예정 과제 및 일정: 없음 (모두 완료 또는 등록된 과제 없음)")

                    if courses:
                        lms_lines.append(f"- 현재 수강 중인 강좌 (총 {len(courses)}과목):")
                        for c in courses[:10]:
                            if isinstance(c, dict):
                                c_name = c.get("fullname") or c.get("name") or ""
                                if c_name:
                                    lms_lines.append(f"  • {c_name}")

                    summary_out = "\n".join(lms_lines) + "\n"

                    if tool.category not in emitted_cards:
                        card = CardSynthesizer.synthesize_for_domain(
                            domain=tool.category,
                            tool_name=tool.name,
                            data=domain_data,
                            query=request.message,
                        )
                        if card:
                            yield (AgentStreamEvent(event_type="CARD", card=card), "", None, None)
                            emitted_cards.add(tool.category)
            else:
                has_dispatched_action = False
                q_lower = request.message.lower()
                is_explicit_portal_timetable = (
                    not is_app
                    and (
                        (isinstance(tool, ClientActionTool) and "student_timetable" in tool.name.lower())
                        or (tool.category == "PORTAL" and any(k in q_lower for k in ["시간표", "수강신청", "수업시간표"]))
                        or (is_timetable_tool and not exec_context.get("auth"))
                    )
                )
                action_category = "PORTAL" if is_explicit_portal_timetable else ("TIMETABLE" if is_timetable_tool else tool.category)

                # Case A-1: Local Action Runner Environment (Mobile App WebView or PC Chrome Extension) -> Dispatch On-Demand P2P Scraping Action
                if has_action_runner and (not is_timetable_tool or is_explicit_portal_timetable):
                    if action_category not in emitted_actions:
                        try:
                            action_tool_to_exec = tool
                            t_lower = tool.name.lower()
                            if tool.category == "PORTAL" and (not isinstance(tool, ClientActionTool) or t_lower == "action_portal_get_academic_record"):
                                fallback_alias = None
                                if "timetable" in t_lower or any(k in q_lower for k in ["시간표", "수강신청", "수업시간표"]):
                                    fallback_alias = "action_portal_get_student_timetable"
                                elif "semester_grade" in t_lower or any(k in q_lower for k in ["이번 학기 성적", "이번학기 성적", "학기 성적", "학기별 성적"]):
                                    fallback_alias = "action_portal_get_semester_grades"
                                elif "grade" in t_lower or any(k in q_lower for k in ["성적", "성적표", "평점", "gpa", "취득학점"]):
                                    fallback_alias = "action_portal_get_grade_report"
                                elif "scholarship" in t_lower or any(k in q_lower for k in ["장학금", "장학"]):
                                    fallback_alias = "action_portal_get_scholarship"
                                elif "tuition" in t_lower or any(k in q_lower for k in ["등록금", "고지서", "납부"]):
                                    fallback_alias = "action_portal_get_tuition"
                                elif "dorm" in t_lower or any(k in q_lower for k in ["기숙사", "생활관", "사생", "배정 호실"]):
                                    fallback_alias = "action_portal_get_dormitory_student_info"
                                elif not isinstance(tool, ClientActionTool):
                                    fallback_alias = "action_portal_get_academic_record"
                                if fallback_alias and fallback_alias != t_lower:
                                    mapped = tool_registry.get_tool(fallback_alias)
                                    if mapped:
                                        action_tool_to_exec = mapped
                                        logger.info(f"[ACTION_FALLBACK_MAP] {tool.name} -> {mapped.name}")
                            elif not isinstance(tool, ClientActionTool) and tool.category == "LMS":
                                fallback_alias = (
                                    "action_lms_get_courses"
                                    if any(k in q_lower for k in ["수강 중", "수강중", "과목 목록", "강좌 목록", "듣는 강의", "수강 과목"])
                                    else "action_lms_get_upcoming_assignments"
                                )
                                mapped = tool_registry.get_tool(fallback_alias)
                                if mapped:
                                    action_tool_to_exec = mapped
                                    logger.info(f"[ACTION_FALLBACK_MAP] {tool.name} -> {mapped.name}")
                            elif not isinstance(tool, ClientActionTool) and (
                                tool.category in ("TIMETABLE", "TIMETABLE_GAP") or is_timetable_tool
                            ):
                                mapped = tool_registry.get_tool("action_portal_get_student_timetable")
                                if mapped:
                                    action_tool_to_exec = mapped
                                    logger.info(f"[ACTION_FALLBACK_MAP] {tool.name} -> {mapped.name}")

                            if not is_app and isinstance(action_tool_to_exec, ClientActionTool) and "student_timetable" in action_tool_to_exec.name.lower():
                                action_category = "PORTAL"
                                is_explicit_portal_timetable = True

                            action_instruction, unresolved_notice = await self._prepare_client_action_instruction(
                                action_tool_to_exec, tool_args, request, exec_context
                            )
                            if unresolved_notice:
                                yield (
                                    AgentStreamEvent(
                                        event_type="STATUS",
                                        status_id=tool_id,
                                        status_title=f"{tool_display_name} 과목 코드 확인 필요",
                                        status_category=tool.category,
                                        status_state="empty",
                                    ),
                                    unresolved_notice,
                                    None,
                                    None,
                                )
                                return
                            if hasattr(action_instruction, "action_id"):
                                if getattr(request, "session_id", None):
                                    action_instruction.session_id = request.session_id
                                logger.info(
                                    f"[ACTION_DISPATCHED] action_id={action_instruction.action_id} domain={action_instruction.auth_domain} "
                                    f"target={action_instruction.request.url if action_instruction.request else 'none'} "
                                    f"session_id={action_instruction.session_id}"
                                )
                                yield (AgentStreamEvent(event_type="ACTION_REQUIRED", action=action_instruction), "", None, None)
                                emitted_actions.add(action_category)
                                has_dispatched_action = True
                        except Exception as ex:
                            logger.warning(f"Failed to generate client action for {tool.name}: {ex}")

                    if has_dispatched_action:
                        if is_timetable_tool and not is_explicit_portal_timetable:
                            summary_out = (
                                f"\n[TIMETABLE_STATUS]: 학생의 모바일 단말기(앱)에 최신 학교 시스템 조회 지침(Action: {tool.name})을 성공적으로 전달했습니다. "
                                "현재 세션에 사전 동기화된 이번 학기 수강신청/시간표 데이터가 없습니다. "
                                "(⚠️ 최우선 핵심 지침: 임의의 과목명이나 강의실을 절대로 지어내지 마세요! "
                                "또한 단일 대화 턴이므로 '잠시만 기다려 주세요' 또는 '불러오는 중입니다'라는 말로만 답변을 끝내지 마십시오. "
                                "'현재 인팁에 동기화된 이번 학기 수강신청 시간표가 등록되어 있지 않습니다. 인팁 앱의 [시간표] 탭에서 시간표를 추가하거나 관리할 수 있습니다'라고 대안과 함께 친절하고 명확하게 안내하세요.)\n"
                            )
                            if "TIMETABLE" not in emitted_cards:
                                fallback_card = CardSynthesizer.synthesize_for_domain(
                                    domain="TIMETABLE",
                                    tool_name=tool.name,
                                    data=None,
                                    query=request.message,
                                    is_app=is_app,
                                )
                                if fallback_card:
                                    yield (AgentStreamEvent(event_type="CARD", card=fallback_card), "", None, None)
                                    emitted_cards.add("TIMETABLE")
                        else:
                            summary_out = (
                                f"\n[{tool.category}_STATUS]: 학생의 모바일 단말기(앱)에 최신 학교 시스템 조회 지침(Action: {tool.name})을 성공적으로 하달했습니다. "
                                "현재 단말기가 학교 종합정보시스템(ERP)과 직접 통신하여 최신 학적 내역을 확인하고 있습니다. "
                                "(⚠️ 최우선 핵심 지침: 단말기 조회가 완료되기 전까지 시스템 조회 데이터에 정보가 없으므로, 임의의 정보를 절대로 지어내거나 추측하지 마세요! "
                                "계정 연동 카드를 누르라고 안내하지 말고, '기기에서 학교 포털 종합정보시스템(ERP)에 접속하여 최신 학적 정보를 안전하게 불러오는 중입니다'라고 정직하게 안내하세요.)\n"
                            )
                    elif tool.category == "PORTAL" and is_portal_linked:
                        err_msg = portal_meta.get("academicErrorMessage") or "포털 또는 ERP 응답을 확인하지 못했습니다."
                        target_domain = "TIMETABLE" if is_timetable_tool else "PORTAL"
                        if target_domain not in emitted_cards:
                            if is_timetable_tool:
                                fetch_fail_card = CardSynthesizer.synthesize_for_domain(
                                    domain="TIMETABLE",
                                    tool_name=tool.name,
                                    data=None,
                                    query=request.message,
                                    is_app=is_app,
                                )
                            else:
                                fetch_fail_card = CardSynthesizer.synthesize_for_domain(
                                    domain="PORTAL",
                                    tool_name=tool.name,
                                    data={"status": "FETCH_FAILED", "message": err_msg},
                                    query=request.message,
                                )
                            if fetch_fail_card:
                                yield (AgentStreamEvent(event_type="CARD", card=fetch_fail_card), "", None, None)
                                emitted_cards.add(target_domain)
                                emitted_cards.add(tool.category)

                        summary_out = (
                            f"\n[PORTAL_STATUS]: 학생의 포털 계정은 정상 연동되어 있으나, 학교 ERP(종합정보시스템) 응답 지연으로 학적 정보를 일시적으로 불러오지 못했습니다. ({err_msg}) "
                            "학생에게 계정 연동은 잘 유지되어 있으니 잠시 후 같은 질문을 다시 보내달라고 친절하게 안내하세요. (⚠️ 중요 지침: 계정 연동 카드를 다시 누르라고 절대 안내하지 마세요!)\n"
                        )
                    else:
                        if tool.category not in emitted_cards:
                            auth_card = CardSynthesizer.synthesize_for_domain(
                                domain=tool.category,
                                tool_name=tool.name,
                                data="AUTH_REQUIRED",
                                query=request.message,
                            )
                            if auth_card:
                                yield (AgentStreamEvent(event_type="CARD", card=auth_card), "", None, None)
                                emitted_cards.add(tool.category)

                        if tool.category == "PORTAL":
                            summary_out = (
                                "\n[PORTAL_STATUS]: 현재 세션에는 연동된 학생의 실제 학적 데이터가 없습니다. "
                                "대화창에 표시된 [포털 계정 연동하기] 카드를 눌러 1회 연동을 완료하면 즉시 조회가 가능함을 학생에게 친절히 안내하세요. "
                                "(⚠️ 중요 지침: 앱의 '설정'이나 '마이페이지' 등 다른 메뉴로 이동하라고 안내하지 마세요! "
                                "오직 '화면에 표시된 [포털 계정 연동하기] 카드를 눌러 연동을 진행해 주세요'라고만 정확히 안내해야 합니다.)\n"
                            )
                        else:
                            summary_out = (
                                "\n[LMS_STATUS]: 현재 세션에는 연동된 학생의 실제 이러닝(LMS) 데이터가 없습니다. "
                                "대화창에 표시된 [포털 계정 연동하기] 카드를 눌러 1회 연동을 완료하면 이러닝 과제와 학적 조회가 즉시 가능함을 학생에게 친절히 안내하세요. "
                                "(⚠️ 중요 지침: 인천대학교 포털, 이러닝(LMS), 도서관은 모두 동일한 포털 계정(학번/비밀번호)을 사용하므로 1회 등록 시 모두 함께 연동됩니다. "
                                "앱의 '설정'이나 '마이페이지' 등 다른 메뉴를 안내하지 말고, 오직 '화면에 표시된 [포털 계정 연동하기] 카드를 눌러 연동을 진행해 주세요'라고만 정확히 안내해야 합니다.)\n"
                            )

                # Case A-2: Web Environment (is_app is False) -> No Native Bridge, Seamless Card & Synthesis
                else:
                    if is_timetable_tool and not is_portal_linked and not is_app:
                        if "PORTAL" not in emitted_cards:
                            auth_card = CardSynthesizer.synthesize_for_domain(
                                domain="PORTAL",
                                tool_name=tool.name,
                                data="AUTH_REQUIRED",
                                query=request.message,
                            )
                            if auth_card:
                                yield (AgentStreamEvent(event_type="CARD", card=auth_card), "", None, None)
                                emitted_cards.add("PORTAL")
                        summary_out = (
                            "\n[PORTAL_STATUS]: 현재 웹 세션에는 포털 계정이 연동되어 있지 않아 시간표를 조회할 수 없습니다. "
                            "화면에 표시된 [포털 계정 연동하기] 카드를 눌러 1회 연동을 완료하면 시간표를 바로 확인할 수 있음을 안내하세요.\n"
                        )
                    elif is_timetable_tool:
                        summary_out = (
                            f"\n[TIMETABLE_STATUS]: 현재 세션에는 동기화된 이번 학기 수강신청/시간표 데이터가 없습니다. (등록된 수업 없음) "
                            "(⚠️ 최우선 핵심 지침: 임의의 과목명이나 강의실을 절대로 지어내지 마세요! "
                            "사용자에게 '현재 인팁에 동기화된 이번 학기 수강신청 시간표가 등록되어 있지 않습니다. 인팁 앱의 [시간표] 탭에서 시간표를 추가하거나 관리할 수 있으며, 또는 포털 종합정보시스템의 수강신청 내역에서 확인하실 수 있습니다'라고 대안과 함께 친절하고 명확하게 안내하세요.)\n"
                        )
                        if "TIMETABLE" not in emitted_cards:
                            fallback_card = CardSynthesizer.synthesize_for_domain(
                                domain="TIMETABLE",
                                tool_name=tool.name,
                                data=None,
                                query=request.message,
                            )
                            if fallback_card:
                                yield (AgentStreamEvent(event_type="CARD", card=fallback_card), "", None, None)
                                emitted_cards.add("TIMETABLE")
                    elif tool.category == "PORTAL" and is_portal_linked:
                        err_msg = portal_meta.get("academicErrorMessage") or "현재 세션에 동기화된 학적 정보가 없습니다."
                        target_domain = "PORTAL"
                        if target_domain not in emitted_cards:
                            fetch_fail_card = CardSynthesizer.synthesize_for_domain(
                                domain="PORTAL",
                                tool_name=tool.name,
                                data={"status": "FETCH_FAILED", "message": err_msg},
                                query=request.message,
                            )
                            if fetch_fail_card:
                                yield (AgentStreamEvent(event_type="CARD", card=fetch_fail_card), "", None, None)
                                emitted_cards.add(target_domain)
                                emitted_cards.add(tool.category)

                        if "tuition" in tool.name.lower():
                            summary_out = (
                                "\n[PORTAL_STATUS]: 현재 챗불이 AI 에이전트 시스템에서는 등록금 납부 고지서의 직접 조회를 지원하지 않습니다 (미지원 학사 영역). "
                                "학생의 기기나 세션 문제로 인한 실패가 아니므로 절대 사용자나 세션 탓을 하지 마십시오. "
                                "학생에게 '현재 챗불이 AI에서는 등록금 납부 고지서 직접 조회를 지원하지 않습니다. 인천대학교 포털 종합정보시스템(ERP) 웹사이트에서 확인해 주시기 바랍니다'라고 서비스 한계를 솔직하게 안내하세요. (⚠️ 중요 지침: 계정 연동 카드를 누르라고 절대 안내하지 마세요!)\n"
                            )
                        elif "scholarship" in tool.name.lower():
                            summary_out = (
                                "\n[PORTAL_STATUS]: 현재 챗불이 AI 에이전트 시스템에서는 장학금 수혜 상세 내역의 직접 조회를 지원하지 않습니다 (미지원 학사 영역). "
                                "학생의 기기나 세션 문제로 인한 실패가 아니므로 절대 사용자나 세션 탓을 하지 마십시오. "
                                "학생에게 '현재 챗불이 AI에서는 장학금 상세 수혜 내역 직접 조회를 지원하지 않습니다. 인천대학교 포털 종합정보시스템 웹사이트에서 확인해 주시기 바랍니다'라고 서비스 한계를 솔직하게 안내하세요. (⚠️ 중요 지침: 계정 연동 카드를 누르라고 절대 안내하지 마세요!)\n"
                            )
                        else:
                            summary_out = (
                                f"\n[PORTAL_STATUS]: 학생의 포털 계정은 정상 연동되어 있으나, 현재 세션에 동기화된 학적 정보를 불러오지 못했습니다. ({err_msg}) "
                                "학생에게 계정 연동은 잘 유지되어 있으니 잠시 후 같은 질문을 다시 시도해 주시거나 인팁 모바일 앱에서 확인해 달라고 친절하게 안내하세요. (⚠️ 중요 지침: 계정 연동 카드를 다시 누르라고 절대 안내하지 마세요!)\n"
                            )
                    else:
                        if tool.category not in emitted_cards:
                            auth_card = CardSynthesizer.synthesize_for_domain(
                                domain=tool.category,
                                tool_name=tool.name,
                                data="AUTH_REQUIRED",
                                query=request.message,
                            )
                            if auth_card:
                                yield (AgentStreamEvent(event_type="CARD", card=auth_card), "", None, None)
                                emitted_cards.add(tool.category)

                        if tool.category == "PORTAL":
                            summary_out = (
                                "\n[PORTAL_STATUS]: 현재 세션에는 연동된 학생의 실제 학적 데이터가 없습니다. "
                                "대화창에 표시된 [포털 계정 연동하기] 카드를 눌러 1회 연동을 완료하면 즉시 조회가 가능함을 학생에게 친절히 안내하세요. "
                                "(⚠️ 중요 지침: 앱의 '설정'이나 '마이페이지' 등 다른 메뉴로 이동하라고 안내하지 마세요! "
                                "오직 '화면에 표시된 [포털 계정 연동하기] 카드를 눌러 연동을 진행해 주세요'라고만 정확히 안내해야 합니다.)\n"
                            )
                        else:
                            summary_out = (
                                "\n[LMS_STATUS]: 현재 세션에는 연동된 학생의 실제 이러닝(LMS) 데이터가 없습니다. "
                                "대화창에 표시된 [포털 계정 연동하기] 카드를 눌러 1회 연동을 완료하면 이러닝 과제와 학적 조회가 즉시 가능함을 학생에게 친절히 안내하세요. "
                                "(⚠️ 중요 지침: 인천대학교 포털, 이러닝(LMS), 도서관은 모두 동일한 포털 계정(학번/비밀번호)을 사용하므로 1회 등록 시 모두 함께 연동됩니다. "
                                "앱의 '설정'이나 '마이페이지' 등 다른 메뉴를 안내하지 말고, 오직 '화면에 표시된 [포털 계정 연동하기] 카드를 눌러 연동을 진행해 주세요'라고만 정확히 안내해야 합니다.)\n"
                            )

            if has_dispatched_action:
                status_state = "running"
                status_title = f"{tool_display_name} 조회 중..."
            elif domain_data or (not has_action_runner and is_timetable_tool):
                status_state = "completed"
                status_title = f"{tool_display_name} 확인 완료"
            elif not has_action_runner and is_portal_linked:
                status_state = "completed"
                status_title = f"{tool_display_name} 확인 완료"
            elif not has_action_runner and not is_portal_linked:
                status_state = "completed"
                status_title = f"{tool_display_name} 연동 안내"
            else:
                status_state = "failed"
                status_title = f"{tool_display_name} 조회 실패"

            yield (
                AgentStreamEvent(
                    event_type="STATUS",
                    status_id=tool_id,
                    status_title=status_title,
                    status_category=tool.category,
                    status_state=status_state,
                ),
                summary_out,
                ac_data_out,
                None,
            )

        # Case B: Server OpenAPI / Direct Tools / MCP Tools
        elif tool.category != "INU_AI_KNOWLEDGE":
            q_lower_b = request.message.lower()
            client_ctx_b = request.client_context or {}
            has_action_runner_b = bool(
                client_ctx_b.get("hasActionRunner")
                or client_ctx_b.get("hasExtension")
                or client_ctx_b.get("isApp")
            )
            if has_action_runner_b and isinstance(tool, ClientActionTool):
                if tool.category not in emitted_actions:
                    try:
                        client_inst, unresolved_notice = await self._prepare_client_action_instruction(
                            tool, tool_args, request, exec_context
                        )
                        if unresolved_notice:
                            yield (
                                AgentStreamEvent(
                                    event_type="STATUS",
                                    status_id=tool_id,
                                    status_title=f"{tool_display_name} 과목 코드 확인 필요",
                                    status_category=tool.category,
                                    status_state="empty",
                                ),
                                unresolved_notice,
                                None,
                                None,
                            )
                            return
                        if hasattr(client_inst, "action_id"):
                            if getattr(request, "session_id", None):
                                client_inst.session_id = request.session_id
                            yield (AgentStreamEvent(event_type="ACTION_REQUIRED", action=client_inst), "", None, None)
                            emitted_actions.add(tool.category)
                            yield (
                                AgentStreamEvent(
                                    event_type="STATUS",
                                    status_id=tool_id,
                                    status_title=f"{tool_display_name} 조회 중...",
                                    status_category=tool.category,
                                    status_state="running",
                                ),
                                f"\n[{tool.category}_STATUS]: 단말기에서 {tool_display_name} 요청을 실행 중입니다.\n",
                                None,
                                None,
                            )
                            return
                    except Exception as ex:
                        logger.warning(f"Failed to execute ClientActionTool {tool.name}: {ex}")
            elif isinstance(tool, ClientActionTool):
                if tool.category not in emitted_cards:
                    auth_card = CardSynthesizer.synthesize_for_domain(
                        domain="PORTAL",
                        tool_name=tool.name,
                        data="AUTH_REQUIRED",
                        query=request.message,
                    )
                    if auth_card:
                        yield (AgentStreamEvent(event_type="CARD", card=auth_card), "", None, None)
                        emitted_cards.add(tool.category)
                yield (
                    AgentStreamEvent(
                        event_type="STATUS",
                        status_id=tool_id,
                        status_title=f"{tool_display_name} 연동 필요",
                        status_category=tool.category,
                        status_state="completed",
                    ),
                    f"\n[{tool.category}_STATUS]: {tool_display_name} 기능은 포털 계정 연동(모바일 앱 또는 Chrome 확장 프로그램)이 필요합니다. "
                    "화면에 표시된 [포털 계정 연동하기] 카드를 통해 1회 연동을 완료한 뒤 이용할 수 있음을 안내하세요.\n",
                    None,
                    None,
                )
                return

            if (
                has_action_runner_b
                and tool.category == "LIBRARY"
                and not isinstance(tool, ClientActionTool)
                and any(
                    k in q_lower_b
                    for k in ["내 좌석", "내 도서관", "좌석 예약", "열람실 좌석 예약", "도서관 좌석 예약", "좌석 상태", "배정된 좌석", "이용 중인 좌석", "좌석 연장"]
                )
            ):
                my_seat_tool = tool_registry.get_tool("action_lib_get_my_seat")
                if my_seat_tool and "LIBRARY" not in emitted_actions:
                    try:
                        seat_instruction = await my_seat_tool.execute({}, exec_context)
                        if hasattr(seat_instruction, "action_id"):
                            if getattr(request, "session_id", None):
                                seat_instruction.session_id = request.session_id
                            yield (AgentStreamEvent(event_type="ACTION_REQUIRED", action=seat_instruction), "", None, None)
                            emitted_actions.add("LIBRARY")
                            yield (
                                AgentStreamEvent(
                                    event_type="STATUS",
                                    status_id=tool_id,
                                    status_title="학산도서관 내 좌석 정보 조회 중...",
                                    status_category="LIBRARY",
                                    status_state="running",
                                ),
                                "\n[LIBRARY_STATUS]: 단말기에서 학산도서관 내 좌석 배정 상태를 조회 중입니다.\n",
                                None,
                                None,
                            )
                            return
                    except Exception as ex:
                        logger.warning(f"Failed to remap library tool to LIB_GET_MY_SEAT: {ex}")

            yield (
                AgentStreamEvent(
                    event_type="STATUS",
                    status_id=tool_id,
                    status_title=f"{tool_display_name} 조회 중...",
                    status_category=tool.category,
                    status_state="running",
                ),
                "",
                None,
                None,
            )

            tool_data = None
            final_args = dict(tool_args or {})

            # Middleware: Entity Resolution for DIRECTORY
            if tool.category == "DIRECTORY":
                curr_q = str(final_args.get("query") or "").strip()
                if not curr_q or AgentRouter._is_generic_contact_term(curr_q):
                    resolved_name = None
                    if academic_context and isinstance(academic_context, dict):
                        resolved_name = academic_context.get("advisor") or academic_context.get("advisorProfessorName") or academic_context.get("departmentName")
                    if not resolved_name and request.client_context:
                        acad_disp = request.client_context.get("academicDisplay")
                        if isinstance(acad_disp, dict):
                            resolved_name = acad_disp.get("advisorProfessorName") or acad_disp.get("profNm") or acad_disp.get("departmentName")
                    if not resolved_name and request.history:
                        name_pattern = re.compile(r"([가-힣]{2,4})\s*(?:교수님|교수|선생님)")
                        for h in reversed(request.history[-6:]):
                            content = getattr(h, "content", None) or (h.get("content") if isinstance(h, dict) else "")
                            if content:
                                m = name_pattern.findall(content)
                                if m:
                                    resolved_name = m[-1]
                                    break
                    if resolved_name:
                        final_args["query"] = resolved_name
                if final_args.get("query"):
                    final_args["query"] = AgentRouter._clean_entity_query(str(final_args["query"]))

            # Middleware: Bus stop & route matching
            bus_meta = None
            if tool.category == "BUS":
                from app.orchestrator.router import DynamicBusMatcher
                user_stop = str(final_args.get("bstopId") or final_args.get("stop_name") or final_args.get("stopName") or "").strip()
                bstop_id, stop_name, tab_name, valid_routes = await DynamicBusMatcher.resolve_stop_and_routes(
                    request.message, user_stop if user_stop and not user_stop.isdigit() else None
                )
                if bstop_id:
                    final_args["bstopId"] = bstop_id
                bus_meta = {
                    "validRoutes": valid_routes,
                    "stopName": stop_name,
                    "tabName": tab_name,
                }

            # Schema-driven dynamic parameter coercion (Generic MCP standard)
            schema_params = (
                getattr(tool, "input_schema", None)
                or getattr(tool, "parameters_schema", None)
                or (tool.get_schema().get("function", {}).get("parameters") if hasattr(tool, "get_schema") else {})
                or {}
            )
            # 런타임이 승인 단계에서 넣은 서버 전용 인자(예: 예약 작업 레시피)는 스키마에 없어도 지우지 않는다.
            # 모델이 쓰지 못하게 스키마에는 노출하지 않고, 런타임이 승인 직전에 직접 채운다.
            server_args = {k: final_args[k] for k in getattr(tool, "server_injected_args", ()) if k in final_args}
            final_args = SchemaCoercer.coerce(schema_params, final_args)
            final_args.update(server_args)

            status_state = "completed"
            status_title = f"{tool_display_name} 확인 완료"

            try:
                # If TIMETABLE tool and client_context already has timetable data, use client_context directly!
                if (tool.category == "TIMETABLE" or is_timetable_tool) and not domain_data:
                    c_ctx = request.client_context or {}
                    ctx_tt = (
                        c_ctx.get("studentTimetable")
                        or c_ctx.get("timetable")
                        or c_ctx.get("todayClasses")
                        or c_ctx.get("courses")
                        or c_ctx.get("tlsnTimetable")
                    )
                    if ctx_tt and isinstance(ctx_tt, (list, dict)):
                        domain_data = ctx_tt
                        res = ctx_tt
                    else:
                        res = await tool.execute(final_args, exec_context)
                else:
                    res = await tool.execute(final_args, exec_context)

                if isinstance(res, dict) and "error" in res:
                    err_msg = res.get("error", "알 수 없는 통신 오류")
                    is_val_err = res.get("is_validation_error") or ("올바르지 않습니다" in err_msg or "파라미터" in err_msg)
                    is_auth_err = (
                        tool.category in ("REMINDER", "DAILY_BRIEF", "KEYWORD", "SETTINGS")
                        and (
                            res.get("status_code") == 401
                            or bool(res.get("auth_required"))
                            or "401" in str(err_msg)
                            or "unauthorized" in str(err_msg).lower()
                        )
                    )
                    if is_val_err:
                        status_state = "failed"
                        status_title = f"{tool_display_name} 입력값 오류"
                        summary_out = (
                            f"\n[도구 입력 형식 오류 (Tool Parameter Error)]:\n"
                            f"서버 반환 메시지: {err_msg}\n"
                            f"💡 [자가 수정(Self-Correction) 지침]: 도구 파라미터가 유효하지 않아 호출에 실패했습니다. "
                            f"위 오류 메시지와 도구 스키마(inputSchema)의 허용 값/형식을 확인하고, 올바른 값으로 즉시 수정하여 도구를 다시 호출하세요.\n"
                        )
                    elif is_auth_err:
                        status_state = "completed"
                        status_title = f"{tool_display_name} 로그인 필요"
                        if tool.category not in emitted_cards:
                            auth_card = CardSynthesizer.synthesize_for_domain(
                                domain=tool.category,
                                tool_name=tool.name,
                                data={"status_code": 401},
                                query=request.message,
                            )
                            if auth_card:
                                yield (AgentStreamEvent(event_type="CARD", card=auth_card), "", None, None)
                                emitted_cards.add(tool.category)
                        summary_out = (
                            f"\n[인증 필요 (401 Unauthorized)]: {tool_display_name} 기능은 로그인이 필요합니다.\n"
                            "⚠️ 핵심 응답 지침: 현재 로그인되어 있지 않아 해당 개인화 기능을 사용할 수 없습니다. "
                            "일시적 통신 지연이나 미지원 기능으로 오안내하지 말고, 로그인 후 이용할 수 있음을 안내하세요.\n"
                        )
                    elif is_timetable_tool or tool.category == "TIMETABLE":
                        # TIMETABLE failure or 401 is NOT a fatal system crash! It simply means no registered timetable or auth needed in current session.
                        _tt_ctx = request.client_context or {}
                        _tt_is_app = bool(_tt_ctx.get("isApp", False))
                        status_state = "empty"
                        status_title = f"{tool_display_name} 결과 없음"
                        tt_guidance_line = (
                            "💡 지침: 학생에게 오늘 예정된 수업이 없거나 시간표가 등록되지 않았음을 친절히 안내하고, '인팁 앱의 [시간표] 탭에서 이번 학기 시간표를 추가하거나 확인할 수 있어요'라고 안내하세요.\n"
                            if _tt_is_app
                            else "💡 지침: 학생에게 오늘 예정된 수업이 없거나 포털에 등록된 수강신청 내역이 없음을 안내하세요. 웹 환경에서는 모바일 앱 전용 시간표 탭을 안내하지 마세요.\n"
                        )
                        tt_auth_line = (
                            "- 인증이 실패했습니다(status 401): 학생의 인팁 로그인이 만료됐을 수 있습니다.\n"
                            if res.get("status_code") == 401 or "status 401" in str(err_msg)
                            else ""
                        )
                        summary_out = (
                            "\n[INTIP 인팁 시간표 조회 결과]:\n"
                            "- 오늘 등록된 수업/강의 일정이 없습니다 (또는 인팁 앱에 시간표가 등록되어 있지 않습니다).\n"
                            + tt_auth_line
                            + tt_guidance_line +
                            "⚠️ 최우선 복합 질의 지침: 사용자가 함께 질문한 다른 내용(예: 버스 도착 정보, 학식, 날씨, 공지 등)이 있다면 절대로 포기하지 말고 해당 도구를 계속 호출하여 정상적으로 안내를 완료하세요!\n"
                        )
                        if "TIMETABLE" not in emitted_cards:
                            fallback_card = CardSynthesizer.synthesize_for_domain(
                                domain="TIMETABLE",
                                tool_name=tool.name,
                                data=None,
                                query=request.message,
                                is_app=_tt_is_app,
                            )
                            if fallback_card:
                                yield (AgentStreamEvent(event_type="CARD", card=fallback_card), "", None, None)
                                emitted_cards.add("TIMETABLE")
                    else:
                        status_state = "failed"
                        status_title = f"{tool_display_name} 조회 실패 ({err_msg})"
                        summary_out = (
                            f"\n[시스템 오류 고지]: {tool_display_name} 조회 중 일시적인 교내 서버 응답 지연 또는 오류({err_msg})가 발생하여 실시간 정보를 가져오지 못했습니다.\n"
                            f"⚠️ 핵심 응답 지침: 절대로 임의의 가상 정보(식단 메뉴, 버스 도착 시간, 전화번호, 시간표 등)를 지어내지 말고, "
                            f"'현재 교내 시스템 일시 오류로 실시간 정보를 불러오지 못했습니다. 잠시 후 다시 시도해 주세요'라고 사실대로 사용자에게 안내하세요.\n"
                            f"⚠️ 최우선 복합 질의 지침: 해당 도구의 실패로 인해 사용자가 함께 질문한 다른 독립적인 질문(예: 버스 도착 정보, 식단, 날씨, 공지 등)의 조회를 절대로 포기하거나 함께 중단하지 마십시오! "
                            f"실패한 도구에 대해서만 오류 사실을 안내하고, 사용자가 함께 요청한 나머지 질문에 대해서는 반드시 해당 도구(예: 버스 도착 정보 조회 등)를 끝까지 호출하여 정상적으로 답변을 완료해야 합니다.\n"
                        )

                elif res is not None:
                    if hasattr(res, "model_dump"):
                        res = res.model_dump()
                    if tool.category == "CAMPUS_BROWSE" and isinstance(res, dict):
                        summary_out = "\n[인천대학교 사이트 능동 탐색 결과]:\n" + json.dumps(
                            res, ensure_ascii=False, indent=2
                        )[:3800] + "\n"
                        status_state = "completed"
                        status_title = f"{tool_display_name} 확인 완료"
                        tool_data = res
                    else:
                        summary_out, status_state, status_title, ac_data_out, tool_data = (
                            GenericMcpDataSerializer.serialize_for_llm(
                                tool_name=tool.name,
                                tool_category=tool.category,
                                tool_display_name=tool_display_name,
                                raw_res=res,
                                args=final_args,
                                bus_meta=bus_meta,
                            )
                        )
            except Exception as ex:
                ex_msg = str(ex).strip()
                ex_detail = f"{type(ex).__name__}: {ex_msg}" if ex_msg else type(ex).__name__
                logger.warning(f"Error executing tool {tool.name}: {ex_detail}")
                status_state = "failed"
                status_title = f"{tool_display_name} 조회 실패 ({ex_detail})"
                summary_out = (
                    f"\n[시스템 오류 고지]: {tool_display_name} 조회 중 일시적인 교내 통신 오류({ex_detail})가 발생하여 실시간 정보를 가져오지 못했습니다.\n"
                    f"⚠️ 핵심 응답 지침: 절대로 임의의 가상 정보를 지어내지 말고, '현재 교내 시스템 일시 오류로 실시간 정보를 불러오지 못했습니다. 잠시 후 다시 시도해 주세요'라고 사실대로 사용자에게 안내하세요.\n"
                )

            if tool.category not in emitted_cards and tool_data:
                card = CardSynthesizer.synthesize_for_domain(
                    domain=tool.category,
                    tool_name=tool.name,
                    data=tool_data,
                    query=request.message,
                )
                if card:
                    yield (AgentStreamEvent(event_type="CARD", card=card), "", None, None)
                    emitted_cards.add(tool.category)

            yield (
                AgentStreamEvent(
                    event_type="STATUS",
                    status_id=tool_id,
                    status_title=status_title,
                    status_category=tool.category,
                    status_state=status_state,
                ),
                summary_out,
                ac_data_out,
                None,
                tool_data if tool.category in ["SEARCH", "NOTICE", "COURSE"] else None,
            )

        # Case C: INUChat Official Knowledge RAG Tool
        elif tool.category == "INU_AI_KNOWLEDGE":
            yield (
                AgentStreamEvent(
                    event_type="STATUS",
                    status_id=tool_id,
                    status_title=f"{tool_display_name} 검색 중...",
                    status_category="INU_AI_KNOWLEDGE",
                    status_state="running",
                ),
                "",
                None,
                None,
            )

            raw_question = str((tool_args or {}).get("question") or "").strip() or request.message
            clean_msg = sanitize_text(raw_question)
            inu_q = clean_msg
            if academic_context:
                ac_parts = []
                if academic_context.get("entryYear"):
                    ac_parts.append(f"입학연도={academic_context['entryYear']}학번")
                if academic_context.get("departmentName"):
                    ac_parts.append(f"학과={academic_context['departmentName']}")
                if academic_context.get("enrollmentStatus"):
                    ac_parts.append(f"학적상태={academic_context['enrollmentStatus']}")
                if academic_context.get("acquiredCredits"):
                    ac_parts.append(f"취득학점={academic_context['acquiredCredits']}학점")
                if academic_context.get("gradeAverage"):
                    ac_parts.append(f"평점평균={academic_context['gradeAverage']}")
                if ac_parts:
                    inu_q = f"{clean_msg}\n\n[비식별 학적 참고정보: {', '.join(ac_parts)}]"

            status_state = "completed"
            status_title = f"{tool_display_name} 확인 완료"

            inuchat_ctx = dict(exec_context or {})
            if request.history and not inuchat_ctx.get("inuchat_history"):
                inuchat_ctx["inuchat_history"] = request.history
            if request.session_id and not inuchat_ctx.get("session_id"):
                inuchat_ctx["session_id"] = request.session_id

            try:
                res = await tool.execute({"question": inu_q}, inuchat_ctx)
                if isinstance(res, dict) and res.get("success") and res.get("data"):
                    rag_data = res.get("data", {})
                    rag_answer = rag_data.get("rag_answer", "")
                    rag_data_out = rag_data
                    summary_out = f"\n[인천대학교 공식 학칙/규정 지식베이스 (INUChat RAG 검색 결과)]:\n{rag_answer}\n"

                    if "INU_AI_KNOWLEDGE" not in emitted_cards:
                        card = CardSynthesizer.synthesize_for_domain(
                            domain="INU_AI_KNOWLEDGE",
                            tool_name=tool.name,
                            data=rag_data,
                            query=request.message,
                        )
                        if card:
                            yield (AgentStreamEvent(event_type="CARD", card=card), "", None, None)
                            emitted_cards.add("INU_AI_KNOWLEDGE")
                else:
                    status_state = "completed"
                    status_title = f"{tool_display_name} 결과 없음"
                    summary_out = (
                        f"\n[시스템 학칙 지식베이스 검색 결과 없음]: 관련 학칙/규정 정보를 찾지 못했습니다.\n"
                        f"⚠️ 핵심 지침: 가상의 학칙 규정을 지어내지 말고, 지식베이스에서 해당 내용을 찾지 못했음을 사실대로 안내하세요.\n"
                    )
            except Exception as ex:
                logger.warning(f"Error executing INUChat tool {tool.name}: {ex}")
                status_state = "failed"
                status_title = f"{tool_display_name} 조회 실패"
                summary_out = (
                    f"\n[시스템 오류 고지]: 학칙/규정 지식베이스 검색 중 일시적인 오류({str(ex)})가 발생했습니다.\n"
                    f"⚠️ 핵심 지침: 가상의 학칙 조항을 지어내지 말고, 일시적인 지식베이스 통신 지연 사실을 안내하세요.\n"
                )

            yield (
                AgentStreamEvent(
                    event_type="STATUS",
                    status_id=tool_id,
                    status_title=status_title,
                    status_category="INU_AI_KNOWLEDGE",
                    status_state=status_state,
                ),
                summary_out,
                None,
                rag_data_out,
            )

    async def resume_stream_with_action_result(
        self,
        callback: ChatActionCallbackRequest,
    ) -> AsyncGenerator[AgentStreamEvent, None]:
        """
        Resumes the conversation stream after the client executes an on-demand P2P action.
        Synthesizes the actual SDUI card, chains secondary tools if needed (e.g., professor contact search),
        and streams the final synthesized answer.
        """
        logger.info(
            f"[ACTION_RESUME_START] action_id={callback.action_id} "
            f"success={callback.success} session_id={callback.session_id} "
            f"query='{(callback.original_message or '')[:40]}'"
        )

        act_id_lower = callback.action_id.lower()
        is_browse_action = act_id_lower.startswith("act_browse_") or "starinu" in act_id_lower
        if is_browse_action:
            async for ev in self._resume_browse_action(callback):
                yield ev
            return
        if any(kw in act_id_lower for kw in ["timetable", "sreg", "tlsn"]):
            domain = "TIMETABLE"
        elif any(kw in act_id_lower for kw in ["grade", "mrks"]):
            domain = "GRADE"
        elif any(kw in act_id_lower for kw in ["lms", "assign", "course"]):
            domain = "LMS"
        elif any(kw in act_id_lower for kw in ["library", "lib", "seat"]):
            domain = "LIBRARY"
        else:
            domain = "PORTAL"

        domain_display_name = resolve_tool_display_name(domain, callback.action_id)

        # 1. Action execution failed on client/device
        if not callback.success:
            err_msg = callback.error_message or "학교 공식 시스템 연동 중 일시적인 오류가 발생했습니다."
            err_code_upper = str(callback.error_code or "").upper()
            logger.warning(f"[ACTION_RESUME_FAILED] action_id={callback.action_id} error={err_msg}")

            if err_code_upper in ("AUTH_REQUIRED", "NO_CREDENTIALS") or "로그인이 필요" in err_msg:
                yield AgentStreamEvent(
                    event_type="STATUS",
                    status_id=f"tool_{domain.lower()}",
                    status_title=f"{domain_display_name} 연동 필요",
                    status_category=domain,
                    status_state="completed",
                )
                auth_card = CardSynthesizer.synthesize_for_domain(
                    domain=domain,
                    data="AUTH_REQUIRED",
                    query=callback.original_message or "",
                )
                if auth_card:
                    yield AgentStreamEvent(event_type="CARD", card=auth_card)
                cb_ctx = callback.client_context or {}
                cb_is_app = bool(cb_ctx.get("isApp", False))
                auth_prompt_text = (
                    "포털 계정 연동이 필요합니다. 화면의 [포털 계정 연동하기] 버튼을 눌러 1회 연동을 완료한 뒤 다시 질문해 주세요."
                    if cb_is_app
                    else "포털 계정 연동이 필요합니다. 화면의 연동 카드 또는 상단 [포털 연동] 버튼을 눌러 연동을 완료한 뒤 다시 질문해 주세요."
                )
                yield AgentStreamEvent(
                    event_type="TOKEN",
                    content=auth_prompt_text,
                )
                yield AgentStreamEvent(event_type="DONE")
                return

            yield AgentStreamEvent(
                event_type="STATUS",
                status_id=f"tool_{domain.lower()}",
                status_title=f"{domain_display_name} 조회 실패",
                status_category=domain,
                status_state="failed",
            )

            fail_card = CardSynthesizer.synthesize_for_domain(
                domain=domain,
                data={"status": "FETCH_FAILED", "message": err_msg},
                query=callback.original_message or "",
            )
            if fail_card:
                yield AgentStreamEvent(event_type="CARD", card=fail_card)

            yield AgentStreamEvent(
                event_type="TOKEN",
                content=f"학교 시스템(ERP/포털) 연동 중 오류가 발생했습니다: {err_msg}\n잠시 후 다시 시도해 주세요.",
            )
            yield AgentStreamEvent(event_type="DONE")
            return

        # 2. Action execution succeeded -> Normalize SSV/JSON, Synthesize Card & Grounding
        raw_data = callback.data or {}
        data, parse_error = normalize_action_callback_data(domain, raw_data)
        if parse_error:
            logger.warning(f"[ACTION_RESUME_PARSE_FAILED] action_id={callback.action_id} domain={domain} error={parse_error}")
            yield AgentStreamEvent(
                event_type="STATUS",
                status_id=f"tool_{domain.lower()}",
                status_title=f"{domain_display_name} 조회 실패",
                status_category=domain,
                status_state="failed",
            )
            fail_card = CardSynthesizer.synthesize_for_domain(
                domain=domain,
                data={"status": "FETCH_FAILED", "message": parse_error},
                query=callback.original_message or "",
            )
            if fail_card:
                yield AgentStreamEvent(event_type="CARD", card=fail_card)
            yield AgentStreamEvent(
                event_type="TOKEN",
                content=f"{parse_error}\n포털 계정 연동 상태를 확인한 뒤 다시 시도해 주세요.",
            )
            yield AgentStreamEvent(event_type="DONE")
            return

        is_empty_data = False
        if domain == "TIMETABLE":
            raw_courses = data if isinstance(data, list) else (
                data.get("courses") or data.get("items") or data.get("timetable") or []
            ) if isinstance(data, dict) else []
            if not raw_courses:
                is_empty_data = True
        elif domain == "GRADE":
            sem_grades = data.get("semesterGrades", []) if isinstance(data, dict) else []
            crs_grades = data.get("courseGrades", []) if isinstance(data, dict) else []
            if not sem_grades and not crs_grades:
                is_empty_data = True
        elif domain == "LMS":
            events = data.get("events", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
            if not events:
                is_empty_data = True
        elif not data:
            is_empty_data = True

        status_title = f"{domain_display_name} 결과 없음" if is_empty_data else f"{domain_display_name} 확인 완료"

        yield AgentStreamEvent(
            event_type="STATUS",
            status_id=f"tool_{domain.lower()}",
            status_title=status_title,
            status_category=domain,
            status_state="completed",
        )

        cb_is_app = bool((callback.client_context or {}).get("isApp", False))
        card = CardSynthesizer.synthesize_for_domain(
            domain=domain,
            data=data,
            query=callback.original_message or "",
            is_app=cb_is_app,
        )
        if card:
            yield AgentStreamEvent(event_type="CARD", card=card)

        # Build domain summary for LLM grounding
        tool_summary_lines: List[str] = []
        advisor_name: Optional[str] = None
        clean_record: Optional[Dict[str, Any]] = None

        if domain == "TIMETABLE":
            tool_summary_lines.append("\n[학교 포털 수강신청 시간표 공식 데이터]:")
            raw_courses = data if isinstance(data, list) else (
                data.get("courses") or data.get("items") or data.get("timetable") or []
            ) if isinstance(data, dict) else []

            if raw_courses:
                for idx, c in enumerate(raw_courses):
                    if isinstance(c, dict):
                        c_name = c.get("courseName") or c.get("title") or c.get("subject") or "과목"
                        prof = c.get("professor") or c.get("profNm") or "미지정"
                        time_str = c.get("time") or c.get("classTime") or c.get("timeStr") or "시간미정"
                        room = c.get("classroom") or c.get("room") or c.get("timeRoom") or "강의실미정"
                        tool_summary_lines.append(f"- {c_name}: 담당교수={prof}, 시간={time_str}, 강의실={room}")
            else:
                tool_summary_lines.append("- 이번 학기 등록된 수강신청 내역이 없습니다.")

        elif domain == "GRADE":
            tool_summary_lines.append("\n[학교 종합정보시스템(ERP) 성적 공식 조회 데이터]:")
            if isinstance(data, dict):
                target_yy = data.get("targetYear", "")
                target_tm = data.get("targetSemester", "")
                sem_grades = data.get("semesterGrades") or []
                crs_grades = data.get("courseGrades") or []
                credit_sum = data.get("creditSummary") or {}

                target_courses = [
                    c for c in crs_grades
                    if (not target_yy or c.get("year") == target_yy)
                    and (not target_tm or c.get("semester") == target_tm)
                ]
                if target_yy and target_tm:
                    from app.core.ssv_parser import format_tm_gbn
                    term_label = f"{target_yy}년 {format_tm_gbn(target_tm)}"
                    if target_courses:
                        tool_summary_lines.append(f"- {term_label} 성적 공시 여부: 공시됨 ({len(target_courses)}과목)")
                    else:
                        tool_summary_lines.append(f"- {term_label} 성적 공시 여부: 아직 {term_label} 성적이 공시되지 않았습니다 (0과목).")

                if credit_sum:
                    tool_summary_lines.append(
                        f"- 누적 취득학점 요약: 총 {credit_sum.get('totalCredits', '0')}학점 "
                        f"(전공 {credit_sum.get('majorCredits', '0')}학점, 교양 {credit_sum.get('generalCredits', '0')}학점)"
                    )

                if sem_grades:
                    tool_summary_lines.append("- 최근 학기별 성적:")
                    for sg in sem_grades[-4:]:
                        tool_summary_lines.append(
                            f"  • {sg.get('semesterName')}: 신청 {sg.get('appliedCredits')}학점 / 취득 {sg.get('acquiredCredits')}학점, "
                            f"평점평균 {sg.get('averageScore')} (누적 평점 {sg.get('cumulativeAverageScore')})"
                        )

                display_courses = target_courses if target_courses else crs_grades[-10:]
                if display_courses:
                    tool_summary_lines.append("- 과목별 성적 내역:")
                    for cg in display_courses[:10]:
                        tool_summary_lines.append(
                            f"  • [{cg.get('semesterName')}] {cg.get('courseName')} ({cg.get('credits')}학점): "
                            f"등급 {cg.get('grade') or '-'} (평점 {cg.get('score') or '-'})"
                        )

                tool_summary_lines.append(
                    "- [응답 지침]: 위 공식 성적 조회 데이터를 바탕으로 이번 학기 성적 공시 여부와 성적 내역을 직접 안내하세요. "
                    "절대로 '성적 조회를 지원하지 않습니다'라고 답하지 마세요."
                )

        elif domain == "PORTAL":
            if isinstance(data, dict):
                clean_record = sanitize_academic_record(data)
                advisor_name = (
                    clean_record.get("advisor")
                    or data.get("advisorProfessorName")
                    or data.get("advisor")
                    or data.get("profNm")
                )
                tool_summary_lines.append(build_anonymized_academic_summary(clean_record))
            else:
                tool_summary_lines.append("\n[학교 종합정보시스템(ERP) 학적 기본 데이터]:")
                tool_summary_lines.append(f"- 데이터: {sanitize_text(str(data))}")

        elif domain == "LMS":
            tool_summary_lines.append("\n[이러닝(LMS) 과제 및 강의 데이터]:")
            events = data.get("events", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
            for ev in events[:5]:
                if isinstance(ev, dict):
                    ev_name = ev.get("name") or ev.get("fullname") or "과제"
                    tool_summary_lines.append(f"- 과제/일정: {ev_name}")

        orig_query = callback.original_message or ""
        is_contact_query = any(kw in orig_query for kw in ["연락처", "전화번호", "전화", "연구실", "번호", "이메일", "메일", "교수님", "교수", "담임교수", "지도교수", "과사", "사무실", "찾아줘"])
        is_regulation_query = any(
            kw in orig_query
            for kw in [
                "졸업요건", "졸업 요건", "졸업기준", "졸업 기준", "졸업학점", "졸업 학점",
                "졸업 가능", "졸업가능", "졸업논문", "졸업시험", "조기졸업",
                "복수전공", "부전공", "연계전공", "전과", "학칙", "규정",
                "휴학", "복학", "제적", "학사경고", "재수강", "이수학점",
                "교양", "전공필수", "전필", "전선",
            ]
        )

        # 3-A. Multi-Hop Chaining: Regulation/Graduation query -> INUChat Knowledge RAG with anonymized context
        if domain == "PORTAL" and is_regulation_query and clean_record:
            inuchat_tool = tool_registry.get_tool("inuai_knowledge_search")
            if inuchat_tool and hasattr(inuchat_tool, "stream_execute"):
                ac_parts = []
                if clean_record.get("entryYear"):
                    ac_parts.append(f"입학연도={clean_record['entryYear']}학번")
                if clean_record.get("departmentName"):
                    ac_parts.append(f"학과={clean_record['departmentName']}")
                if clean_record.get("enrollmentStatus"):
                    ac_parts.append(f"학적상태={clean_record['enrollmentStatus']}")
                if clean_record.get("acquiredCredits"):
                    ac_parts.append(f"취득학점={clean_record['acquiredCredits']}학점")
                if clean_record.get("gradeAverage"):
                    ac_parts.append(f"평점평균={clean_record['gradeAverage']}")

                clean_q = sanitize_text(orig_query)
                inu_question = (
                    f"{clean_q}\n\n[비식별 학적 참고정보: {', '.join(ac_parts)}]"
                    if ac_parts
                    else clean_q
                )
                dept_label = clean_record.get("departmentName") or "소속 학과"
                entry_label = f"{clean_record['entryYear']}학번" if clean_record.get("entryYear") else ""
                status_prefix = f"{dept_label} {entry_label}".strip()

                logger.info(f"[MULTI_HOP_CHAIN] Chaining PORTAL -> inuai_knowledge_search ({status_prefix})")
                yield AgentStreamEvent(
                    event_type="STATUS",
                    status_id="inuchat_chain_search",
                    status_title=f"{status_prefix} 학칙·졸업요건 지식베이스 검색 중...",
                    status_category="INU_AI_KNOWLEDGE",
                    status_state="running",
                )

                tokens_emitted = 0
                try:
                    async for token, is_done, full_acc, citations in inuchat_tool.stream_execute({"question": inu_question}):
                        if token:
                            tokens_emitted += 1
                            yield AgentStreamEvent(event_type="TOKEN", content=token)
                        if is_done:
                            yield AgentStreamEvent(
                                event_type="STATUS",
                                status_id="inuchat_chain_search",
                                status_title=f"{status_prefix} 학칙·졸업요건 지식베이스 확인 완료",
                                status_category="INU_AI_KNOWLEDGE",
                                status_state="completed",
                            )
                            if citations:
                                cit_card = CardSynthesizer.synthesize_for_domain(
                                    domain="INU_AI_KNOWLEDGE",
                                    data={"citations": citations, "rag_answer": full_acc},
                                    query=orig_query,
                                )
                                if cit_card:
                                    yield AgentStreamEvent(event_type="CARD", card=cit_card)
                    if tokens_emitted > 0:
                        yield AgentStreamEvent(event_type="DONE")
                        return
                except Exception as ex:
                    logger.warning(f"Error chaining PORTAL -> inuai_knowledge_search: {ex}")
                    yield AgentStreamEvent(
                        event_type="STATUS",
                        status_id="inuchat_chain_search",
                        status_title="학칙·졸업요건 지식베이스 조회 실패",
                        status_category="INU_AI_KNOWLEDGE",
                        status_state="failed",
                    )

        # 3. Multi-Hop Chaining: Contact query + Advisor Professor found
        if is_contact_query and advisor_name:
            logger.info(f"[MULTI_HOP_CHAIN] Chaining to api_directory for advisor '{advisor_name}'")
            yield AgentStreamEvent(
                event_type="STATUS",
                status_id="contact_chain_search",
                status_title=f"{advisor_name} 교수님 교내 연락처 및 연구실 조회 중...",
                status_category="DIRECTORY",
                status_state="running",
            )

            dir_tool = tool_registry.get_tool("api_searchDirectory") or tool_registry.get_tool("api_getDirectory") or tool_registry.get_tool("api_directory")
            contacts = []
            if dir_tool:
                try:
                    dir_res = await dir_tool.execute(
                        {"query": advisor_name},
                        {"client": callback.client, "auth": "", "authorization": "", "query": advisor_name},
                    )
                    dir_card = CardSynthesizer.synthesize_for_domain(
                        domain="DIRECTORY",
                        tool_name=dir_tool.name,
                        data=dir_res,
                        query=orig_query,
                    )
                    if dir_card:
                        yield AgentStreamEvent(event_type="CARD", card=dir_card)

                    if isinstance(dir_res, dict) and "error" not in dir_res:
                        contacts = (
                            dir_res.get("contents")
                            or dir_res.get("items")
                            or dir_res.get("contacts")
                            or (dir_res.get("data", {}).get("contents") if isinstance(dir_res.get("data"), dict) else [])
                            or (dir_res.get("data") if isinstance(dir_res.get("data"), list) else [])
                            or []
                        )
                    elif isinstance(dir_res, list):
                        contacts = dir_res

                    tool_summary_lines.append(f"\n[교내 전화번호부 {advisor_name} 교수님 연락처 검색 결과]:")
                    if contacts:
                        for c in contacts[:3]:
                            if isinstance(c, dict):
                                c_name = c.get("name") or advisor_name
                                c_dept = c.get("detailAffiliation") or c.get("affiliation") or c.get("dept") or c.get("department") or ""
                                c_tel = c.get("phoneNumber") or c.get("officePhoneNumber") or c.get("telephone") or c.get("phone") or c.get("tel") or "전화번호 미등록"
                                c_email = c.get("email") or ""
                                c_pos = c.get("position") or "교수"
                                c_duties = c.get("duties") or ""
                                c_loc = c.get("officeLocation") or c.get("location") or c.get("room") or ""
                                line = f"- {c_name} {c_pos} ({c_dept}): 📞 {c_tel}" + (f", ✉️ {c_email}" if c_email else "") + (f", 위치: {c_loc}" if c_loc else "")
                                if c_duties:
                                    d_first = c_duties.split("\n")[0]
                                    line += f" ({d_first})"
                                tool_summary_lines.append(line)
                        chain_status_title = f"{advisor_name} 교수님 연락처 확인 완료"
                        chain_status_state = "completed"
                    else:
                        tool_summary_lines.append(f"- {advisor_name} 교수님의 공식 등록 연락처가 교내 전화번호부 DB에 확인되지 않았습니다.")
                        chain_status_title = f"{advisor_name} 교수님 연락처 결과 없음"
                        chain_status_state = "empty"

                    yield AgentStreamEvent(
                        event_type="STATUS",
                        status_id="contact_chain_search",
                        status_title=chain_status_title,
                        status_category="DIRECTORY",
                        status_state=chain_status_state,
                    )
                except Exception as ex:
                    logger.warning(f"Error running chained api_directory: {ex}")
                    yield AgentStreamEvent(
                        event_type="STATUS",
                        status_id="contact_chain_search",
                        status_title=f"{advisor_name} 교수님 전화번호부 조회 실패",
                        status_category="DIRECTORY",
                        status_state="failed",
                    )

            # Fallback: If telephone directory had no results or failed, actively chain to Unified Search!
            if not contacts:
                search_tool = (
                    tool_registry.get_tool("api_unifiedSearch")
                    or tool_registry.get_tool("api_search")
                    or tool_registry.get_tool("unifiedSearch")
                )
                if search_tool:
                    yield AgentStreamEvent(
                        event_type="STATUS",
                        status_id="contact_chain_unified",
                        status_title=f"전화번호부 미등록으로 전 도메인 통합 검색({advisor_name}) 대체 탐색 중...",
                        status_category="SEARCH",
                        status_state="running",
                    )
                    try:
                        s_res = await search_tool.execute(
                            {"q": advisor_name, "query": advisor_name},
                            {"client": callback.client, "auth": "", "authorization": ""},
                        )
                        if isinstance(s_res, dict) and "error" not in s_res and s_res:
                            tool_summary_lines.append(f"\n[인천대학교 전 도메인 통합 검색 대체 결과 ({advisor_name})]:")
                            s_summary = s_res.get("summary") or ""
                            if s_summary:
                                tool_summary_lines.append(s_summary)
                            else:
                                s_data = s_res.get("data") or s_res
                                tool_summary_lines.append(json.dumps(s_data, ensure_ascii=False)[:1000])
                            yield AgentStreamEvent(
                                event_type="STATUS",
                                status_id="contact_chain_unified",
                                status_title=f"전 도메인 통합 검색({advisor_name}) 확인 완료",
                                status_category="SEARCH",
                                status_state="completed",
                            )
                    except Exception as s_ex:
                        logger.warning(f"Error running chained unified search: {s_ex}")

        # 4. Final LLM Response Synthesis Stream
        tool_summary_text = "\n".join(tool_summary_lines)
        cb_is_app = bool((callback.client_context or {}).get("isApp", False))
        system_prompt = get_system_prompt_for_client(
            callback.client, tool_summary=tool_summary_text, is_app=cb_is_app
        )

        synthesis_messages: List[Dict[str, Any]] = [
            {"role": "system", "content": system_prompt}
        ]

        if callback.history:
            for h in callback.history[-6:]:
                role = getattr(h, "role", None) or (h.get("role") if isinstance(h, dict) else "user")
                content = getattr(h, "content", None) or (h.get("content") if isinstance(h, dict) else "")
                if content:
                    clean_role = "assistant" if role == "assistant" else "user"
                    synthesis_messages.append({"role": clean_role, "content": content})

        synthesis_messages.append({
            "role": "user",
            "content": orig_query or "학교 시스템에서 조회된 내역을 친절하게 안내해줘."
        })

        try:
            tokens_emitted = 0
            async for token in llm_client.stream_chat(messages=synthesis_messages):
                tokens_emitted += 1
                yield AgentStreamEvent(event_type="TOKEN", content=token)
            if tokens_emitted == 0:
                yield AgentStreamEvent(
                    event_type="TOKEN",
                    content="학교 시스템 데이터 조회를 완료하였습니다.",
                )
            yield AgentStreamEvent(event_type="DONE")
        except Exception as e:
            logger.error(f"[ACTION_RESUME_ERROR] Synthesis error: {e}", exc_info=True)
            yield AgentStreamEvent(event_type="ERROR", error=str(e))

    @staticmethod
    def _format_browse_snapshot(raw_snapshot: Any) -> str:
        """
        Format a BROWSER_SNAPSHOT payload so page body text always precedes links
        and never gets truncated away when a page has many navigation links.
        """
        if isinstance(raw_snapshot, dict) and ("text" in raw_snapshot or "links" in raw_snapshot):
            parts: List[str] = []
            url = str(raw_snapshot.get("url") or "").strip()
            title = str(raw_snapshot.get("title") or "").strip()
            if url:
                parts.append(f"URL: {url}")
            if title:
                parts.append(f"Title: {title}")

            body_text = str(raw_snapshot.get("text") or "").strip()
            if body_text:
                lines = [ln.strip() for ln in body_text.splitlines() if ln.strip()]
                cleaned_body = "\n".join(lines)[:4500]
                parts.append(f"[페이지 본문]\n{cleaned_body}")

            raw_links = raw_snapshot.get("links")
            if isinstance(raw_links, list) and raw_links:
                seen_urls = set()
                link_lines: List[str] = []
                for lk in raw_links:
                    if not isinstance(lk, dict):
                        continue
                    lk_url = str(lk.get("url") or "").strip()
                    lk_text = str(lk.get("text") or "").strip()
                    if not lk_url or lk_url in seen_urls:
                        continue
                    seen_urls.add(lk_url)
                    link_lines.append(f"- {lk_text or '(링크)'}: {lk_url}")
                    if len(link_lines) >= 35:
                        break
                if link_lines:
                    links_block = "\n".join(link_lines)[:2000]
                    parts.append(f"[주요 링크]\n{links_block}")

            formatted = "\n\n".join(parts)
        elif isinstance(raw_snapshot, (dict, list)):
            formatted = json.dumps(raw_snapshot, ensure_ascii=False)[:6500]
        else:
            formatted = str(raw_snapshot)[:6500]

        sanitized = sanitize_text(formatted)
        sanitized = re.sub(r"\b(?:19|20)\d{7}\b", "[학번 마스킹]", sanitized)
        sanitized = re.sub(
            r"([가-힣]{2,4})\s*(?:\([^)]{1,15}\))?\s*님(?=\s*(?:환영|안녕|로그아웃|마이페이지|\||$))",
            "[사용자]님",
            sanitized,
        )
        return sanitized[:6500]

    async def _resume_browse_action(
        self,
        callback: ChatActionCallbackRequest,
    ) -> AsyncGenerator[AgentStreamEvent, None]:
        """
        Resumes a suspended multi-hop campus browse flow after the client returns a BROWSER_SNAPSHOT.
        Supports further autonomous hops (up to hop 3) or final grounded synthesis.
        """
        status_id = "tool_campus_browse"
        if not callback.success:
            err_msg = callback.error_message or "학교 웹사이트 백그라운드 탐색 중 오류가 발생했습니다."
            err_code_upper = str(callback.error_code or "").upper()
            if err_code_upper in ("AUTH_REQUIRED", "NO_CREDENTIALS") or "로그인이 필요" in err_msg or "연동이 필요" in err_msg:
                yield AgentStreamEvent(
                    event_type="STATUS",
                    status_id=status_id,
                    status_title="인천대학교 통합 로그인 필요",
                    status_category="CAMPUS_BROWSE",
                    status_state="completed",
                )
                auth_card = CardSynthesizer.synthesize_for_domain(
                    domain="PORTAL",
                    data="AUTH_REQUIRED",
                    query=callback.original_message or "",
                )
                if auth_card:
                    yield AgentStreamEvent(event_type="CARD", card=auth_card)
                cb_ctx = callback.client_context or {}
                cb_is_app = bool(cb_ctx.get("isApp", False))
                auth_prompt_text = (
                    "포털 계정 연동이 필요합니다. 화면의 [포털 계정 연동하기] 버튼을 눌러 1회 연동을 완료한 뒤 다시 질문해 주세요."
                    if cb_is_app
                    else "포털 계정 연동이 필요합니다. 화면의 연동 카드 또는 상단 [포털 연동] 버튼을 눌러 연동을 완료한 뒤 다시 질문해 주세요."
                )
                yield AgentStreamEvent(
                    event_type="TOKEN",
                    content=auth_prompt_text,
                )
                yield AgentStreamEvent(event_type="DONE")
                return

            yield AgentStreamEvent(
                event_type="STATUS",
                status_id=status_id,
                status_title="사이트 백그라운드 탐색 실패",
                status_category="CAMPUS_BROWSE",
                status_state="failed",
            )
            yield AgentStreamEvent(
                event_type="TOKEN",
                content=f"웹페이지 탐색 중 오류가 발생했습니다: {err_msg}",
            )
            yield AgentStreamEvent(event_type="DONE")
            return

        yield AgentStreamEvent(
            event_type="STATUS",
            status_id=status_id,
            status_title="백그라운드 페이지 스냅샷 수신 완료",
            status_category="CAMPUS_BROWSE",
            status_state="completed",
        )

        raw_snapshot = callback.data if callback.data is not None else {}
        sanitized_snapshot = self._format_browse_snapshot(raw_snapshot)

        saved_state: Optional[Dict[str, Any]] = None
        if callback.session_id:
            saved_state = await action_session_store.load(callback.session_id, callback.action_id)
            if saved_state:
                await action_session_store.delete(callback.session_id, callback.action_id)

        orig_query = (
            (saved_state or {}).get("original_message")
            or callback.original_message
            or "수집된 학교 웹페이지 정보를 요약해줘."
        )
        prior_summary_raw = str((saved_state or {}).get("tool_summary_text") or "")
        prior_summary = "\n".join(
            line for line in prior_summary_raw.splitlines()
            if "[CAMPUS_BROWSE_DISPATCHED]" not in line
        ).strip()
        visited_urls: List[str] = list((saved_state or {}).get("visited_urls") or [])
        current_hop: int = int((saved_state or {}).get("hop") or 1)
        accumulated_summary = f"{prior_summary}\n[단말기 백그라운드 탐색 스냅샷]:\n{sanitized_snapshot}\n"

        if saved_state and isinstance(saved_state.get("messages"), list) and current_hop < 3:
            messages: List[Dict[str, Any]] = list(saved_state["messages"])
            # Attach snapshot to the last tool_call_id if present, otherwise append as user observation
            last_tc_id = None
            for msg in reversed(messages):
                if isinstance(msg, dict) and msg.get("role") == "assistant" and msg.get("tool_calls"):
                    last_tc_id = msg["tool_calls"][-1].get("id")
                    break
            if last_tc_id:
                messages.append({
                    "role": "tool",
                    "tool_call_id": last_tc_id,
                    "name": "campus_client_browse",
                    "content": sanitized_snapshot,
                })
            else:
                messages.append({
                    "role": "user",
                    "content": f"[단말기 탐색 결과]:\n{sanitized_snapshot}",
                })

            messages.append({
                "role": "system",
                "content": (
                    "현재 스냅샷이 메인 화면/메뉴 목록이고 실제 개별 프로그램이나 게시글 데이터가 아직 없다면, "
                    "링크 목록(links)만 안내하고 멈추지 말고 가장 관련 있는 세부 페이지 URL을 골라 "
                    "`campus_client_browse`를 한 번 더 호출하세요."
                ),
            })

            browse_tools = [
                t for t in [
                    tool_registry.get_tool("lookup_campus_sites"),
                    tool_registry.get_tool("campus_web_fetch"),
                    tool_registry.get_tool("campus_client_browse"),
                ] if t is not None
            ]
            openai_tools = [t.get_schema() for t in browse_tools]

            max_continue_hops = 3 - current_hop
            for step in range(max_continue_hops):
                response = None
                try:
                    response = await llm_client.chat_with_tools(
                        messages=messages,
                        tools=openai_tools,
                        tool_choice="auto",
                        temperature=0.1,
                    )
                except Exception as ex:
                    logger.warning(f"[BROWSE_RESUME] chat_with_tools failed at step {step}: {ex}")
                    break

                if not response:
                    break
                thought = response.get("thought") or ""
                if thought:
                    yield AgentStreamEvent(event_type="THINKING", thinking=thought)

                tool_calls = response.get("tool_calls") or []
                if not tool_calls and step == 0 and current_hop == 1 and isinstance(raw_snapshot, dict):
                    snap_url = str(raw_snapshot.get("url") or "").lower()
                    snap_links = raw_snapshot.get("links") or []
                    if "starinu.inu.ac.kr/index.do" in snap_url and isinstance(snap_links, list):
                        q_low = orig_query.lower()
                        if "자율" in q_low:
                            preferred_tokens = ["outsi", "자율비교과"]
                        elif "소그룹" in q_low or "스터디" in q_low:
                            preferred_tokens = ["strcri", "소그룹"]
                        elif "동아리" in q_low:
                            preferred_tokens = ["club", "동아리"]
                        elif "마일리지" in q_low or "유니포인트" in q_low:
                            preferred_tokens = ["mileage", "point", "마일리지", "유니포인트", "imng"]
                        else:
                            preferred_tokens = [
                                "icmpnsbjt", "비교과신청", "nsbjtpgm", "findicmp",
                                "aply", "list", "board", "교내비교과", "imng",
                            ]

                        target_link_url = None
                        for allow_static_html in (False, True):
                            for tok in preferred_tokens:
                                for lk in snap_links:
                                    if not isinstance(lk, dict):
                                        continue
                                    lk_url = str(lk.get("url") or "")
                                    lk_text = str(lk.get("text") or "").lower()
                                    if not lk_url or lk_url in visited_urls:
                                        continue
                                    if not allow_static_html and "/ptfol/html/" in lk_url.lower():
                                        continue
                                    if tok in lk_url.lower() or tok in lk_text:
                                        target_link_url = lk_url
                                        break
                                if target_link_url:
                                    break
                            if target_link_url:
                                break

                        if target_link_url:
                            from uuid import uuid4
                            yield AgentStreamEvent(
                                event_type="THINKING",
                                thinking="STARinU 메인 화면에서 실제 비교과 프로그램 목록 페이지로 한 단계 더 진입합니다.",
                            )
                            tool_calls = [{
                                "id": f"call_auto_starinu_hop2_{uuid4().hex[:6]}",
                                "type": "function",
                                "function": {
                                    "name": "campus_client_browse",
                                    "arguments": {
                                        "url": target_link_url,
                                        "goal": orig_query,
                                    },
                                },
                            }]

                if not tool_calls:
                    break

                raw_msg = response.get("raw_message") or {
                    "role": "assistant",
                    "content": response.get("content") or "",
                    "tool_calls": tool_calls,
                }
                messages.append(raw_msg)

                dispatched_next = False
                for tc in tool_calls:
                    tc_id = tc.get("id")
                    fn = tc.get("function", {})
                    fn_name = fn.get("name", "")
                    fn_args = fn.get("arguments", {})
                    if isinstance(fn_args, str):
                        try:
                            fn_args = json.loads(fn_args)
                        except Exception:
                            fn_args = {}

                    target_tool = tool_registry.get_tool(fn_name)
                    if not target_tool:
                        messages.append({
                            "role": "tool",
                            "tool_call_id": tc_id,
                            "name": fn_name,
                            "content": json.dumps({"error": f"Tool {fn_name} not found"}, ensure_ascii=False),
                        })
                        continue

                    if isinstance(target_tool, CampusClientBrowseTool):
                        next_url = str((fn_args or {}).get("url") or "").strip()
                        next_goal = str((fn_args or {}).get("goal") or "세부 페이지 확인").strip()
                        instr = await target_tool.execute({"url": next_url, "goal": next_goal}, {})
                        if isinstance(instr, dict) and "error" in instr:
                            messages.append({
                                "role": "tool",
                                "tool_call_id": tc_id,
                                "name": fn_name,
                                "content": json.dumps(instr, ensure_ascii=False),
                            })
                            continue

                        from uuid import uuid4
                        next_session_id = callback.session_id or f"sess_{uuid4().hex[:8]}"
                        instr.session_id = next_session_id
                        if next_url:
                            visited_urls.append(next_url)

                        await action_session_store.save(
                            session_id=next_session_id,
                            action_id=instr.action_id,
                            state={
                                "original_message": orig_query,
                                "messages": messages,
                                "hop": current_hop + step + 1,
                                "visited_urls": visited_urls,
                                "tool_summary_text": accumulated_summary,
                                "client": callback.client,
                                "client_context": (saved_state or {}).get("client_context") or {},
                            },
                        )
                        yield AgentStreamEvent(event_type="ACTION_REQUIRED", action=instr)
                        yield AgentStreamEvent(event_type="DONE")
                        dispatched_next = True
                        break

                    # Execute server-side browse/directory tools inline
                    res = await target_tool.execute(fn_args or {}, {"client": callback.client})
                    res_str = json.dumps(res, ensure_ascii=False)[:3500]
                    accumulated_summary += f"\n[{target_tool.name} 결과]:\n{res_str}\n"
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "name": fn_name,
                        "content": res_str,
                    })

                if dispatched_next:
                    return

        cb_is_app = bool((callback.client_context or (saved_state or {}).get("client_context") or {}).get("isApp", False))
        accumulated_summary += (
            "\n⚠️ 최종 답변 지침: 백그라운드 탐색은 이미 완료되었습니다. "
            "'확인 중입니다', '잠시만 기다려 주세요' 같은 진행형 문구를 절대 출력하지 말고, "
            "수집된 스냅샷의 실제 데이터와 링크를 바탕으로 바로 답변하세요.\n"
        )
        system_prompt = get_system_prompt_for_client(
            callback.client, tool_summary=accumulated_summary, is_app=cb_is_app
        )
        synthesis_messages: List[Dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        if callback.history:
            for h in callback.history[-6:]:
                role = getattr(h, "role", None) or (h.get("role") if isinstance(h, dict) else "user")
                content = getattr(h, "content", None) or (h.get("content") if isinstance(h, dict) else "")
                if content:
                    synthesis_messages.append({
                        "role": "assistant" if role == "assistant" else "user",
                        "content": content,
                    })
        synthesis_messages.append({"role": "user", "content": orig_query})

        try:
            tokens_emitted = 0
            async for token in llm_client.stream_chat(messages=synthesis_messages):
                tokens_emitted += 1
                yield AgentStreamEvent(event_type="TOKEN", content=token)
            if tokens_emitted == 0:
                yield AgentStreamEvent(
                    event_type="TOKEN",
                    content="수집된 페이지 정보를 바탕으로 안내를 완료했습니다.",
                )
            yield AgentStreamEvent(event_type="DONE")
        except Exception as e:
            logger.error(f"[BROWSE_RESUME_ERROR] Synthesis error: {e}", exc_info=True)
            yield AgentStreamEvent(event_type="ERROR", error=str(e))


orchestrator = AgentOrchestrator()

