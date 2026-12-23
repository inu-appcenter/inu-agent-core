"""
설정 창 '작업' 탭용 API: 내 예약 작업 목록·생성·켜기·끄기·삭제·지금 실행.

- X-Agent-Auth(자체 JWT)가 유효하고 DB가 활성화된 경우: inu-agent-core 자체 agent_jobs 테이블을 직접 사용(INTIP 비의존).
- X-Agent-Auth 없이 INTIP 토큰만 들어온 구버전 호출: 기존 inu-portal-server /api/agent/reminders 프록시 폴백(하위 호환).
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Literal, Optional

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.jobs.recipe import TARGET_TOOL, validate_recipe
from app.agent.jobs.runner import JobRunRequest, run_job
from app.core.auth_token import first_token
from app.core.config import settings
from app.core.http_client import http_client_manager
from app.core.jwt_auth import verify_agent_jwt
from app.db.base import get_db_session, is_db_enabled
from app.db.models import AgentDeliveryChannel, AgentDeliveryLog, AgentJob, AgentMessage, AgentProfile, AgentUser, utcnow
from app.proactive.nudge_guard import KST, evaluate_nudge
from app.proactive.service import DEFAULT_ADAPTERS

router = APIRouter()

MAX_JOBS_PER_USER = 15
_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


class CreateJobRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=120)
    goal: Optional[str] = Field(default=None, max_length=300)
    recipe: Dict[str, Any]
    targetTime: str = Field(default="08:00")
    repeatType: Literal["EVERYDAY", "WEEKDAYS", "ONCE"] = "EVERYDAY"

    model_config = {"extra": "ignore"}

    @field_validator("targetTime")
    @classmethod
    def _check_time(cls, v: str) -> str:
        s = (v or "").strip()
        if not _HHMM_RE.match(s):
            raise ValueError("targetTime 형식은 HH:MM 이어야 합니다.")
        return s


def _headers(token: str) -> Dict[str, str]:
    if not token:
        raise HTTPException(status_code=401, detail="로그인이 필요합니다.")
    return {
        "Accept": "application/json",
        "User-Agent": "inu-agent-core/0.1.0",
        "Auth": token,
        "Authorization": f"Bearer {token}",
    }


async def _call(method: str, path: str, token: str, **kw) -> Any:
    url = f"{settings.INU_PORTAL_SERVER_URL.rstrip('/')}/api/agent/reminders{path}"
    try:
        client = http_client_manager.get_client()
        res = await client.request(method, url, headers=_headers(token), timeout=10.0, **kw)
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"인팁 서버 연결 실패 ({type(e).__name__})")
    if res.status_code >= 400:
        raise HTTPException(
            status_code=res.status_code if res.status_code in (401, 403, 404) else 502,
            detail="인팁 서버 요청 실패",
        )
    try:
        body = res.json()
    except Exception:
        return None
    return body.get("data", body) if isinstance(body, dict) else body


def to_job(row: Dict[str, Any]) -> Dict[str, Any]:
    try:
        recipe = json.loads(row.get("toolParamsJson") or "{}")
    except Exception:
        recipe = {}
    return {
        "id": row.get("id"),
        "title": row.get("title") or "",
        "goal": recipe.get("goal") or row.get("title") or "",
        "targetTime": row.get("targetTime"),
        "repeatType": row.get("repeatType"),
        "repeatTypeDesc": row.get("repeatTypeDesc"),
        "schedulesJson": row.get("schedulesJson"),
        "enabled": bool(row.get("enabled")),
        "lastStatus": row.get("lastStatus"),
        "lastRunAt": row.get("lastRunAt"),
        "condition": (recipe.get("condition") or {}).get("type"),
    }


async def execute_and_record_job(
    session: AsyncSession,
    job: AgentJob,
    *,
    manual: bool = False,
    adapters: Optional[Dict[str, Any]] = None,
    runner_fn=run_job,
) -> Dict[str, Any]:
    """자체 agent_jobs 1건을 실행하고 결과 상태·선톡 메시지·푸시를 반영한다."""
    now = utcnow()
    result = await runner_fn(
        JobRunRequest(
            reminderId=job.id,
            memberId=job.user_id,
            recipe=job.recipe_json,
            runAt=now.isoformat(),
            manual=manual,
        )
    )
    job.last_run_at = now
    if result.recipe:
        job.recipe_json = result.recipe

    if result.status == "failed":
        job.last_status = "STOPPED"
        job.enabled = False
    elif result.status == "error":
        job.last_status = "ERROR"
    elif result.notify:
        profile = (
            await session.execute(select(AgentProfile).where(AgentProfile.user_id == job.user_id))
        ).scalar_one_or_none()
        event_key = f"job:{job.id}:{now.astimezone(KST).strftime('%Y-%m-%d-%H%M')}"
        if not manual and profile is not None:
            decision = await evaluate_nudge(
                session=session,
                profile=profile,
                event_key=event_key,
                topic_tags=["RECIPE", job.title],
                now_kst=now.astimezone(KST),
                is_briefing=False,
            )
            if not decision.allowed:
                job.last_status = "SKIPPED"
                await session.commit()
                await session.refresh(job)
                return {"status": "skipped", "reason": decision.reason, "notify": False, "job": job.to_public_dict()}

        job.last_status = "SENT"
        msg = AgentMessage(
            user_id=job.user_id,
            role="PROACTIVE",
            source_type="RECIPE",
            content=f"{result.title}\n{result.body}".strip(),
        )
        session.add(msg)
        await session.flush()

        used_adapters = adapters if adapters is not None else DEFAULT_ADAPTERS
        channels = (
            await session.execute(
                select(AgentDeliveryChannel).where(
                    AgentDeliveryChannel.user_id == job.user_id,
                    AgentDeliveryChannel.enabled.is_(True),
                )
            )
        ).scalars().all()
        pushed_channel = "IN_APP"
        for ch in channels:
            adapter = used_adapters.get(ch.channel_type)
            if adapter is not None:
                ok = await adapter.send(ch.external_target_id, result.title or job.title, result.body, msg.id)
                if ok:
                    pushed_channel = ch.channel_type
        if not manual:
            session.add(
                AgentDeliveryLog(
                    user_id=job.user_id,
                    event_key=event_key,
                    channel_type=pushed_channel,
                    sent_at=now,
                )
            )
    else:
        job.last_status = "EMPTY"

    if not manual and job.repeat_type == "ONCE":
        job.enabled = False

    await session.commit()
    await session.refresh(job)
    return {"status": result.status, "notify": result.notify, "job": job.to_public_dict()}


def _resolve_self_user(x_agent_auth: str, authorization: str = "") -> Optional[str]:
    if not is_db_enabled():
        return None
    return verify_agent_jwt(x_agent_auth) or verify_agent_jwt(authorization)


@router.get("/agent/jobs", summary="내 예약 작업 목록")
async def list_jobs(
    x_agent_auth: str = Header(default="", alias="X-Agent-Auth"),
    authorization: str = Header(default="", alias="Authorization"),
    auth: str = Header(default="", alias="Auth"),
):
    agent_user_id = _resolve_self_user(x_agent_auth, authorization)
    if agent_user_id:
        async for session in get_db_session():
            rows = (
                await session.execute(
                    select(AgentJob).where(AgentJob.user_id == agent_user_id).order_by(AgentJob.id.desc())
                )
            ).scalars().all()
            return {"jobs": [j.to_public_dict() for j in rows]}

    rows = await _call("GET", "", first_token(auth, authorization)) or []
    jobs: List[Dict[str, Any]] = [to_job(r) for r in rows if isinstance(r, dict) and r.get("targetTool") == TARGET_TOOL]
    return {"jobs": jobs}


@router.post("/agent/jobs", summary="예약 작업 생성 (자체 DB)")
async def create_job(
    body: CreateJobRequest,
    x_agent_auth: str = Header(default="", alias="X-Agent-Auth"),
    authorization: str = Header(default="", alias="Authorization"),
    session: AsyncSession = Depends(get_db_session),
):
    agent_user_id = verify_agent_jwt(x_agent_auth) or verify_agent_jwt(authorization)
    if not agent_user_id:
        raise HTTPException(status_code=401, detail="에이전트 로그인이 필요합니다.")
    user = (await session.execute(select(AgentUser).where(AgentUser.id == agent_user_id))).scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=404, detail="존재하지 않는 사용자입니다.")

    count = (
        await session.execute(select(func.count(AgentJob.id)).where(AgentJob.user_id == agent_user_id))
    ).scalar_one()
    if int(count or 0) >= MAX_JOBS_PER_USER:
        raise HTTPException(status_code=400, detail=f"예약 작업은 최대 {MAX_JOBS_PER_USER}개까지 만들 수 있어요.")

    try:
        validated = validate_recipe(body.recipe)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"유효하지 않은 작업 레시피입니다: {exc}")

    job = AgentJob(
        user_id=agent_user_id,
        title=body.title.strip(),
        goal=(body.goal or validated.goal or body.title).strip()[:300],
        recipe_json=validated.model_dump(),
        target_time=body.targetTime,
        repeat_type=body.repeatType,
        enabled=True,
    )
    session.add(job)
    await session.commit()
    await session.refresh(job)
    return {"job": job.to_public_dict()}


@router.patch("/agent/jobs/{job_id}/toggle", summary="예약 작업 켜기·끄기")
async def toggle_job(
    job_id: int,
    enabled: bool,
    x_agent_auth: str = Header(default="", alias="X-Agent-Auth"),
    authorization: str = Header(default="", alias="Authorization"),
    auth: str = Header(default="", alias="Auth"),
):
    agent_user_id = _resolve_self_user(x_agent_auth, authorization)
    if agent_user_id:
        async for session in get_db_session():
            job = (
                await session.execute(
                    select(AgentJob).where(AgentJob.id == job_id, AgentJob.user_id == agent_user_id)
                )
            ).scalar_one_or_none()
            if job is None:
                raise HTTPException(status_code=404, detail="예약 작업을 찾을 수 없습니다.")
            job.enabled = enabled
            await session.commit()
            await session.refresh(job)
            return {"job": job.to_public_dict()}

    row = await _call("PATCH", f"/{job_id}/toggle", first_token(auth, authorization), params={"enabled": enabled})
    return {"job": to_job(row) if isinstance(row, dict) else None}


@router.delete("/agent/jobs/{job_id}", summary="예약 작업 삭제")
async def delete_job(
    job_id: int,
    x_agent_auth: str = Header(default="", alias="X-Agent-Auth"),
    authorization: str = Header(default="", alias="Authorization"),
    auth: str = Header(default="", alias="Auth"),
):
    agent_user_id = _resolve_self_user(x_agent_auth, authorization)
    if agent_user_id:
        async for session in get_db_session():
            job = (
                await session.execute(
                    select(AgentJob).where(AgentJob.id == job_id, AgentJob.user_id == agent_user_id)
                )
            ).scalar_one_or_none()
            if job is None:
                raise HTTPException(status_code=404, detail="예약 작업을 찾을 수 없습니다.")
            await session.delete(job)
            await session.commit()
            return {"ok": True}

    await _call("DELETE", f"/{job_id}", first_token(auth, authorization))
    return {"ok": True}


@router.post("/agent/jobs/{job_id}/run", summary="예약 작업 지금 실행해 보기")
async def run_job_now(
    job_id: int,
    x_agent_auth: str = Header(default="", alias="X-Agent-Auth"),
    authorization: str = Header(default="", alias="Authorization"),
    auth: str = Header(default="", alias="Auth"),
):
    agent_user_id = _resolve_self_user(x_agent_auth, authorization)
    if agent_user_id:
        async for session in get_db_session():
            job = (
                await session.execute(
                    select(AgentJob).where(AgentJob.id == job_id, AgentJob.user_id == agent_user_id)
                )
            ).scalar_one_or_none()
            if job is None:
                raise HTTPException(status_code=404, detail="예약 작업을 찾을 수 없습니다.")
            outcome = await execute_and_record_job(session, job, manual=True)
            return {"ok": True, **outcome, "note": "실행을 마쳤어요."}

    await _call("POST", f"/{job_id}/test", first_token(auth, authorization))
    return {"ok": True, "note": "실행을 시작했어요. 조건이 맞으면 잠시 뒤 알림이 와요."}
