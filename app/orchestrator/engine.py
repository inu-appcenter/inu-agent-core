"""
Core Agent Orchestration Engine (Facade)
Coordinates tool selection, ReAct execution loop, action callback resume, and final response streaming.
"""
from dataclasses import dataclass, field
from datetime import datetime
import json
import re
from typing import Any, AsyncGenerator, Dict, List, Optional, Set, Tuple
from uuid import uuid4

from app.core.anonymizer import sanitize_text
from app.core.auth_token import TOKEN_KEYS
from app.core.errors import safe_stream_error
from app.core.logging import logger
from app.llm.client import llm_client
from app.llm.schemas import AgentStreamEvent, ChatActionCallbackRequest, ChatRequest
from app.orchestrator.action_resume import (
    format_browse_snapshot,
    resume_browse_action,
    resume_stream_with_action_result,
)
from app.orchestrator.card_synthesizer import CardSynthesizer
from app.orchestrator.drill_down import DrillDownEvaluator
from app.orchestrator.executors.client_action import prepare_client_action_instruction
from app.orchestrator.executors.dispatcher import tool_executor
from app.orchestrator.prompts import (
    classify_out_of_scope,
    get_current_semester,
    get_out_of_scope_refusal_message,
    get_system_prompt_for_client,
    get_tool_orchestration_prompt,
)
from app.orchestrator.router import AgentRouter, DynamicBusMatcher
from app.orchestrator.session_store import action_session_store
from app.orchestrator.shared import (
    append_history_messages,
    format_academic_context_suffix,
    is_contact_query,
    is_syllabus_download_query,
    stream_llm_synthesis,
)
from app.orchestrator.tool_display import resolve_tool_display_name
from app.orchestrator.tool_selection import (
    build_exec_context,
    resolve_tool_for_call,
    select_candidate_tools,
)
from app.tools.base import BaseTool
from app.tools.coercer import COMMON_COURSE_ALIASES, KOREAN_DEPARTMENTS
from app.tools.registry import tool_registry

__all__ = [
    "AgentOrchestrator",
    "orchestrator",
    "resolve_tool_display_name",
    "llm_client",
]

_OTHER_CAMPUS_DOMAINS = frozenset({
    "BUS", "CAFETERIA", "TIMETABLE", "WEATHER", "LIBRARY", "DIRECTORY", "CAMPUS_WATCH",
    "REMINDER", "DAILY_BRIEF", "KEYWORD", "SETTINGS",
})


@dataclass
class _OrchestrationState:
    executed_categories: Set[str] = field(default_factory=set)
    executed_tool_names: Set[str] = field(default_factory=set)
    emitted_cards: Set[str] = field(default_factory=set)
    emitted_actions: Set[str] = field(default_factory=set)
    tool_summary_text: str = ""
    academic_data_dict: Dict[str, Any] = field(default_factory=dict)
    inuchat_rag_data: Any = None
    dispatched_browse_meta: Optional[Dict[str, Any]] = None
    visited_browse_urls: List[str] = field(default_factory=list)
    executed_tool_signatures: Set[str] = field(default_factory=set)
    successful_search_queries: Set[str] = field(default_factory=set)
    failed_tool_categories: Dict[str, str] = field(default_factory=dict)
    empty_directory_queries: Set[str] = field(default_factory=set)
    empty_tool_categories: Dict[str, str] = field(default_factory=dict)
    directory_found_results: bool = False


def _deduplicate_tool_calls(
    tool_calls: List[Dict[str, Any]],
    state: _OrchestrationState,
) -> Optional[List[Dict[str, Any]]]:
    all_repeated = all(
        f"{tc.get('function', {}).get('name', '')}:{json.dumps(tc.get('function', {}).get('arguments', {}), sort_keys=True)}"
        in state.executed_tool_signatures
        for tc in tool_calls
    )
    if all_repeated:
        return None

    filtered: List[Dict[str, Any]] = []
    for tc in tool_calls:
        fn = tc.get("function", {})
        fn_name = fn.get("name", "")
        fn_args = fn.get("arguments", {})
        sig = f"{fn_name}:{json.dumps(fn_args, sort_keys=True)}"
        target_t = tool_registry.get_tool(fn_name)
        is_search = target_t and (target_t.category == "SEARCH" or "unifiedsearch" in target_t.name.lower())
        q_arg = fn_args.get("q", "") if isinstance(fn_args, dict) else ""
        if is_search and q_arg in state.successful_search_queries:
            logger.info(f"Skipping redundant search call for already satisfied query '{q_arg}'")
            continue
        filtered.append(tc)
        state.executed_tool_signatures.add(sig)
    return filtered or None


