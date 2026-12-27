"""커뮤니티 봇 수동 트리거 내부 API (/internal/community-bot/*)."""
from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Header
from pydantic import BaseModel, ConfigDict

from app.api.internal.jobs import check_secret
from app.community.ai_curator import run_ai_curation_cycle
from app.community.worker import run_community_post_cycle, run_community_reply_cycle
from app.db.base import get_sessionmaker

router = APIRouter(prefix="/internal/community-bot", tags=["Internal"])


class TriggerRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    dryRun: bool = False
    force: bool = True


@router.post("/trigger-post", summary="커뮤니티 봇 게시글 1건 즉시 생성·발행")
async def trigger_post(
    body: TriggerRequest,
    x_internal_secret: str = Header(default="", alias="X-Internal-Secret"),
) -> Dict[str, Any]:
    check_secret(x_internal_secret)
    sm = get_sessionmaker()
    if sm is None:
        return await run_community_post_cycle(None, dry_run=body.dryRun, force=body.force)
    async with sm() as session:
        return await run_community_post_cycle(session, dry_run=body.dryRun, force=body.force)


@router.post("/trigger-reply", summary="커뮤니티 봇 댓글 1건 즉시 생성·발행")
async def trigger_reply(
    body: TriggerRequest,
    x_internal_secret: str = Header(default="", alias="X-Internal-Secret"),
) -> Dict[str, Any]:
    check_secret(x_internal_secret)
    sm = get_sessionmaker()
    if sm is None:
        return await run_community_reply_cycle(None, dry_run=body.dryRun, force=body.force)
    async with sm() as session:
        return await run_community_reply_cycle(session, dry_run=body.dryRun, force=body.force)


@router.post("/trigger-ai-curate", summary="횃불이 AI 자율 이슈 스캔 및 요약 발행")
async def trigger_ai_curate(
    body: TriggerRequest,
    x_internal_secret: str = Header(default="", alias="X-Internal-Secret"),
) -> Dict[str, Any]:
    check_secret(x_internal_secret)
    sm = get_sessionmaker()
    if sm is None:
        return await run_ai_curation_cycle(None, dry_run=body.dryRun, force=body.force)
    async with sm() as session:
        return await run_ai_curation_cycle(session, dry_run=body.dryRun, force=body.force)
