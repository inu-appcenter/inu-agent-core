"""범용 Schema-Driven 데이터 검증 내부 API (/internal/agent/verify/*)."""
from __future__ import annotations

from typing import Any, Dict, List

from fastapi import APIRouter, Header, HTTPException, status
from sqlalchemy import select

from app.api.internal.jobs import check_secret
from app.db.base import get_sessionmaker
from app.verify.runner import get_job_status, schedule_verify_job, validate_callback_url
from app.verify.schemas import VerifyJobRequest, VerifySubscriptionUpsertRequest
from app.verify.subscription_models import VerifySubscription

router = APIRouter(prefix="/internal/agent/verify", tags=["Internal"])


@router.post("/jobs", status_code=status.HTTP_202_ACCEPTED, summary="범용 데이터 검증 잡 비동기 등록")
async def submit_verify_job(
    req: VerifyJobRequest,
    x_internal_secret: str = Header(default="", alias="X-Internal-Secret"),
) -> Dict[str, Any]:
    check_secret(x_internal_secret)
    try:
        validate_callback_url(req.callbackUrl)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    scheduled = await schedule_verify_job(req)
    return {
        "jobId": req.jobId,
        "status": "ACCEPTED" if scheduled else "DUPLICATE",
    }


@router.get("/jobs/{job_id}", summary="범용 데이터 검증 잡 상태 조회")
async def fetch_verify_job_status(
    job_id: str,
    x_internal_secret: str = Header(default="", alias="X-Internal-Secret"),
) -> Dict[str, Any]:
    check_secret(x_internal_secret)
    state = await get_job_status(job_id)
    if state is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job not found")
    return state


@router.put("/subscriptions/{subscription_id}", summary="변경 스트림 검증 구독 등록/수정")
async def upsert_verify_subscription(
    subscription_id: str,
    req: VerifySubscriptionUpsertRequest,
    x_internal_secret: str = Header(default="", alias="X-Internal-Secret"),
) -> Dict[str, Any]:
    check_secret(x_internal_secret)
    try:
        validate_callback_url(req.callbackUrl)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    sm = get_sessionmaker()
    if sm is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="DB unavailable")

    async with sm() as session:
        existing = await session.get(VerifySubscription, subscription_id)
        if existing is None:
            sub = VerifySubscription(
                subscription_id=subscription_id,
                domain=req.domain,
                callback_url=req.callbackUrl,
                mode=req.mode,
                match_topic=req.matchTopic,
                item_schema_json=req.itemSchema,
                instructions=req.instructions,
                max_jobs_per_day=req.maxJobsPerDay,
                enabled=req.enabled,
            )
            session.add(sub)
        else:
            topic_changed = existing.match_topic != req.matchTopic
            existing.domain = req.domain
            existing.callback_url = req.callbackUrl
            existing.mode = req.mode
            existing.match_topic = req.matchTopic
            existing.item_schema_json = req.itemSchema
            existing.instructions = req.instructions
            existing.max_jobs_per_day = req.maxJobsPerDay
            existing.enabled = req.enabled
            if topic_changed:
                existing.topic_embedding = None
        await session.commit()

    return {"subscriptionId": subscription_id, "domain": req.domain, "enabled": req.enabled}


@router.get("/subscriptions", summary="변경 스트림 검증 구독 목록 조회")
async def list_verify_subscriptions(
    x_internal_secret: str = Header(default="", alias="X-Internal-Secret"),
) -> List[Dict[str, Any]]:
    check_secret(x_internal_secret)
    sm = get_sessionmaker()
    if sm is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="DB unavailable")

    async with sm() as session:
        rows = (await session.execute(select(VerifySubscription))).scalars().all()
    return [
        {
            "subscriptionId": r.subscription_id,
            "domain": r.domain,
            "callbackUrl": r.callback_url,
            "mode": r.mode,
            "matchTopic": r.match_topic,
            "maxJobsPerDay": r.max_jobs_per_day,
            "enabled": r.enabled,
            "jobsToday": r.jobs_today,
        }
        for r in rows
    ]


@router.delete("/subscriptions/{subscription_id}", summary="변경 스트림 검증 구독 삭제")
async def delete_verify_subscription(
    subscription_id: str,
    x_internal_secret: str = Header(default="", alias="X-Internal-Secret"),
) -> Dict[str, Any]:
    check_secret(x_internal_secret)
    sm = get_sessionmaker()
    if sm is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="DB unavailable")

    async with sm() as session:
        existing = await session.get(VerifySubscription, subscription_id)
        if existing is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="subscription not found")
        await session.delete(existing)
        await session.commit()
    return {"subscriptionId": subscription_id, "deleted": True}
