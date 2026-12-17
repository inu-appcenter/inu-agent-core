"""
Agent Task Runtime API

POST /api/v1/agent/stream          새 요청 또는 기존 task_id에 이어지는 메시지 (SSE)
POST /api/v1/agent/resume          대기 중인 인터럽트에 응답하고 재개 (SSE)
                                   kind = user_input | confirmation | client_action
GET  /api/v1/agent/tasks/{task_id} 작업 상태 요약 (대화 원문 제외)
GET  /api/v1/agent/integrations    인팁 계정 연동 상태 (설정 창 연동 탭)
POST /api/v1/agent/feedback        답변에 대한 👍/👎 (경로 기억에 반영)
GET  /api/v1/agent/memory          경로 기억 목록 (운영자 키 필요)
DELETE /api/v1/agent/memory/{id}   경로 기억 삭제 (운영자 키 필요)
"""
import hmac
import time
import json
from typing import Any, AsyncGenerator, Dict, Literal, Optional

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.agent.integrations import check_intip_account
from app.agent.playbook import playbook_store
from app.agent.route_memory import route_memory, submit_signal
from app.agent.runtime import agent_runtime, task_source
from app.agent.store import agent_task_store
from app.core.auth_token import extract_token, first_token
from app.core.config import settings
from app.core.logging import logger
from app.llm.schemas import AgentStreamEvent, ChatRequest

router = APIRouter()

SSE_HEADERS = {"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"}
_ALLOWED_CLIENTS = frozenset({"INTIP", "UNIDORM", "WEB"})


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
    token = first_token(*headers) or extract_token(ctx)
    if token:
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
            err_msg = (
                "일시적인 처리 오류가 발생했습니다."
                if (settings.APP_ENV == "production" and not settings.DEBUG)
                else str(e)
            )
            yield f"data: {json.dumps({'event_type': 'ERROR', 'error': err_msg}, ensure_ascii=False)}\n\n"
        finally:
            try:
                await events.aclose()
            except Exception:
                pass

    return StreamingResponse(gen(), media_type="text/event-stream", headers=SSE_HEADERS)


@router.post("/agent/stream", summary="에이전트 작업 시작/이어가기 (SSE)")
async def agent_stream(
    body: AgentStreamRequest,
    req: Request,
    authorization: str = Header(default="", alias="Authorization"),
    auth: str = Header(default="", alias="Auth"),
    x_appcenter_client: str = Header(default="", alias="X-AppCenter-Client"),
    x_agent_source: str = Header(default="", alias="X-Agent-Source"),
):
    if x_appcenter_client:
        candidate = x_appcenter_client.strip().upper()
        if candidate not in _ALLOWED_CLIENTS:
            raise HTTPException(status_code=400, detail="지원하지 않는 X-AppCenter-Client 값입니다.")
        body.client = candidate
    body.client_context = _merge_auth(body.client_context, auth, authorization)
    if x_agent_source:
        body.client_context["source"] = x_agent_source.lower()
    logger.info(f"[AGENT_API] stream task={body.task_id} client={body.client} msg_len={len(body.message)}")
    return _sse(agent_runtime.start(body, task_id=body.task_id), req)


@router.post("/agent/resume", summary="대기 중인 작업 재개 (SSE)")
async def agent_resume(
    body: AgentResumeRequest,
    req: Request,
    authorization: str = Header(default="", alias="Authorization"),
    auth: str = Header(default="", alias="Auth"),
    x_appcenter_client: str = Header(default="", alias="X-AppCenter-Client"),
):
    if x_appcenter_client:
        candidate = x_appcenter_client.strip().upper()
        if candidate not in _ALLOWED_CLIENTS:
            raise HTTPException(status_code=400, detail="지원하지 않는 X-AppCenter-Client 값입니다.")
        client = candidate
    else:
        client = body.client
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


class FeedbackRequest(BaseModel):
    task_id: str = Field(..., alias="taskId")
    rating: Literal["up", "down"]
    turn: Optional[int] = Field(default=None, description="몇 번째 사용자 질문에 대한 답인지(1부터). 없으면 마지막 답")
    reason: Optional[str] = Field(default=None, max_length=500)

    model_config = {"populate_by_name": True, "extra": "ignore"}


@router.get("/agent/integrations", summary="연동 상태(설정 창 '연동' 탭)")
async def get_integrations(
    authorization: str = Header(default="", alias="Authorization"),
    auth: str = Header(default="", alias="Auth"),
):
    """인팁 계정 토큰이 살아 있는지 본다. 포털 연동·실행 기기 상태는 기기에 있으므로 웹이 직접 확인한다."""
    token = first_token(auth, authorization)
    return {"intip": await check_intip_account(token)}


@router.post("/agent/feedback", summary="답변 평가(👍/👎)")
async def agent_feedback(body: FeedbackRequest):
    task = await agent_task_store.load(body.task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="작업이 없거나 만료되었습니다.")
    last_turn = sum(1 for m in task.messages if m.get("role") == "user")
    turn = body.turn or last_turn
    if turn < 1 or turn > last_turn:
        raise HTTPException(status_code=400, detail="turn이 범위를 벗어났습니다.")
    kind = "feedback_up" if body.rating == "up" else "feedback_down"
    sg = await submit_signal(kind, body.task_id, turn, task_source(task), note=(body.reason or ""))
    logger.info(f"[AGENT_API] feedback task={body.task_id} turn={turn} {body.rating}")
    return {"ok": True, "signalId": sg.signal_id, "linked": bool(sg.episode_id)}


def _require_admin(key: str) -> None:
    expected = settings.AGENT_ADMIN_API_KEY
    if not expected:
        raise HTTPException(status_code=404, detail="Not Found")
    if not key or not hmac.compare_digest(key, expected):
        raise HTTPException(status_code=401, detail="운영자 키가 필요합니다.")


@router.get("/agent/memory", summary="경로 기억 목록(운영자)")
async def list_memory(
    status: Optional[Literal["candidate", "confirmed"]] = None,
    x_admin_key: str = Header(default="", alias="X-Admin-Key"),
):
    _require_admin(x_admin_key)
    routes = await route_memory.list_all(include_expired=True)
    now = time.time()
    items = [dict(r.public(), expired=r.is_expired(now)) for r in routes if status is None or r.status == status]
    items.sort(key=lambda d: (d["status"] != "confirmed", -d["last_used_at"]))
    playbooks = [
        {"id": pb.playbook_id, "intent": pb.intent_text, "entry_url": pb.entry_url,
         "success_count": pb.success_count, "fail_count": pb.fail_count}
        for pb in await playbook_store.list_all()
    ]
    return {"routes": items, "legacy_playbooks": playbooks}


@router.delete("/agent/memory/{memory_id}", summary="경로 기억 삭제(운영자)")
async def delete_memory(memory_id: str, x_admin_key: str = Header(default="", alias="X-Admin-Key")):
    _require_admin(x_admin_key)
    if memory_id == "legacy-volatile":
        return {"deleted": await playbook_store.purge_volatile()}
    ok = await (playbook_store.delete(memory_id) if memory_id.startswith("pb_") else route_memory.delete(memory_id))
    if not ok:
        raise HTTPException(status_code=404, detail="없는 기억입니다.")
    return {"deleted": 1}
