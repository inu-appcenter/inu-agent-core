"""
공유 도구 실행 디스패처: 슬롯 필링 검증 후 도구 유형별 실행기로 위임한다.
"""
from typing import Any, AsyncGenerator, Dict, Optional, Tuple
import zlib

from app.core.logging import logger
from app.llm.schemas import AgentStreamEvent, ChatRequest
from app.orchestrator.executors.client_action import (
    execute_campus_client_browse,
    execute_client_action_flow,
    execute_direct_client_action,
)
from app.orchestrator.executors.server_tool import (
    execute_inuchat_tool,
    execute_server_tool,
)
from app.orchestrator.shared import has_action_runner, is_timetable_tool
from app.orchestrator.slot_filler import SlotFillingValidator
from app.orchestrator.tool_display import resolve_tool_display_name
from app.tools.action_tool import ClientActionTool
from app.tools.base import BaseTool
from app.tools.campus_client_browse import CampusClientBrowseTool
from app.tools.registry import tool_registry

_LIBRARY_SEAT_KEYWORDS = (
    "내 좌석", "내 도서관", "좌석 예약", "열람실 좌석 예약", "도서관 좌석 예약",
    "좌석 상태", "배정된 좌석", "이용 중인 좌석", "좌석 연장",
)


class ToolExecutor:
    """구 오케스트레이터와 신 에이전트 런타임이 공유하는 도메인 도구 실행기."""

    async def execute_tool(
        self,
        tool: BaseTool,
        tool_args: Dict[str, Any],
        request: ChatRequest,
        exec_context: Dict[str, Any],
        emitted_cards: set,
        emitted_actions: set,
        academic_context: Optional[Dict[str, Any]] = None,
    ) -> AsyncGenerator[Tuple[Any, ...], None]:
        """단일 도구를 실행하고 STATUS/CARD/ACTION_REQUIRED 이벤트와 요약 튜플을 스트리밍한다."""
        tool_display_name = resolve_tool_display_name(tool.category, tool.name)
        tool_id = (
            f"tool_{tool.category.lower()}"
            if tool.category in ("LMS", "PORTAL")
            else f"tool_{tool.category.lower()}_{zlib.crc32(tool.name.encode()) % 10000}"
        )
        tt_tool = is_timetable_tool(tool)
        logger.info(f"[TOOL_EXEC_START] tool={tool.name} category={tool.category} args={tool_args}")

        needs_intercept, missing_slots, clarif_prompt = SlotFillingValidator.should_intercept_action(
            tool_name=tool.name, tool_category=tool.category, args=tool_args or {},
        )
        if needs_intercept:
            logger.info(f"[SLOT_FILLER] Intercepted {tool.name} due to missing slots: {missing_slots}")
            chips, _ = await SlotFillingValidator.prefetch_options_for_clarification(
                tool_name=tool.name, exec_context=exec_context,
            )
            clarif_text = f"\n[입력 정보 확인 요청 ({tool_display_name})]:\n{clarif_prompt}\n"
            if chips:
                clarif_text += f"- 추천 선택지: {', '.join(chips)}\n"
            clarif_text += "💡 지침: 사용자에게 필요한 정보(시간, 방 번호 등)를 친절히 물어보고, 선택할 수 있는 보기나 양식을 안내하세요.\n"
            yield (
                AgentStreamEvent(
                    event_type="STATUS", status_id=tool_id,
                    status_title=f"{tool_display_name} 추가 정보 확인 필요",
                    status_category=tool.category, status_state="completed",
                ),
                clarif_text, None, None,
            )
            return

        if isinstance(tool, CampusClientBrowseTool):
            async for item in execute_campus_client_browse(
                tool, tool_args, request, exec_context, emitted_actions, tool_id, tool_display_name
            ):
                yield item
            return

        pre_ctx = request.client_context or {}
        pre_is_app = bool(pre_ctx.get("isApp", False))
        pre_has_runner = has_action_runner(pre_ctx)
        pre_has_token = bool(exec_context.get("auth"))
        if tool.category in ("LMS", "PORTAL") or (
            not pre_is_app and not pre_has_token and pre_has_runner and tt_tool
        ):
            async for item in execute_client_action_flow(
                tool, tool_args, request, exec_context, emitted_cards, emitted_actions, tool_id, tool_display_name
            ):
                yield item
            return

        if isinstance(tool, ClientActionTool):
            async for item in execute_direct_client_action(
                tool, tool_args, request, exec_context, emitted_cards, emitted_actions, tool_id, tool_display_name
            ):
                yield item
            return

        if (
            pre_has_runner
            and tool.category == "LIBRARY"
            and any(k in request.message.lower() for k in _LIBRARY_SEAT_KEYWORDS)
        ):
            my_seat_tool = tool_registry.get_tool("action_lib_get_my_seat")
            if isinstance(my_seat_tool, ClientActionTool) and "LIBRARY" not in emitted_actions:
                async for item in execute_direct_client_action(
                    my_seat_tool, {}, request, exec_context, emitted_cards, emitted_actions,
                    tool_id, "학산도서관 내 좌석 정보",
                ):
                    yield item
                return

        if tool.category != "INU_AI_KNOWLEDGE":
            async for item in execute_server_tool(
                tool, tool_args, request, exec_context, emitted_cards,
                academic_context, tool_id, tool_display_name, tt_tool,
            ):
                yield item
            return

        async for item in execute_inuchat_tool(
            tool, tool_args, request, exec_context, emitted_cards, academic_context, tool_id, tool_display_name
        ):
            yield item


tool_executor = ToolExecutor()
