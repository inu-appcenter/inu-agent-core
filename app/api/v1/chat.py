from fastapi import APIRouter, Header, Request

from app.api.v1.streaming import (
    create_sse_response,
    merge_auth_context,
    resolve_client_header,
)
from app.core.logging import logger
from app.llm.schemas import ChatActionCallbackRequest, ChatRequest
from app.orchestrator.engine import orchestrator

router = APIRouter()


@router.post("/chat/stream", summary="Stream AI Agent chat response via SSE")
async def chat_stream(
    request: ChatRequest,
    req: Request,
    authorization: str = Header(default="", alias="Authorization"),
    auth: str = Header(default="", alias="Auth"),
    x_appcenter_client: str = Header(default="", alias="X-AppCenter-Client"),
):
    request.client = resolve_client_header(x_appcenter_client, request.client)
    request.client_context, has_auth = merge_auth_context(
        request.client_context, auth, authorization, preserve_none=True
    )

    logger.info(f"Incoming chat request: msg_len={len(request.message)} from client: {request.client} (Auth: {has_auth})")
    return create_sse_response(orchestrator.run_stream(request), req, log_prefix="[CHAT_API]")


@router.post("/chat/action-callback", summary="Resume AI Agent conversation stream via SSE using Client Action result")
async def chat_action_callback(
    callback_req: ChatActionCallbackRequest,
    req: Request,
    authorization: str = Header(default="", alias="Authorization"),
    auth: str = Header(default="", alias="Auth"),
    x_appcenter_client: str = Header(default="", alias="X-AppCenter-Client"),
):
    callback_req.client = resolve_client_header(x_appcenter_client, callback_req.client)
    callback_req.client_context, _ = merge_auth_context(
        callback_req.client_context, auth, authorization, preserve_none=True
    )

    logger.info(
        f"Incoming action callback: action_id={callback_req.action_id} success={callback_req.success} "
        f"client={callback_req.client} session_id={callback_req.session_id}"
    )
    return create_sse_response(
        orchestrator.resume_stream_with_action_result(callback_req),
        req,
        log_prefix="[CHAT_CALLBACK_API]",
    )
