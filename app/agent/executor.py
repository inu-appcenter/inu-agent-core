"""
신 에이전트 전용 투명 도메인 도구 실행기

구 오케스트레이터(app/orchestrator/executors/*)의 하드코딩 가로채기(slot_filler),
키워드 도구 치환, 학적 프리로드 하이재킹, 인자 덮어쓰기, 가짜 완료 상태를 배제하고
실제 실행 결과 또는 구조화된 실패 사유를 모델에 그대로 전달한다.
"""
from __future__ import annotations

import json
import re
import zlib
from typing import Any, AsyncGenerator, Dict, Optional, Tuple

from app.core.logging import logger
from app.llm.schemas import AgentStreamEvent, ChatRequest, ClientActionInstruction
from app.orchestrator.card_synthesizer import CardSynthesizer
from app.orchestrator.shared import has_action_runner
from app.orchestrator.tool_display import resolve_tool_display_name
from app.tools.action_tool import ClientActionTool
from app.tools.base import BaseTool
from app.tools.campus_client_browse import CampusClientBrowseTool

_AUTH_401_RE = re.compile(r"(?:status(?:\s*code)?\s*[:=]?\s*401|\b401\s+unauthorized\b)", re.I)


def _status_event(tool_id: str, title: str, category: str, state: str) -> AgentStreamEvent:
    return AgentStreamEvent(
        event_type="STATUS",
        status_id=tool_id,
        status_title=title,
        status_category=category,
        status_state=state,
    )


def _fail_payload(
    *,
    error: str,
    message: str = "",
    status_code: Optional[int] = None,
    auth_required: bool = False,
    auth_kind: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "ok": False,
        "executed": False,
        "error": error,
    }
    if message:
        payload["message"] = message
    if status_code is not None:
        payload["status_code"] = status_code
    if auth_required:
        payload["auth_required"] = True
    if auth_kind:
        payload["auth_kind"] = auth_kind
    if extra:
        payload.update(extra)
    return payload


def _is_auth_error(res: Dict[str, Any]) -> bool:
    if res.get("auth_required"):
        return True
    if res.get("status_code") == 401:
        return True
    err_str = str(res.get("error") or res.get("message") or "")
    return bool(_AUTH_401_RE.search(err_str))


def _is_error_dict(res: Any) -> bool:
    if not isinstance(res, dict):
        return False
    if res.get("ok") is False or res.get("success") is False:
        return True
    if res.get("error"):
        return True
    sc = res.get("status_code")
    if isinstance(sc, int) and sc >= 400:
        return True
    return False


