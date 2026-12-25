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
from typing import Any, Dict, Literal, Optional

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, Field

from app.agent.integrations import check_intip_account
from app.agent.persistence import load_profile_runtime_context, wrap_stream_with_persistence
from app.agent.playbook import playbook_store
from app.agent.route_memory import route_memory, submit_signal
from app.agent.runtime import agent_runtime, task_source
from app.agent.store import agent_task_store
from app.api.v1.streaming import (
    create_sse_response,
    merge_auth_context,
    resolve_client_header,
)
from app.core.anonymizer import sanitize_text
from app.core.auth_token import first_token
from app.core.config import settings
from app.core.jwt_auth import verify_agent_jwt
from app.core.logging import logger
from app.llm.schemas import ChatRequest

router = APIRouter()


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


@router.post("/agent/stream", summary="에이전트 작업 시작/이어가기 (SSE)")
async def agent_stream(
    body: AgentStreamRequest,
    req: Request,
    authorization: str = Header(default="", alias="Authorization"),
    auth: str = Header(default="", alias="Auth"),
    x_agent_auth: str = Header(default="", alias="X-Agent-Auth"),
    x_appcenter_client: str = Header(default="", alias="X-AppCenter-Client"),
    x_agent_source: str = Header(default="", alias="X-Agent-Source"),
):
    body.client = resolve_client_header(x_appcenter_client, body.client)
    body.client_context, _ = merge_auth_context(body.client_context, auth, authorization)
    if x_agent_source:
        body.client_context["source"] = x_agent_source.lower()

    # 에이전트 자체 JWT가 있으면 프로필·기억 요약을 주입하고 대화를 영속화(없어도 기존 INTIP 토큰 흐름 유지)
    agent_user_id = verify_agent_jwt(x_agent_auth) or verify_agent_jwt(authorization)
    if agent_user_id:
        body.client_context["agentUserId"] = agent_user_id
        body.client_context["xAgentAuth"] = x_agent_auth or authorization
        rt_profile = await load_profile_runtime_context(agent_user_id)
        if rt_profile["summary"]:
            body.client_context["agentProfileSummary"] = rt_profile["summary"]
        body.client_context["autonomyLevel"] = rt_profile["autonomy_level"]

    logger.info(
        f"[AGENT_API] stream task={body.task_id} client={body.client} "
        f"agent_user={bool(agent_user_id)} msg_len={len(body.message)}"
    )
    stream = agent_runtime.start(body, task_id=body.task_id)
    room_scope = str((body.client_context or {}).get("roomScope") or "TIMELINE").upper()
    if agent_user_id and room_scope != "CHAT_ROOM":
        stream = wrap_stream_with_persistence(stream, agent_user_id, body.message)
    return create_sse_response(stream, req, log_prefix="[AGENT_API]")


@router.post("/agent/resume", summary="대기 중인 작업 재개 (SSE)")
async def agent_resume(
    body: AgentResumeRequest,
    req: Request,
    authorization: str = Header(default="", alias="Authorization"),
    auth: str = Header(default="", alias="Auth"),
    x_agent_auth: str = Header(default="", alias="X-Agent-Auth"),
    x_appcenter_client: str = Header(default="", alias="X-AppCenter-Client"),
):
    client = resolve_client_header(x_appcenter_client, body.client)
    ctx, _ = merge_auth_context(body.client_context, auth, authorization)
    agent_user_id = verify_agent_jwt(x_agent_auth) or verify_agent_jwt(authorization)
    if agent_user_id:
        ctx["agentUserId"] = agent_user_id
        ctx["xAgentAuth"] = x_agent_auth or authorization
        rt_profile = await load_profile_runtime_context(agent_user_id)
        if rt_profile["summary"]:
            ctx["agentProfileSummary"] = rt_profile["summary"]
        ctx["autonomyLevel"] = rt_profile["autonomy_level"]
    if body.kind == "client_action":
        log_fn = logger.warning if body.success is False else logger.info
        safe_err = sanitize_text(str(body.error_message or ""))[:200] if body.success is False else ""
        log_fn(
            f"[AGENT_API] resume task={body.task_id} kind={body.kind} "
            f"action_id={body.action_id or ''} success={body.success} "
            f"error_code={body.error_code or ''} error_message={safe_err} "
            f"agent_user={bool(agent_user_id)}"
        )
    else:
        logger.info(f"[AGENT_API] resume task={body.task_id} kind={body.kind} agent_user={bool(agent_user_id)}")
    stream = agent_runtime.resume(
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
    )
    room_scope = str((ctx or {}).get("roomScope") or "TIMELINE").upper()
    if agent_user_id and room_scope != "CHAT_ROOM":
        stream = wrap_stream_with_persistence(stream, agent_user_id, body.answer or "")
    return create_sse_response(
        stream,
        req,
        log_prefix="[AGENT_API]",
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
