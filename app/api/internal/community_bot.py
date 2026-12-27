"""커뮤니티 봇 수동 트리거 내부 API (/internal/community-bot/*)."""
from __future__ import annotations

from typing import Any, Dict, List

from fastapi import APIRouter, Header, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from app.api.internal.jobs import check_secret
from app.community.ai_curator import OFFICIAL_AI_BOT_CODE, run_ai_curation_cycle
from app.community.worker import run_community_post_cycle, run_community_reply_cycle
from app.db.base import get_sessionmaker
from app.db.models import CommunityBotLog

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


@router.get("/ai-logs", summary="횃불이 AI 최근 채점·스킵·발행 로그 조회")
async def get_ai_logs(
    limit: int = Query(default=30, ge=1, le=100),
    x_internal_secret: str = Header(default="", alias="X-Internal-Secret"),
) -> Dict[str, Any]:
    check_secret(x_internal_secret)
    sm = get_sessionmaker()
    if sm is None:
        return {"ok": True, "data": []}
    async with sm() as session:
        rows = (
            await session.execute(
                select(CommunityBotLog)
                .where(CommunityBotLog.persona_code == OFFICIAL_AI_BOT_CODE)
                .order_by(CommunityBotLog.created_at.desc(), CommunityBotLog.id.desc())
                .limit(limit)
            )
        ).scalars().all()
        items: List[Dict[str, Any]] = [
            {
                "id": r.id,
                "actionType": r.action_type,
                "seedType": r.seed_type,
                "seedKey": r.seed_key,
                "title": r.title,
                "content": r.content,
                "createdPostId": r.created_post_id,
                "dryRun": bool(r.dry_run),
                "createdAt": r.created_at.isoformat() if r.created_at else "",
            }
            for r in rows
        ]
        return {"ok": True, "data": items}