async def execute_agent_domain_tool(
    tool: BaseTool,
    tool_args: Dict[str, Any],
    request: ChatRequest,
    exec_context: Dict[str, Any],
    *,
    academic_context: Optional[Dict[str, Any]] = None,
) -> AsyncGenerator[Tuple[Optional[AgentStreamEvent], Optional[str], Any], None]:
    """
    단일 도메인 도구를 투명하게 실행한다.
    yield 튜플: (stream_event, summary_text, raw_result)
    """
    category = str(getattr(tool, "category", "GENERAL") or "GENERAL").upper()
    display_name = resolve_tool_display_name(category, tool.name)
    tool_id = f"tool_{category.lower()}_{zlib.crc32(tool.name.encode()) % 10000}"
    client_ctx = request.client_context or {}
    runner_available = has_action_runner(client_ctx)
    args = dict(tool_args or {})

    logger.info(f"[AGENT_EXEC_START] tool={tool.name} category={category} runner={runner_available}")

    # 1. 단말기 브라우저 스냅샷 도구
    if isinstance(tool, CampusClientBrowseTool):
        if not runner_available:
            err = _fail_payload(
                error="DEVICE_RUNNER_REQUIRED",
                auth_required=True,
                message=f"{display_name} 실행에는 학생 계정으로 연동된 앱 또는 브라우저 확장이 필요합니다.",
            )
            yield _status_event(tool_id, f"{display_name} 실행 환경 필요", category, "failed"), json.dumps(err, ensure_ascii=False), err
            return
        try:
            instruction = await tool.execute(args, exec_context)
        except Exception as exc:
            err = _fail_payload(error="TOOL_EXECUTION_ERROR", message=str(exc))
            yield _status_event(tool_id, f"{display_name} 오류", category, "failed"), json.dumps(err, ensure_ascii=False), err
            return
        if isinstance(instruction, ClientActionInstruction):
            yield _status_event(tool_id, f"{display_name} 요청", category, "running"), None, None
            yield AgentStreamEvent(event_type="ACTION_REQUIRED", action=instruction), None, instruction
            return
        if _is_error_dict(instruction):
            yield _status_event(tool_id, f"{display_name} 실패", category, "failed"), json.dumps(instruction, ensure_ascii=False), instruction
            return
        yield _status_event(tool_id, f"{display_name} 완료", category, "completed"), json.dumps(instruction, ensure_ascii=False, default=str), instruction
        return

    # 2. 단말기 액션 도구 (PORTAL, LMS, LIBRARY, DORM 등 ClientActionTool)
    if isinstance(tool, ClientActionTool):
        if not runner_available:
            err = _fail_payload(
                error="DEVICE_RUNNER_REQUIRED",
                auth_required=True,
                message=f"{display_name} 실행에는 학교 계정이 연동된 앱 또는 Chrome 확장이 필요합니다. 연동 상태를 확인한 뒤 다시 요청해 주세요.",
            )
            yield _status_event(tool_id, f"{display_name} 연동 필요", category, "failed"), json.dumps(err, ensure_ascii=False), err
            return
        try:
            result = await tool.execute(args, exec_context)
        except Exception as exc:
            err = _fail_payload(error="TOOL_EXECUTION_ERROR", message=str(exc))
            yield _status_event(tool_id, f"{display_name} 오류", category, "failed"), json.dumps(err, ensure_ascii=False), err
            return
        if isinstance(result, ClientActionInstruction):
            yield _status_event(tool_id, f"{display_name} 요청", category, "running"), None, None
            yield AgentStreamEvent(event_type="ACTION_REQUIRED", action=result), None, result
            return
        if _is_error_dict(result):
            yield _status_event(tool_id, f"{display_name} 입력 오류", category, "failed"), json.dumps(result, ensure_ascii=False), result
            return
        yield _status_event(tool_id, f"{display_name} 완료", category, "completed"), json.dumps(result, ensure_ascii=False, default=str), result
        return

    # 3. 서버 도구 (OpenAPI, Direct, MCP, INUChat Knowledge 등)
    yield _status_event(tool_id, f"{display_name} 조회 중", category, "running"), None, None

    run_ctx = dict(exec_context or {})
    run_ctx.setdefault("query", request.message)
    if academic_context:
        run_ctx["academic_context"] = academic_context

    try:
        res = await tool.execute(args, run_ctx)
    except Exception as exc:
        logger.error(f"[AGENT_EXEC_ERR] tool={tool.name}: {exc}", exc_info=True)
        err = _fail_payload(error="TOOL_EXECUTION_ERROR", message=str(exc))
        yield _status_event(tool_id, f"{display_name} 오류", category, "failed"), json.dumps(err, ensure_ascii=False), err
        return

    if _is_error_dict(res):
        is_auth = _is_auth_error(res)
        status_code = res.get("status_code") if isinstance(res.get("status_code"), int) else (401 if is_auth else None)
        err_msg = str(res.get("message") or res.get("error") or "도구 실행 실패")
        payload = _fail_payload(
            error=str(res.get("error") or ("AUTH_REQUIRED" if is_auth else "TOOL_ERROR")),
            message=err_msg,
            status_code=status_code,
            auth_required=is_auth,
            auth_kind=res.get("auth_kind"),
            extra={k: v for k, v in res.items() if k not in ("ok", "executed", "error", "message", "status_code", "auth_required", "auth_kind")},
        )
        title = f"{display_name} 로그인 필요" if is_auth else f"{display_name} 오류"
        if is_auth:
            auth_card = CardSynthesizer.synthesize_for_domain(
                domain=category, tool_name=tool.name, data={"status_code": 401}, query=request.message
            )
            if auth_card:
                yield AgentStreamEvent(event_type="CARD", card=auth_card), None, None
        yield _status_event(tool_id, title, category, "failed"), json.dumps(payload, ensure_ascii=False, default=str), payload
        return

    # 정상 응답: 카드 합성(지원 도메인만) 후 원본 데이터를 JSON으로 그대로 전달
    card_data = res.get("data") if isinstance(res, dict) and "data" in res else res
    try:
        card = CardSynthesizer.synthesize_for_domain(
            domain=category,
            tool_name=tool.name,
            data=card_data,
            query=request.message,
            is_app=bool(client_ctx.get("isApp", False)),
        )
        if card is not None:
            yield AgentStreamEvent(event_type="CARD", card=card), None, None
    except Exception as card_exc:
        logger.debug(f"[AGENT_EXEC] card synthesis skipped for {tool.name}: {card_exc}")

    text = json.dumps(res, ensure_ascii=False, default=str) if isinstance(res, (dict, list)) else str(res or "")
    yield _status_event(tool_id, f"{display_name} 완료", category, "completed"), text, res
