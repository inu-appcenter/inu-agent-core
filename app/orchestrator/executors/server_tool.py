"""
서버 OpenAPI / Direct / MCP 도구 및 INUChat RAG 도구 실행기
(Case B: Server/MCP Tools, Case C: INUChat Knowledge RAG)
"""
import json
import re
from typing import Any, AsyncGenerator, Dict, Optional, Tuple

from app.core.anonymizer import sanitize_text
from app.core.logging import logger
from app.llm.schemas import AgentStreamEvent, ChatRequest
from app.orchestrator.card_synthesizer import CardSynthesizer
from app.orchestrator.router import AgentRouter, DynamicBusMatcher
from app.orchestrator.serializer import GenericMcpDataSerializer
from app.orchestrator.shared import format_academic_context_suffix
from app.tools.base import BaseTool
from app.tools.coercer import SchemaCoercer


def _status_event(tool_id: str, title: str, category: str, state: str) -> AgentStreamEvent:
    return AgentStreamEvent(
        event_type="STATUS",
        status_id=tool_id,
        status_title=title,
        status_category=category,
        status_state=state,
    )


def _resolve_directory_args(
    final_args: Dict[str, Any],
    request: ChatRequest,
    academic_context: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    curr_q = str(final_args.get("query") or "").strip()
    if not curr_q or AgentRouter._is_generic_contact_term(curr_q):
        resolved_name = None
        if academic_context and isinstance(academic_context, dict):
            resolved_name = (
                academic_context.get("advisor")
                or academic_context.get("advisorProfessorName")
                or academic_context.get("departmentName")
            )
        if not resolved_name and request.client_context:
            acad_disp = request.client_context.get("academicDisplay")
            if isinstance(acad_disp, dict):
                resolved_name = (
                    acad_disp.get("advisorProfessorName")
                    or acad_disp.get("profNm")
                    or acad_disp.get("departmentName")
                )
        if not resolved_name and request.history:
            name_pattern = re.compile(r"([가-힣]{2,4})\s*(?:교수님|교수|선생님)")
            for h in reversed(request.history[-6:]):
                content = getattr(h, "content", None) or (h.get("content") if isinstance(h, dict) else "")
                if content:
                    matches = name_pattern.findall(content)
                    if matches:
                        resolved_name = matches[-1]
                        break
        if resolved_name:
            final_args["query"] = resolved_name
    if final_args.get("query"):
        final_args["query"] = AgentRouter._clean_entity_query(str(final_args["query"]))
    return final_args


_AUTH_401_RE = re.compile(r"(?:status(?:\s*code)?\s*[:=]?\s*401|\b401\s+unauthorized\b)", re.I)


def _handle_tool_error_result(
    tool: BaseTool,
    res: Dict[str, Any],
    request: ChatRequest,
    emitted_cards: set,
    tool_display_name: str,
    tt_tool: bool,
    *,
    has_intip_token: bool = True,
) -> Tuple[str, str, str, Optional[AgentStreamEvent]]:
    err_msg = res.get("error", "알 수 없는 통신 오류")
    is_val_err = res.get("is_validation_error") or ("올바르지 않습니다" in err_msg or "파라미터" in err_msg)
    auth_domain_tool = tool.category in ("REMINDER", "DAILY_BRIEF", "KEYWORD", "SETTINGS", "AGENT_SELF", "CAMPUS_WATCH")
    is_auth_err = (
        not (tt_tool or tool.category == "TIMETABLE")
        and (
            bool(res.get("auth_required"))
            or (
                auth_domain_tool
                and (
                    res.get("status_code") == 401
                    or bool(_AUTH_401_RE.search(str(err_msg)))
                    or "unauthorized" in str(err_msg).lower()
                )
            )
        )
    )
    if is_val_err:
        return (
            "failed",
            f"{tool_display_name} 입력값 오류",
            (
                "\n[도구 입력 형식 오류 (Tool Parameter Error)]:\n"
                f"서버 반환 메시지: {err_msg}\n"
                "💡 [자가 수정(Self-Correction) 지침]: 도구 파라미터가 유효하지 않아 호출에 실패했습니다. "
                "위 오류 메시지와 도구 스키마(inputSchema)의 허용 값/형식을 확인하고, 올바른 값으로 즉시 수정하여 도구를 다시 호출하세요.\n"
            ),
            None,
        )

    if is_auth_err:
        card_ev = None
        if tool.category not in emitted_cards:
            auth_card = CardSynthesizer.synthesize_for_domain(
                domain=tool.category, tool_name=tool.name, data={"status_code": 401}, query=request.message
            )
            if auth_card:
                emitted_cards.add(tool.category)
                card_ev = AgentStreamEvent(event_type="CARD", card=auth_card)
        return (
            "completed",
            f"{tool_display_name} 로그인 필요",
            (
                f"\n[인증 필요 (401 Unauthorized)]: {tool_display_name} 기능은 로그인이 필요합니다.\n"
                "⚠️ 핵심 응답 지침: 현재 로그인되어 있지 않아 해당 개인화 기능을 사용할 수 없습니다. "
                "일시적 통신 지연이나 미지원 기능으로 오안내하지 말고, 로그인 후 이용할 수 있음을 안내하세요.\n"
            ),
            card_ev,
        )

    if tt_tool or tool.category == "TIMETABLE":
        tt_is_app = bool((request.client_context or {}).get("isApp", False))
        tt_guidance = (
            "💡 지침: 학생에게 오늘 예정된 수업이 없거나 시간표가 등록되지 않았음을 친절히 안내하고, '인팁 앱의 [시간표] 탭에서 이번 학기 시간표를 추가하거나 확인할 수 있어요'라고 안내하세요.\n"
            if tt_is_app
            else "💡 지침: 학생에게 오늘 예정된 수업이 없거나 포털에 등록된 수강신청 내역이 없음을 안내하세요. 웹 환경에서는 모바일 앱 전용 시간표 탭을 안내하지 마세요.\n"
        )
        tt_auth = (
            "- 인증이 실패했습니다(status 401): 학생의 인팁 로그인이 만료됐을 수 있습니다.\n"
            if has_intip_token and (res.get("status_code") == 401 or bool(_AUTH_401_RE.search(str(err_msg))))
            else ""
        )
        card_ev = None
        if "TIMETABLE" not in emitted_cards:
            fb_card = CardSynthesizer.synthesize_for_domain(
                domain="TIMETABLE", tool_name=tool.name, data=None, query=request.message, is_app=tt_is_app
            )
            if fb_card:
                emitted_cards.add("TIMETABLE")
                card_ev = AgentStreamEvent(event_type="CARD", card=fb_card)
        return (
            "empty",
            f"{tool_display_name} 결과 없음",
            (
                "\n[INTIP 인팁 시간표 조회 결과]:\n"
                "- 오늘 등록된 수업/강의 일정이 없습니다 (또는 인팁 앱에 시간표가 등록되어 있지 않습니다).\n"
                + tt_auth
                + tt_guidance
                + "⚠️ 최우선 복합 질의 지침: 사용자가 함께 질문한 다른 내용(예: 버스 도착 정보, 학식, 날씨, 공지 등)이 있다면 절대로 포기하지 말고 해당 도구를 계속 호출하여 정상적으로 안내를 완료하세요!\n"
            ),
            card_ev,
        )

    return (
        "failed",
        f"{tool_display_name} 조회 실패 ({err_msg})",
        (
            f"\n[시스템 오류 고지]: {tool_display_name} 조회 중 일시적인 교내 서버 응답 지연 또는 오류({err_msg})가 발생하여 실시간 정보를 가져오지 못했습니다.\n"
            "⚠️ 핵심 응답 지침: 절대로 임의의 가상 정보(식단 메뉴, 버스 도착 시간, 전화번호, 시간표 등)를 지어내지 말고, "
            "'현재 교내 시스템 일시 오류로 실시간 정보를 불러오지 못했습니다. 잠시 후 다시 시도해 주세요'라고 사실대로 사용자에게 안내하세요.\n"
            "⚠️ 최우선 복합 질의 지침: 해당 도구의 실패로 인해 사용자가 함께 질문한 다른 독립적인 질문(예: 버스 도착 정보, 식단, 날씨, 공지 등)의 조회를 절대로 포기하거나 함께 중단하지 마십시오! "
            "실패한 도구에 대해서만 오류 사실을 안내하고, 사용자가 함께 요청한 나머지 질문에 대해서는 반드시 해당 도구(예: 버스 도착 정보 조회 등)를 끝까지 호출하여 정상적으로 답변을 완료해야 합니다.\n"
        ),
        None,
    )


async def execute_server_tool(
    tool: BaseTool,
    tool_args: Dict[str, Any],
    request: ChatRequest,
    exec_context: Dict[str, Any],
    emitted_cards: set,
    academic_context: Optional[Dict[str, Any]],
    tool_id: str,
    tool_display_name: str,
    tt_tool: bool,
) -> AsyncGenerator[Tuple[Any, ...], None]:
    """Case B: 서버 OpenAPI / Direct / MCP 도구를 실행하고 직렬화·카드를 생성한다."""
    yield (_status_event(tool_id, f"{tool_display_name} 조회 중...", tool.category, "running"), "", None, None)

    final_args = dict(tool_args or {})
    if tool.category == "DIRECTORY":
        final_args = _resolve_directory_args(final_args, request, academic_context)

    bus_meta = None
    if tool.category == "BUS":
        user_stop = str(final_args.get("bstopId") or final_args.get("stop_name") or final_args.get("stopName") or "").strip()
        bstop_id, stop_name, tab_name, valid_routes = await DynamicBusMatcher.resolve_stop_and_routes(
            request.message, user_stop if user_stop and not user_stop.isdigit() else None
        )
        if bstop_id:
            final_args["bstopId"] = bstop_id
        bus_meta = {"validRoutes": valid_routes, "stopName": stop_name, "tabName": tab_name}

    schema_params = (
        getattr(tool, "input_schema", None)
        or getattr(tool, "parameters_schema", None)
        or (tool.get_schema().get("function", {}).get("parameters") if hasattr(tool, "get_schema") else {})
        or {}
    )
    server_args = {k: final_args[k] for k in getattr(tool, "server_injected_args", ()) if k in final_args}
    final_args = SchemaCoercer.coerce(schema_params, final_args)
    final_args.update(server_args)

    summary_out = ""
    ac_data_out: Dict[str, Any] = {}
    tool_data = None
    status_state = "completed"
    status_title = f"{tool_display_name} 확인 완료"
    client_ctx = request.client_context or {}

    try:
        res = None
        if tool.category == "TIMETABLE" or tt_tool:
            ctx_tt = (
                client_ctx.get("studentTimetable")
                or client_ctx.get("timetable")
                or client_ctx.get("todayClasses")
                or client_ctx.get("courses")
                or client_ctx.get("tlsnTimetable")
            )
            if ctx_tt and isinstance(ctx_tt, (list, dict)):
                res = ctx_tt
        if res is None:
            res = await tool.execute(final_args, exec_context)

        if isinstance(res, dict) and "error" in res:
            status_state, status_title, summary_out, card_ev = _handle_tool_error_result(
                tool,
                res,
                request,
                emitted_cards,
                tool_display_name,
                tt_tool,
                has_intip_token=bool((exec_context or {}).get("auth")),
            )
            if card_ev:
                yield (card_ev, "", None, None)
        elif res is not None:
            if hasattr(res, "model_dump"):
                res = res.model_dump()
            if tool.category == "CAMPUS_BROWSE" and isinstance(res, dict):
                summary_out = "\n[인천대학교 사이트 능동 탐색 결과]:\n" + json.dumps(res, ensure_ascii=False, indent=2)[:3800] + "\n"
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
            "⚠️ 핵심 응답 지침: 절대로 임의의 가상 정보를 지어내지 말고, '현재 교내 시스템 일시 오류로 실시간 정보를 불러오지 못했습니다. 잠시 후 다시 시도해 주세요'라고 사실대로 사용자에게 안내하세요.\n"
        )

    if tool.category not in emitted_cards and tool_data:
        card = CardSynthesizer.synthesize_for_domain(
            domain=tool.category, tool_name=tool.name, data=tool_data, query=request.message
        )
        if card:
            yield (AgentStreamEvent(event_type="CARD", card=card), "", None, None)
            emitted_cards.add(tool.category)

    yield (
        _status_event(tool_id, status_title, tool.category, status_state),
        summary_out,
        ac_data_out,
        None,
        tool_data if tool.category in ("SEARCH", "NOTICE", "COURSE") else None,
    )


