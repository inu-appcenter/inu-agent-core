"""선제적 개인화 에이전트 내부 API (/internal/agent/proactive/*)."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.internal.jobs import check_secret
from app.db.base import get_db_session
from app.proactive.notice_extractor import RawNotice, default_llm_extract
from app.proactive.nudge_guard import KST
from app.proactive.service import ingest_and_dispatch_notice, run_briefings_for_time

router = APIRouter(prefix="/internal/agent/proactive", tags=["Internal"])


class RunBriefingsRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    nowIso: Optional[str] = None
    weather: Optional[str] = None
    schedulesByUser: Optional[Dict[str, List[Dict[str, str]]]] = Field(default=None)


@router.post("/ingest-notice", summary="공지 1회 구조화 및 매칭 선톡 발송")
async def ingest_notice(
    raw: RawNotice,
    x_internal_secret: str = Header(default="", alias="X-Internal-Secret"),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    check_secret(x_internal_secret)
    return await ingest_and_dispatch_notice(session, raw, llm_fn=default_llm_extract)


@router.post("/run-briefings", summary="지정 시각 대상 아침 브리핑 실행")
async def run_briefings(
    body: RunBriefingsRequest,
    x_internal_secret: str = Header(default="", alias="X-Internal-Secret"),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    check_secret(x_internal_secret)
    now_kst = datetime.now(KST)
    if body.nowIso:
        parsed = datetime.fromisoformat(body.nowIso.replace("Z", "+00:00"))
        now_kst = parsed.astimezone(KST) if parsed.tzinfo else parsed.replace(tzinfo=KST)
    return await run_briefings_for_time(
        session,
        now_kst=now_kst,
        schedules_by_user=body.schedulesByUser,
        weather=body.weather,
    )