def _is_pure_inuchat_fastpath(
    tool_calls: List[Dict[str, Any]],
    message: str,
    executed_categories: Set[str],
) -> bool:
    if len(tool_calls) != 1:
        return False
    single_fn = tool_calls[0].get("function", {}).get("name", "")
    single_fn_lower = single_fn.lower().replace("-", "_")
    single_tool = tool_registry.get_tool(single_fn)
    is_single_inuchat = (
        (single_tool is not None and single_tool.category.upper() == "INU_AI_KNOWLEDGE")
        or any(k in single_fn_lower for k in ("inuchat", "knowledge", "regulation"))
    )
    has_composite_kw = any(kw in message for kw in ("학식", "식단", "버스", "시간표", "날씨", "열람실", "좌석"))
    return is_single_inuchat and not executed_categories.intersection(_OTHER_CAMPUS_DOMAINS) and not has_composite_kw


def _followup_academic_and_course(
    request: ChatRequest,
    state: _OrchestrationState,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    msg = request.message
    advisor_name = state.academic_data_dict.get("advisor") or state.academic_data_dict.get("advisorProfessorName")
    if not advisor_name and request.client_context:
        acad_disp = request.client_context.get("academicDisplay")
        if isinstance(acad_disp, dict):
            advisor_name = acad_disp.get("advisorProfessorName") or acad_disp.get("profNm")

    if is_contact_query(msg) and advisor_name and "DIRECTORY" not in state.executed_categories and "api_directory" not in state.executed_tool_names:
        if tool_registry.get_tool("api_directory"):
            logger.info(f"Deterministic Multi-Hop: Chaining to api_directory for advisor '{advisor_name}'")
            return (
                [{"id": f"call_auto_dir_{uuid4().hex[:6]}", "type": "function", "function": {"name": "api_directory", "arguments": {"query": advisor_name}}}],
                f"학적 정보에서 확인된 지도교수({advisor_name} 교수님)의 연락처 및 연구실 정보를 확인하기 위해 교내 전화번호부(api_directory)를 조회합니다.",
            )

    is_syllabus_query = not is_syllabus_download_query(msg) and any(
        kw in msg for kw in ("강의계획서", "실라버스", "수업계획", "주차별", "평가비율", "평가 비율", "수업 계획", "교재")
    )
    target_cid = state.academic_data_dict.get("courseOfferingId")
    if is_syllabus_query and target_cid and "api_getSyllabus" not in state.executed_tool_names:
        s_tool = tool_registry.get_tool("api_getSyllabus")
        if s_tool:
            logger.info(f"Deterministic Multi-Hop: Chaining to api_getSyllabus for courseOfferingId '{target_cid}'")
            return (
                [{"id": f"call_auto_syllabus_{uuid4().hex[:6]}", "type": "function", "function": {"name": s_tool.name, "arguments": {"courseOfferingId": int(target_cid)}}}],
                f"개설 강의 정보에서 확인된 교과목(강좌 ID: {target_cid})의 상세 강의계획서(평가 비율, 주차별 계획)를 조회하기 위해 {s_tool.name}을 호출합니다.",
            )

    if any(kw in msg for kw in ("개설과목", "개설 과목", "개설강의", "수업 뭐", "강의 뭐", "열렸어", "열려", "과목 목록")) and "api_getCourseOfferings" not in state.executed_tool_names:
        course_tool = tool_registry.get_tool("api_getCourseOfferings") or tool_registry.get_tool("api_course_offerings")
        if course_tool:
            args_to_chain: Dict[str, Any] = {}
            for canon, aliases in KOREAN_DEPARTMENTS.items():
                if any(a in msg for a in [canon] + aliases):
                    args_to_chain["deptName"] = canon
                    break
            prof_m = re.search(r"([가-힣]{2,4})\s*(?:교수님|교수|선생님)", msg)
            if prof_m:
                args_to_chain["keyword"] = prof_m.group(1)
            else:
                for alias, canon_title in COMMON_COURSE_ALIASES.items():
                    if alias in msg:
                        args_to_chain["keyword"] = canon_title
                        break
            logger.info(f"Deterministic Multi-Hop: Chaining to {course_tool.name} with args={args_to_chain}")
            return (
                [{"id": f"call_auto_course_{uuid4().hex[:6]}", "type": "function", "function": {"name": course_tool.name, "arguments": args_to_chain}}],
                f"사용자가 문의한 개설 과목/수업 목록을 조회하기 위해 {course_tool.name}을 호출합니다.",
            )
    return [], None


def _followup_search_fallback(
    msg: str,
    state: _OrchestrationState,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    if "SEARCH" in state.failed_tool_categories and "NOTICE" not in state.executed_categories and "api_notice" not in state.executed_tool_names:
        notice_tool = tool_registry.get_tool("api_notice") or tool_registry.get_tool("notice") or tool_registry.get_tool("action_portal_search_notices")
        if notice_tool:
            search_q = state.failed_tool_categories.get("SEARCH") or msg
            clean_q = AgentRouter._clean_entity_query(search_q) or search_q
            return (
                [{"id": f"call_auto_notice_{uuid4().hex[:6]}", "type": "function", "function": {"name": notice_tool.name, "arguments": {"query": clean_q}}}],
                f"통합 검색 서버 응답 지연으로 인해, 학교 공지사항 검색({notice_tool.name})을 통해 '{clean_q}' 관련 정보를 대체 조회합니다.",
            )

    if (
        ("DIRECTORY" in state.executed_categories or "api_directory" in state.executed_tool_names or any("directory" in n.lower() or "contact" in n.lower() for n in state.executed_tool_names))
        and (state.empty_directory_queries or "DIRECTORY" in state.failed_tool_categories)
        and "SEARCH" not in state.executed_categories
    ):
        search_tools = tool_registry.get_tools_by_category("SEARCH")
        search_tool = search_tools[0] if search_tools else (
            tool_registry.get_tool("api_unifiedSearch") or tool_registry.get_tool("api_unified_search") or tool_registry.get_tool("unifiedSearch") or tool_registry.get_tool("unified_search")
        )
        if search_tool:
            fallback_q = (list(state.empty_directory_queries)[0] if state.empty_directory_queries else None) or state.failed_tool_categories.get("DIRECTORY") or msg
            clean_q = AgentRouter._clean_entity_query(fallback_q) or fallback_q
            return (
                [{"id": f"call_auto_search_{uuid4().hex[:6]}", "type": "function", "function": {"name": search_tool.name, "arguments": {"q": clean_q, "query": clean_q}}}],
                f"교내 전화번호부에서 '{clean_q}' 관련 연락처가 확인되지 않거나 조회에 실패하여, 인천대학교 전 도메인 고도화 통합 검색({search_tool.name})을 통해 학교 공식 웹페이지 및 부서 안내에서 연락처와 위치를 추가 탐색합니다.",
            )

    fallback_cats = ("COURSE", "NOTICE", "SCHEDULE", "CLUB", "LOST_PROPERTY", "TIMETABLE_GAP", "INTIP")
    if any(cat in state.failed_tool_categories or cat in state.empty_tool_categories for cat in fallback_cats) and "SEARCH" not in state.executed_categories:
        search_tools = tool_registry.get_tools_by_category("SEARCH")
        search_tool = search_tools[0] if search_tools else (
            tool_registry.get_tool("api_unified_search") or tool_registry.get_tool("unifiedSearch") or tool_registry.get_tool("unified_search")
        )
        if search_tool:
            hit_cat = next(c for c in fallback_cats if c in state.failed_tool_categories or c in state.empty_tool_categories)
            fallback_q = state.failed_tool_categories.get(hit_cat) or state.empty_tool_categories.get(hit_cat) or msg
            clean_q = AgentRouter._clean_entity_query(fallback_q) or fallback_q
            if hit_cat == "COURSE":
                thinking_msg = f"개설 강의 직접 조회에 실패하거나 결과가 없어, 인천대학교 전 도메인 고도화 통합 검색({search_tool.name})을 통해 '{clean_q}' 관련 개설 강의 및 수업 정보를 대체 탐색합니다."
                search_args = {"q": clean_q, "query": clean_q, "tab": "COURSE"}
            else:
                thinking_msg = f"해당 분야({hit_cat})에서 결과를 찾지 못해, 인천대학교 전 도메인 고도화 통합 검색({search_tool.name})을 통해 '{clean_q}' 관련 정보를 추가 탐색합니다."
                search_args = {"q": clean_q, "query": clean_q}
            return ([{"id": f"call_auto_search_{uuid4().hex[:6]}", "type": "function", "function": {"name": search_tool.name, "arguments": search_args}}], thinking_msg)
    return [], None


async def _followup_composite_campus(
    msg: str,
    state: _OrchestrationState,
    has_action_runner: bool,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    q_lower = msg.lower()
    is_bus_query = any(kw in msg for kw in ("버스", "인천대입구", "정류장", "노선", "순환", "배차", "도착"))
    is_site_menu = (
        any(kw in q_lower for kw in ("신청 메뉴", "사이트 메뉴", "페이지 메뉴", "starinu", "스타인유"))
        and not any(kw in msg for kw in ("학식", "식단", "밥", "식당", "조식", "중식", "석식", "아침", "점심", "저녁"))
    )
    is_caf_query = not is_site_menu and (
        any(kw in msg for kw in ("학식", "식단", "메뉴", "밥", "식당", "조식", "중식", "석식"))
        or (any(kw in msg for kw in ("점심", "저녁", "아침")) and any(kw in msg for kw in ("먹", "나와", "뭐 나와", "식사")))
    )
    is_weather_query = any(kw in msg for kw in ("날씨", "미세먼지", "기온", "온도", "비 와", "우산"))

    if is_bus_query and "BUS" not in state.executed_categories and not any("bus" in n.lower() for n in state.executed_tool_names):
        bus_tools = tool_registry.get_tools_by_category("BUS")
        bus_tool = next((t for t in bus_tools if "arrival" in t.name.lower()), bus_tools[0] if bus_tools else None)
        bus_tool = bus_tool or tool_registry.get_tool("api_getBusArrivals") or tool_registry.get_tool("getBusArrivals")
        if bus_tool:
            bstop_id, stop_name, _, _ = await DynamicBusMatcher.resolve_stop_and_routes(msg)
            resolved_stop = stop_name or "인천대입구역 방면"
            return (
                [{"id": f"call_auto_bus_{uuid4().hex[:6]}", "type": "function", "function": {"name": bus_tool.name, "arguments": {"bstopId": bstop_id or "164000395"}}}],
                f"사용자의 복합 질문에 포함된 {resolved_stop} 버스 실시간 도착 정보를 확인하기 위해 {bus_tool.name}을 호출합니다.",
            )

    if is_caf_query and "CAFETERIA" not in state.executed_categories and not any("cafeteria" in n.lower() for n in state.executed_tool_names):
        caf_tools = tool_registry.get_tools_by_category("CAFETERIA")
        caf_tool = caf_tools[0] if caf_tools else (tool_registry.get_tool("api_getCafeteriaMenu") or tool_registry.get_tool("getCafeteriaMenu"))
        if caf_tool:
            return (
                [{"id": f"call_auto_caf_{uuid4().hex[:6]}", "type": "function", "function": {"name": caf_tool.name, "arguments": {"cafeteria": "학생식당"}}}],
                f"사용자의 복합 질문에 포함된 학식 식단 정보를 확인하기 위해 {caf_tool.name}을 호출합니다.",
            )

    if is_weather_query and "WEATHER" not in state.executed_categories and not any("weather" in n.lower() for n in state.executed_tool_names):
        w_tools = tool_registry.get_tools_by_category("WEATHER")
        w_tool = w_tools[0] if w_tools else tool_registry.get_tool("api_getWeather")
        if w_tool:
            return (
                [{"id": f"call_auto_weather_{uuid4().hex[:6]}", "type": "function", "function": {"name": w_tool.name, "arguments": {}}}],
                f"사용자의 복합 질문에 포함된 캠퍼스 날씨 정보를 확인하기 위해 {w_tool.name}을 호출합니다.",
            )

    if (
        has_action_runner
        and any(kw in q_lower for kw in ("starinu", "스타인유", "비교과", "마일리지", "유니포인트", "자율비교과", "핵심역량", "6c"))
        and "campus_client_browse" not in state.executed_tool_names
        and "CAMPUS_BROWSE" not in state.executed_categories
    ):
        browse_tool = tool_registry.get_tool("campus_client_browse")
        if browse_tool:
            return (
                [{"id": f"call_auto_starinu_{uuid4().hex[:6]}", "type": "function", "function": {"name": browse_tool.name, "arguments": {"url": "https://starinu.inu.ac.kr/index.do?paramStart=paramStart", "goal": msg}}}],
                "일반 공지 검색만으로는 STARinU 실시간 모집 목록과 개인 정보를 확인할 수 없어, 단말기 백그라운드 브라우저로 STARinU 사이트를 직접 탐색합니다.",
            )
    return [], None


async def _build_deterministic_followup(
    request: ChatRequest,
    state: _OrchestrationState,
    has_action_runner: bool,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    calls, thought = _followup_academic_and_course(request, state)
    if calls:
        return calls, thought
    calls, thought = _followup_search_fallback(request.message, state)
    if calls:
        return calls, thought
    return await _followup_composite_campus(request.message, state, has_action_runner)


class AgentOrchestrator:
    """레거시 /api/v1/chat/* 엔드포인트용 오케스트레이터 파사드."""

    async def _prepare_client_action_instruction(
        self, action_tool, tool_args, request: ChatRequest, exec_context: Dict[str, Any]
    ):
        return await prepare_client_action_instruction(action_tool, tool_args, request, exec_context)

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
        """하위 호환용 래퍼: 공유 ToolExecutor로 위임한다."""
        async for item in tool_executor.execute_tool(
            tool=tool,
            tool_args=tool_args,
            request=request,
            exec_context=exec_context,
            emitted_cards=emitted_cards,
            emitted_actions=emitted_actions,
            academic_context=academic_context,
        ):
            yield item

    @staticmethod
    def _format_browse_snapshot(raw_snapshot: Any) -> str:
        return format_browse_snapshot(raw_snapshot)

    async def resume_stream_with_action_result(
        self, callback: ChatActionCallbackRequest
    ) -> AsyncGenerator[AgentStreamEvent, None]:
        async for ev in resume_stream_with_action_result(callback):
            yield ev

    async def _resume_browse_action(
        self, callback: ChatActionCallbackRequest
    ) -> AsyncGenerator[AgentStreamEvent, None]:
        async for ev in resume_browse_action(callback):
            yield ev

    async def _call_llm_step(
        self,
        messages: List[Dict[str, Any]],
        openai_tools: List[Dict[str, Any]],
        hop: int,
    ) -> AsyncGenerator[Tuple[Optional[AgentStreamEvent], Optional[Dict[str, Any]], bool], None]:
        response = None
        streamed_any_thought = False
        is_mocked_chat = type(llm_client.chat_with_tools).__module__.startswith("unittest.mock")
        if is_mocked_chat:
            try:
                response = await llm_client.chat_with_tools(
                    messages=messages, tools=openai_tools, tool_choice="auto", temperature=0.1
                )
            except Exception as ex:
                logger.warning(f"Mocked tool calling failed: {ex}")
                yield None, None, False
                return
        else:
            try:
                async for event_type, data in llm_client.stream_chat_with_tools(
                    messages=messages, tools=openai_tools, tool_choice="auto", temperature=0.1
                ):
                    if event_type == "thinking_chunk" and data:
                        streamed_any_thought = True
                        yield AgentStreamEvent(event_type="THINKING", thinking=data), None, True
                    elif event_type == "done":
                        response = data
            except Exception as ex:
                logger.warning(f"LLM streaming tool calling step {hop + 1} failed: {ex}. Trying non-streaming fallback...")
                try:
                    response = await llm_client.chat_with_tools(
                        messages=messages, tools=openai_tools, tool_choice="auto", temperature=0.1
                    )
                except Exception as fb_ex:
                    logger.warning(f"Fallback also failed: {fb_ex}")
                    yield None, None, False
                    return
        yield None, response, streamed_any_thought

    async def _run_tool_call_item(
        self,
        tc: Dict[str, Any],
        request: ChatRequest,
        exec_context: Dict[str, Any],
        messages: List[Dict[str, Any]],
        state: _OrchestrationState,
        hop: int,
    ) -> AsyncGenerator[AgentStreamEvent, None]:
        tc_id = tc.get("id")
        fn = tc.get("function", {})
        fn_name = fn.get("name", "")
        fn_args = fn.get("arguments", {})

        target_tool = resolve_tool_for_call(fn_name, request)
        if not target_tool:
            logger.warning(f"Tool {fn_name} not found in registry")
            messages.append({
                "role": "tool", "tool_call_id": tc_id, "name": fn_name,
                "content": json.dumps({"error": f"Tool {fn_name} not found"}, ensure_ascii=False),
            })
            return

        tool_obs = ""
        last_tool_raw = None
        async for res_tuple in self._execute_tool(
            tool=target_tool, tool_args=fn_args, request=request, exec_context=exec_context,
            emitted_cards=state.emitted_cards, emitted_actions=state.emitted_actions,
            academic_context=state.academic_data_dict,
        ):
            event, summary, ac_data, rag_data = res_tuple[0], res_tuple[1], res_tuple[2], res_tuple[3]
            raw_data = res_tuple[4] if len(res_tuple) > 4 else None

            if event:
                yield event
                if getattr(event, "event_type", None) == "STATUS":
                    st_state = getattr(event, "status_state", None)
                    q_val = str((fn_args or {}).get("query") or (fn_args or {}).get("q") or request.message)
                    cat = target_tool.category.upper()
                    if st_state == "failed":
                        state.failed_tool_categories[cat] = q_val
                        if cat == "DIRECTORY":
                            state.empty_directory_queries.add(q_val)
                    elif st_state == "empty":
                        state.empty_tool_categories[cat] = q_val
                        if cat == "DIRECTORY":
                            state.empty_directory_queries.add(q_val)
                    elif st_state == "completed" and cat == "DIRECTORY":
                        state.directory_found_results = True
            if summary:
                state.tool_summary_text += summary
                tool_obs += summary
            if ac_data:
                state.academic_data_dict.update(ac_data)
            if rag_data:
                state.inuchat_rag_data = rag_data
            if raw_data:
                last_tool_raw = raw_data
                if isinstance(raw_data, dict) and raw_data.get("_browse_action_dispatched"):
                    state.dispatched_browse_meta = raw_data
                    if raw_data.get("url"):
                        state.visited_browse_urls.append(str(raw_data["url"]))

        state.executed_categories.add(target_tool.category.upper())
        state.executed_tool_names.add(target_tool.name)
        if (target_tool.category == "SEARCH" or "unifiedsearch" in target_tool.name.lower()) and "총 0건" not in tool_obs:
            q_val = fn_args.get("q", "") if isinstance(fn_args, dict) else ""
            if q_val:
                state.successful_search_queries.add(q_val)

        if (
            target_tool.category in ("SEARCH", "NOTICE", "COURSE")
            or "search" in target_tool.name.lower()
            or "notice" in target_tool.name.lower()
        ) and DrillDownEvaluator.should_drill_down(request.message, target_tool.name, hop):
            top_candidates = DrillDownEvaluator.extract_top_candidates(
                tool_name=target_tool.name, tool_category=target_tool.category,
                raw_data=last_tool_raw if last_tool_raw is not None else {}, max_k=3,
            )
            if top_candidates:
                candidate_titles = ", ".join(t[2] for t in top_candidates[:2])
                yield AgentStreamEvent(
                    event_type="THINKING",
                    thinking=f"검색 결과에서 확인된 주요 항목({candidate_titles} 등 {len(top_candidates)}건)의 세부 본문 및 신청 기준을 심층 확인하기 위해 세부 정보를 병렬 조회합니다.",
                )
                detail_docs = await DrillDownEvaluator.fetch_details_in_parallel(top_candidates, exec_context)
                if detail_docs:
                    drill_summary = DrillDownEvaluator.format_drill_down_summary(detail_docs)
                    state.tool_summary_text += drill_summary
                    tool_obs += drill_summary

        if not tool_obs:
            tool_obs = json.dumps(
                state.academic_data_dict if target_tool.category == "PORTAL" else {"status": "success"},
                ensure_ascii=False,
            )
        messages.append({"role": "tool", "tool_call_id": tc_id, "name": fn_name, "content": tool_obs})

    async def _stream_inuchat_passthrough(
        self, request: ChatRequest, state: _OrchestrationState
    ) -> AsyncGenerator[Tuple[Optional[AgentStreamEvent], bool], None]:
        """순수 학칙 질의 시 INUChat 스트림을 직접 중계하고, 실행 완료 여부를 함께 반환한다."""
        cached_answer = str(state.inuchat_rag_data.get("rag_answer") or "").strip() if isinstance(state.inuchat_rag_data, dict) else ""
        if cached_answer:
            yield AgentStreamEvent(event_type="THINKING", thinking="인천대학교 공식 학칙 및 졸업 규정 지식베이스의 정확한 내용을 전달합니다."), False
            yield AgentStreamEvent(event_type="TOKEN", content=cached_answer), False
            cached_citations = state.inuchat_rag_data.get("citations") or [] if isinstance(state.inuchat_rag_data, dict) else []
            if cached_citations and "INU_AI_KNOWLEDGE" not in state.emitted_cards:
                card = CardSynthesizer.synthesize_for_domain(
                    domain="INU_AI_KNOWLEDGE",
                    data={"citations": cached_citations, "rag_answer": cached_answer},
                    query=request.message,
                )
                if card:
                    state.emitted_cards.add("INU_AI_KNOWLEDGE")
                    yield AgentStreamEvent(event_type="CARD", card=card), False
            yield AgentStreamEvent(event_type="DONE"), True
            return

        inuchat_tool = next((t for t in tool_registry.list_tools() if t.category.upper() == "INU_AI_KNOWLEDGE"), None)
        if not inuchat_tool or not hasattr(inuchat_tool, "stream_execute"):
            yield None, False
            return

        logger.info("Executing INUChat Direct Pass-through (Pure Academic/Regulation query)")
        yield AgentStreamEvent(event_type="THINKING", thinking="인천대학교 공식 학칙 및 졸업 규정 지식베이스의 정확한 내용을 전달합니다."), False
        yield AgentStreamEvent(
            event_type="STATUS", status_id="tool_inuchat",
            status_title="인천대학교 학칙·규정 지식베이스 검색 중...",
            status_category="INU_AI_KNOWLEDGE", status_state="running",
        ), False

        inu_question = sanitize_text(request.message) + format_academic_context_suffix(state.academic_data_dict)
        tokens_emitted = 0
        async for token, is_done, full_acc, citations in inuchat_tool.stream_execute(
            {"question": inu_question}, context={"history": request.history, "session_id": request.session_id}
        ):
            if token:
                tokens_emitted += 1
                yield AgentStreamEvent(event_type="TOKEN", content=token), False
            if is_done:
                yield AgentStreamEvent(
                    event_type="STATUS", status_id="tool_inuchat",
                    status_title="인천대학교 학칙·규정 지식베이스 확인 완료",
                    status_category="INU_AI_KNOWLEDGE", status_state="completed",
                ), False
                if citations and "INU_AI_KNOWLEDGE" not in state.emitted_cards:
                    card = CardSynthesizer.synthesize_for_domain(
                        domain="INU_AI_KNOWLEDGE",
                        data={"citations": citations, "rag_answer": full_acc},
                        query=request.message,
                    )
                    if card:
                        state.emitted_cards.add("INU_AI_KNOWLEDGE")
                        yield AgentStreamEvent(event_type="CARD", card=card), False
        if tokens_emitted == 0:
            yield AgentStreamEvent(event_type="TOKEN", content="인천대학교 공식 학사 규정 지식베이스 조회를 완료하였습니다."), False
        yield AgentStreamEvent(event_type="DONE"), True

    async def _run_react_loop(
        self,
        request: ChatRequest,
        exec_context: Dict[str, Any],
        messages: List[Dict[str, Any]],
        openai_tools: List[Dict[str, Any]],
        state: _OrchestrationState,
        has_action_runner: bool,
    ) -> AsyncGenerator[AgentStreamEvent, None]:
        client_ctx = request.client_context or {}
        for hop in range(4):
            response = None
            streamed_any_thought = False
            async for ev, resp, streamed in self._call_llm_step(messages, openai_tools, hop):
                if ev:
                    yield ev
                if resp is not None:
                    response = resp
                if streamed:
                    streamed_any_thought = True
            if not response:
                break

            thought = response.get("thought") or ""
            content = response.get("content") or ""
            tool_calls = response.get("tool_calls") or []
            logger.info(f"[REACT_HOP_{hop + 1}] thought='{thought[:80]}...' tool_calls={[tc.get('function', {}).get('name') for tc in tool_calls]}")
            if thought and not streamed_any_thought:
                yield AgentStreamEvent(event_type="THINKING", thinking=thought)

            if not tool_calls:
                tool_calls, followup_thought = await _build_deterministic_followup(request, state, has_action_runner)
                if followup_thought:
                    yield AgentStreamEvent(event_type="THINKING", thinking=followup_thought)
                if not tool_calls:
                    break

            filtered_calls = _deduplicate_tool_calls(tool_calls, state)
            if not filtered_calls:
                logger.info(f"ReAct Loop break at hop {hop + 1}: duplicate or redundant tool calls.")
                break
            tool_calls = filtered_calls

            if _is_pure_inuchat_fastpath(tool_calls, request.message, state.executed_categories):
                state.executed_categories.add("INU_AI_KNOWLEDGE")
                logger.info("Fast-path: Pure INU_AI_KNOWLEDGE selected. Skipping execute() and streaming directly.")
                break

            messages.append(response.get("raw_message") or {"role": "assistant", "content": content, "tool_calls": tool_calls})
            for tc in tool_calls:
                async for ev in self._run_tool_call_item(tc, request, exec_context, messages, state, hop):
                    yield ev

            if state.directory_found_results and is_contact_query(request.message):
                logger.info("Multi-hop contact lookup found results in Directory. Proceeding to synthesis.")
                break

            if state.dispatched_browse_meta and state.dispatched_browse_meta.get("session_id") and state.dispatched_browse_meta.get("action_id"):
                safe_ctx = {k: v for k, v in client_ctx.items() if k not in TOKEN_KEYS}
                await action_session_store.save(
                    session_id=str(state.dispatched_browse_meta["session_id"]),
                    action_id=str(state.dispatched_browse_meta["action_id"]),
                    state={
                        "original_message": request.message, "messages": messages, "hop": hop + 1,
                        "visited_urls": state.visited_browse_urls, "tool_summary_text": state.tool_summary_text,
                        "client": request.client, "client_context": safe_ctx,
                    },
                )
                break

            if has_action_runner and any(c != "TIMETABLE" for c in state.emitted_actions):
                logger.info(f"P2P action(s) {list(state.emitted_actions)} dispatched. Breaking ReAct loop.")
                break

    async def _emit_final_response(
        self,
        request: ChatRequest,
        state: _OrchestrationState,
        candidate_tools: List[BaseTool],
        *,
        is_app: bool,
        has_action_runner: bool,
    ) -> AsyncGenerator[AgentStreamEvent, None]:
        has_other_campus = bool(state.executed_categories.intersection(_OTHER_CAMPUS_DOMAINS))
        has_inuchat = "INU_AI_KNOWLEDGE" in state.executed_categories or state.inuchat_rag_data is not None
        if has_inuchat and not has_other_campus:
            completed = False
            async for ev, done_flag in self._stream_inuchat_passthrough(request, state):
                if ev:
                    yield ev
                if done_flag:
                    completed = True
            if completed:
                return

        action_wait_cats = [c for c in state.emitted_actions if c != "TIMETABLE"]
        if has_action_runner and action_wait_cats:
            yield AgentStreamEvent(
                event_type="STATUS", status_id="p2p_action_waiting",
                status_title="단말기 보안 영역에서 학교 공식 시스템 데이터를 안전하게 확인 중입니다...",
                status_category=action_wait_cats[0], status_state="running",
            )
            yield AgentStreamEvent(
                event_type="TOKEN",
                content="🔒 단말기 보안 영역(P2P)에서 학교 공식 시스템과 안전하게 통신하여 최신 학적 데이터를 확인하고 있습니다. 잠시만 기다려 주세요...",
            )
            yield AgentStreamEvent(event_type="DONE")
            return

        additional_guideline = ""
        if has_inuchat:
            additional_guideline = (
                "\n\n[INUChat 학사 규정 답변 우선 및 온전한 보존 지침]:\n"
                "학사 규정, 졸업 요건, 학칙에 관한 내용은 [인천대학교 공식 학칙/규정 지식베이스]의 내용을 주 축(Core Grounding)으로 삼아 "
                "절대로 임의 축소하거나 왜곡하지 말고 최대한 원문 내용을 사용자에게 손상 없이 전달하세요. "
                "함께 조회된 다른 도구(학식, 버스 등)의 추가적인 팩트는 자연스럽게 곁들여서 하나의 친절하고 완성된 답변으로 작성하세요."
            )
        final_system_prompt = get_system_prompt_for_client(
            request.client, tool_summary=state.tool_summary_text, is_app=is_app
        ) + additional_guideline
        synthesis_messages: List[Dict[str, Any]] = [{"role": "system", "content": final_system_prompt}]
        append_history_messages(synthesis_messages, request.history)
        synthesis_messages.append({"role": "user", "content": request.message})

        had_error = False
        async for ev in stream_llm_synthesis(
            synthesis_messages,
            empty_fallback_text="조회된 정보를 확인하였으나 세부 안내 문장을 생성하지 못했습니다. 질문을 다시 한번 입력해 주세요.",
            error_log_prefix="[AGENT_ERROR]",
            emit_done=False,
        ):
            if ev.event_type == "ERROR":
                had_error = True
            yield ev
        if had_error:
            return

        client_ctx = request.client_context or {}
        if client_ctx.get("debug") or client_ctx.get("show_debug"):
            yield AgentStreamEvent(
                event_type="DEBUG",
                debug={
                    "query": request.message, "client": request.client,
                    "semester": get_current_semester(datetime.now()),
                    "candidate_tools": [t.name for t in candidate_tools],
                    "executed_tools": list(state.executed_tool_names),
                    "executed_categories": list(state.executed_categories),
                    "dispatched_actions": list(state.emitted_actions),
                    "emitted_cards": list(state.emitted_cards),
                    "grounding_data_length": len(state.tool_summary_text),
                    "has_grounded_data": bool(state.tool_summary_text.strip()),
                },
            )
        if client_ctx.get("show_debug_footer"):
            yield AgentStreamEvent(
                event_type="TOKEN",
                content=(
                    f"\n\n---\n`[DEBUG TRACE]`\n"
                    f"- **도구 후보군**: {', '.join(t.name for t in candidate_tools)}\n"
                    f"- **실행된 도구**: {', '.join(state.executed_tool_names) or '없음'}\n"
                    f"- **조회 데이터 수신**: {'성공 (데이터 있음)' if state.tool_summary_text.strip() else '없음 (0건 또는 미조회)'}\n"
                ),
            )
        yield AgentStreamEvent(event_type="DONE")

    async def run_stream(self, request: ChatRequest) -> AsyncGenerator[AgentStreamEvent, None]:
        """Execute streaming chat with Native OpenAI Tool Calling, ReAct chaining, and SDUI card synthesis."""
        out_of_scope_reason = classify_out_of_scope(request.message)
        if out_of_scope_reason is not None:
            logger.info(f"Out-of-scope question detected ({out_of_scope_reason}): '{request.message[:30]}...' -> streaming refusal.")
            yield AgentStreamEvent(event_type="TOKEN", content=get_out_of_scope_refusal_message(out_of_scope_reason))
            yield AgentStreamEvent(event_type="DONE")
            return

        try:
            exec_context, clean_token, is_app, has_action_runner = build_exec_context(request)
            candidate_tools = await select_candidate_tools(
                request, clean_token=clean_token, is_app=is_app, has_action_runner=has_action_runner
            )
            client_ctx = request.client_context or {}
            portal_meta = client_ctx.get("portal") if isinstance(client_ctx.get("portal"), dict) else {}
            logger.info(
                f"[AGENT_START] client={request.client} query='{request.message[:60]}' "
                f"auth={bool(clean_token)} portal_linked={portal_meta.get('linked')} context_keys={list(client_ctx.keys())}"
            )

            openai_tools = [t.get_schema() for t in candidate_tools]
            messages: List[Dict[str, Any]] = [{"role": "system", "content": get_tool_orchestration_prompt(request.client)}]
            append_history_messages(messages, request.history)
            messages.append({"role": "user", "content": request.message})

            state = _OrchestrationState()
            async for ev in self._run_react_loop(
                request, exec_context, messages, openai_tools, state, has_action_runner
            ):
                yield ev

            async for ev in self._emit_final_response(
                request, state, candidate_tools, is_app=is_app, has_action_runner=has_action_runner
            ):
                yield ev
        except Exception as exc:
            logger.error(f"[AGENT_ERROR] Error in orchestrator stream: {exc}", exc_info=True)
            yield AgentStreamEvent(event_type="ERROR", error=safe_stream_error(exc))


orchestrator = AgentOrchestrator()