async def execute_inuchat_tool(
    tool: BaseTool,
    tool_args: Dict[str, Any],
    request: ChatRequest,
    exec_context: Dict[str, Any],
    emitted_cards: set,
    academic_context: Optional[Dict[str, Any]],
    tool_id: str,
    tool_display_name: str,
) -> AsyncGenerator[Tuple[Any, ...], None]:
    """Case C: INUChat 공식 학칙/규정 지식베이스 RAG 도구를 실행한다."""
    yield (_status_event(tool_id, f"{tool_display_name} 검색 중...", "INU_AI_KNOWLEDGE", "running"), "", None, None)

    raw_question = str((tool_args or {}).get("question") or "").strip() or request.message
    inu_q = sanitize_text(raw_question) + format_academic_context_suffix(academic_context)

    inuchat_ctx = dict(exec_context or {})
    if request.history and not inuchat_ctx.get("inuchat_history"):
        inuchat_ctx["inuchat_history"] = request.history
    if request.session_id and not inuchat_ctx.get("session_id"):
        inuchat_ctx["session_id"] = request.session_id

    status_state = "completed"
    status_title = f"{tool_display_name} 확인 완료"
    summary_out = ""
    rag_data_out = None

    try:
        res = await tool.execute({"question": inu_q}, inuchat_ctx)
        if isinstance(res, dict) and res.get("success") and res.get("data"):
            rag_data = res.get("data", {})
            rag_answer = rag_data.get("rag_answer", "")
            rag_data_out = rag_data
            summary_out = f"\n[인천대학교 공식 학칙/규정 지식베이스 (INUChat RAG 검색 결과)]:\n{rag_answer}\n"

            if "INU_AI_KNOWLEDGE" not in emitted_cards:
                card = CardSynthesizer.synthesize_for_domain(
                    domain="INU_AI_KNOWLEDGE", tool_name=tool.name, data=rag_data, query=request.message
                )
                if card:
                    yield (AgentStreamEvent(event_type="CARD", card=card), "", None, None)
                    emitted_cards.add("INU_AI_KNOWLEDGE")
        else:
            status_title = f"{tool_display_name} 결과 없음"
            summary_out = (
                "\n[시스템 학칙 지식베이스 검색 결과 없음]: 관련 학칙/규정 정보를 찾지 못했습니다.\n"
                "⚠️ 핵심 지침: 가상의 학칙 규정을 지어내지 말고, 지식베이스에서 해당 내용을 찾지 못했음을 사실대로 안내하세요.\n"
            )
    except Exception as ex:
        logger.warning(f"Error executing INUChat tool {tool.name}: {ex}")
        status_state = "failed"
        status_title = f"{tool_display_name} 조회 실패"
        summary_out = (
            f"\n[시스템 오류 고지]: 학칙/규정 지식베이스 검색 중 일시적인 오류({ex})가 발생했습니다.\n"
            "⚠️ 핵심 지침: 가상의 학칙 조항을 지어내지 말고, 일시적인 지식베이스 통신 지연 사실을 안내하세요.\n"
        )

    yield (_status_event(tool_id, status_title, "INU_AI_KNOWLEDGE", status_state), summary_out, None, rag_data_out)
