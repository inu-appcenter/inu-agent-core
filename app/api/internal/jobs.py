"""
서버 간 내부 API: 인팁 서버 스케줄러가 기한 된 AGENT_RECIPE 작업을 실행하라고 부른다.

- 인증: X-Internal-Secret == INU_INTERNAL_S2S_SECRET. 비밀값이 설정되지 않았으면 API를 끈다(401).
- 공개 라우터(/api/v1)와 분리해 /internal 아래에 둔다.
"""
import asyncio
import hmac

from fastapi import APIRouter, Header, HTTPException

from app.agent.jobs.runner import MAX_FAILURES, JobRunRequest, JobRunResult, run_job
from app.agent.jobs.store import job_state_store
from app.core.config import settings
from app.core.logging import logger

RUN_TIMEOUT_SECONDS = 60

router = APIRouter(prefix="/internal/agent/jobs", tags=["Internal"])


def check_secret(given: str) -> None:
    expected = settings.INU_INTERNAL_S2S_SECRET or ""
    if not expected or not given or not hmac.compare_digest(given.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="unauthorized")


@router.post("/run", response_model=JobRunResult)
async def run(req: JobRunRequest, x_internal_secret: str = Header(default="", alias="X-Internal-Secret")) -> JobRunResult:
    check_secret(x_internal_secret)
    try:
        return await asyncio.wait_for(run_job(req), timeout=RUN_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        # 시간 초과도 실패로 센다(다시 만들기가 매번 오래 걸리는 작업이 끝없이 돌지 않도록)
        fails = await job_state_store.record_failure(str(req.reminderId))
        logger.warning(f"[JOB] reminder={req.reminderId} timed out (연속 실패 {fails}회)")
        return JobRunResult(status="failed" if fails >= MAX_FAILURES else "error",
                            detail=f"{RUN_TIMEOUT_SECONDS}초 안에 끝나지 않음 (연속 실패 {fails}회)")
