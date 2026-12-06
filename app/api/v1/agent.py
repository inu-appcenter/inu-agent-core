"""
Agent Task Runtime API

POST /api/v1/agent/stream          새 요청 또는 기존 task_id에 이어지는 메시지 (SSE)
POST /api/v1/agent/resume          대기 중인 인터럽트에 응답하고 재개 (SSE)
                                   kind = user_input | confirmation | client_action
GET  /api/v1/agent/tasks/{task_id} 작업 상태 요약 (대화 원문 제외)
"""
import json
from typing import Any, AsyncGenerator, Dict, Literal, Optional

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.agent.runtime import agent_runtime
from app.agent.store import agent_task_store
from app.core.logging import logger
from app.llm.schemas import AgentStreamEvent, ChatRequest

router = APIRouter()

SSE_HEADERS = {"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"}


class AgentStreamRequest(ChatRequest):
    task_id: Optional[str] = Field(default=None, alias="taskId", description="이어갈 작업 ID (없으면 새 작업)")


class AgentResumeRequest(BaseModel):
    task_id: str = Field(..., alias="taskId")
    kind: Literal["user_input", "confirmation", "client_action"]
    # user_input
    answer: Optional[str] = None
    # confirmation
    approved: Optional[bool] = None
    # client_action
    action_id: Optional[str] = None
    success: Optional[bool] = None
    data: Optional[Any] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None

    client: Literal["INTIP", "UNIDORM", "WEB"] = "WEB"
    client_context: Optional[Dict[str, Any]] = Field(default=None, alias="clientContext")

    model_config = {"populate_by_name": True, "extra": "ignore"}


def _merge_auth(ctx: Optional[Dict[str, Any]], *headers: str) -> Dict[str, Any]:
    """헤더로 받은 토큰을 이번 요청의 실행 컨텍스트에만 넣는다 (Task 저장소에는 남지 않음)."""
    ctx = dict(ctx or {})
    raw = next((h for h in headers if h), "") or ctx.get("accessToken") or ctx.get("auth") or ""
    if raw:
        token = str(raw).replace("Bearer ", "").strip()
        ctx["auth"] = token
        ctx["authorization"] = f"Bearer {token}"
        ctx["accessToken"] = token
    return ctx


def _sse(events: AsyncGenerator[AgentStreamEvent, None], req: Request) -> StreamingResponse:
    async def gen():
        try:
            async for event in events:
                if await req.is_disconnected():
                    logger.warning("[AGENT_API] client disconnected")
                    break
                yield f"data: {json.dumps(event.model_dump(exclude_none=True), ensure_ascii=False)}\n\n"
        except Exception as e:
            logger.error(f"[AGENT_API] stream error: {e}", exc_info=True)
            yield f"data: {json.dumps({'event_type': 'ERROR', 'error': str(e)}, ensure_ascii=False)}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream", headers=SSE_HEADERS)


@router.post("/agent/stream", summary="에이전트 작업 시작/이어가기 (SSE)")
async def agent_stream(
    body: AgentStreamRequest,
    req: Request,
    authorization: str = Header(default="", alias="Authorization"),
    auth: str = Header(default="", alias="Auth"),
    x_appcenter_client: str = Header(default="", alias="X-AppCenter-Client"),
):
    if x_appcenter_client:
        body.client = x_appcenter_client.upper()
    body.client_context = _merge_auth(body.client_context, auth, authorization)
    logger.info(f"[AGENT_API] stream task={body.task_id} client={body.client} msg='{body.message[:30]}'")
    return _sse(agent_runtime.start(body, task_id=body.task_id), req)


@router.post("/agent/resume", summary="대기 중인 작업 재개 (SSE)")
async def agent_resume(
    body: AgentResumeRequest,
    req: Request,
    authorization: str = Header(default="", alias="Authorization"),
    auth: str = Header(default="", alias="Auth"),
    x_appcenter_client: str = Header(default="", alias="X-AppCenter-Client"),
):
    client = x_appcenter_client.upper() if x_appcenter_client else body.client
    ctx = _merge_auth(body.client_context, auth, authorization)
    logger.info(f"[AGENT_API] resume task={body.task_id} kind={body.kind}")
    return _sse(
        agent_runtime.resume(
            body.task_id,
            body.kind,
            client=client,
            client_context=ctx,
            answer=body.answer,
            approved=body.approved,
            action_id=body.action_id,
            success=body.success,
            data=body.data,
            error_code=body.error_code,
            error_message=body.error_message,
        ),
        req,
    )


@router.get("/agent/tasks/{task_id}", summary="작업 상태 요약")
async def get_agent_task(task_id: str):
    task = await agent_task_store.load(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="작업이 없거나 만료되었습니다.")
    return task.public_view()
