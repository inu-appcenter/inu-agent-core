"""범용 Schema-Driven 데이터 검증 내부 API (/internal/agent/verify/*)."""
from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Header, HTTPException, status

from app.api.internal.jobs import check_secret
from app.verify.runner import get_job_status, schedule_verify_job, validate_callback_url
from app.verify.schemas import VerifyJobRequest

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
