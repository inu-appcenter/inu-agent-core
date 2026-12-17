import json
from typing import Any, Dict, Optional
from fastapi import APIRouter, HTTPException, Request, Header
from fastapi.responses import StreamingResponse

from app.core.auth_token import extract_token, first_token
from app.core.config import settings
from app.llm.schemas import ChatRequest, ChatActionCallbackRequest
from app.orchestrator.engine import orchestrator
from app.core.logging import logger

router = APIRouter()

_ALLOWED_CLIENTS = frozenset({"INTIP", "UNIDORM", "WEB"})


def _resolve_client_header(x_appcenter_client: str, default_client: str) -> str:
    if not x_appcenter_client:
        return default_client
    candidate = x_appcenter_client.strip().upper()
    if candidate not in _ALLOWED_CLIENTS:
        raise HTTPException(status_code=400, detail="지원하지 않는 X-AppCenter-Client 값입니다.")
    return candidate


def _inject_token(ctx: Optional[Dict[str, Any]], *headers: str) -> tuple[Optional[Dict[str, Any]], bool]:
    token = first_token(*headers) or extract_token(ctx)
    if not token:
        return ctx, False
    merged = dict(ctx or {})
    merged["auth"] = token
    merged["authorization"] = f"Bearer {token}"
    merged["accessToken"] = token
    return merged, True


def _safe_error_text(exc: Exception) -> str:
    if settings.APP_ENV == "production" and not settings.DEBUG:
        return "일시적인 처리 오류가 발생했습니다."
    return str(exc)


@router.post("/chat/stream", summary="Stream AI Agent chat response via SSE")
async def chat_stream(
    request: ChatRequest,
    req: Request,
    authorization: str = Header(default="", alias="Authorization"),
    auth: str = Header(default="", alias="Auth"),
    x_appcenter_client: str = Header(default="", alias="X-AppCenter-Client"),
):
    request.client = _resolve_client_header(x_appcenter_client, request.client)
    request.client_context, has_auth = _inject_token(request.client_context, auth, authorization)

    logger.info(f"Incoming chat request: msg_len={len(request.message)} from client: {request.client} (Auth: {has_auth})")

    async def event_generator():
        stream = orchestrator.run_stream(request)
        try:
            async for event in stream:
                if await req.is_disconnected():
                    logger.warning("Client disconnected from SSE stream")
                    break

                data_str = json.dumps(event.model_dump(exclude_none=True), ensure_ascii=False)
                yield f"data: {data_str}\n\n"
        except Exception as e:
            logger.error(f"Error in chat event generator: {e}", exc_info=True)
            err_data = json.dumps({"event_type": "ERROR", "error": _safe_error_text(e)}, ensure_ascii=False)
            yield f"data: {err_data}\n\n"
        finally:
            try:
                await stream.aclose()
            except Exception:
                pass

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/chat/action-callback", summary="Resume AI Agent conversation stream via SSE using Client Action result")
async def chat_action_callback(
    callback_req: ChatActionCallbackRequest,
    req: Request,
    authorization: str = Header(default="", alias="Authorization"),
    auth: str = Header(default="", alias="Auth"),
    x_appcenter_client: str = Header(default="", alias="X-AppCenter-Client"),
):
    callback_req.client = _resolve_client_header(x_appcenter_client, callback_req.client)
    callback_req.client_context, _ = _inject_token(callback_req.client_context, auth, authorization)

    logger.info(
        f"Incoming action callback: action_id={callback_req.action_id} success={callback_req.success} "
        f"client={callback_req.client} session_id={callback_req.session_id}"
    )

    async def event_generator():
        stream = orchestrator.resume_stream_with_action_result(callback_req)
        try:
            async for event in stream:
                if await req.is_disconnected():
                    logger.warning("Client disconnected from action callback SSE stream")
                    break

                data_str = json.dumps(event.model_dump(exclude_none=True), ensure_ascii=False)
                yield f"data: {data_str}\n\n"
        except Exception as e:
            logger.error(f"Error in action callback event generator: {e}", exc_info=True)
            err_data = json.dumps({"event_type": "ERROR", "error": _safe_error_text(e)}, ensure_ascii=False)
            yield f"data: {err_data}\n\n"
        finally:
            try:
                await stream.aclose()
            except Exception:
                pass

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
