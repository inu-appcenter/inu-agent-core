"""커뮤니티 트랙 1 스케줄 실행 워커 (글 작성 + 학생/마중물 댓글)."""
from __future__ import annotations

import random
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.community.generator import ChatLLMFn, EmbedFn, default_chat_llm, default_embed_fn, generate_post, generate_reply
from app.community.portal_client import PortalCommunityClient
from app.community.seed_picker import CommunitySeed, collect_live_seeds, load_recent_seed_keys, pick_weighted_seed
from app.core.config import settings
from app.core.logging import logger
from app.db.models import CommunityBotLog
from app.proactive.nudge_guard import KST

BOT_SEED_REPLY_PROBABILITY = 0.30


async def _count_today_logs(session: AsyncSession, action_type: str, now_kst: datetime) -> int:
    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    start_of_day = local.replace(hour=0, minute=0, second=0, microsecond=0)
    cnt = (
        await session.execute(
            select(func.count(CommunityBotLog.id))
            .where(CommunityBotLog.action_type == action_type)
            .where(CommunityBotLog.created_at >= start_of_day)
        )
    ).scalar_one()
    return int(cnt or 0)


async def _load_recent_post_embeddings(session: AsyncSession, now_kst: datetime, days: int = 14) -> List[List[float]]:
    cutoff = now_kst - timedelta(days=days)
    rows = (
        await session.execute(
            select(CommunityBotLog.embedding_json)
            .where(CommunityBotLog.action_type == "post")
            .where(CommunityBotLog.created_at >= cutoff)
            .where(CommunityBotLog.embedding_json.is_not(None))
            .order_by(CommunityBotLog.created_at.desc())
            .limit(40)
        )
    ).scalars().all()
    return [r for r in rows if isinstance(r, list) and r]


def _choose_bot_for_seed(bots: List[Dict[str, Any]], seed: CommunitySeed, rng: random.Random) -> Optional[Dict[str, Any]]:
    eligible = [
        b for b in bots
        if int(b.get("todayPostCount") or 0) < int(b.get("dailyPostLimit") or 0)
    ]
    if not eligible:
        return None
    matched = [
        b for b in eligible
        if seed.category in str(b.get("preferredCategories") or "")
    ]
    return rng.choice(matched if matched else eligible)


def _select_reply_target(
    candidates: List[Dict[str, Any]],
    bots: List[Dict[str, Any]],
    now_kst: datetime,
    rng: random.Random,
) -> Optional[tuple[Dict[str, Any], Dict[str, Any]]]:
    eligible_bots = [
        b for b in bots
        if int(b.get("todayReplyCount") or 0) < int(b.get("dailyReplyLimit") or 0)
    ]
    if not eligible_bots:
        return None

    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    for cand in candidates:
        if int(cand.get("botReplyCount") or 0) > 0:
            continue
        created_raw = str(cand.get("createdAt") or "").strip()
        if created_raw:
            try:
                created_dt = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
                if created_dt.tzinfo is None:
                    created_dt = created_dt.replace(tzinfo=KST)
                age_min = (local - created_dt.astimezone(KST)).total_seconds() / 60.0
                if age_min < 10 or age_min > 180:
                    continue
            except ValueError:
                pass

        author_is_bot = bool(cand.get("authorIsBot"))
        author_code = cand.get("authorBotCode")
        if author_is_bot:
            if rng.random() > BOT_SEED_REPLY_PROBABILITY:
                continue
            pool = [
                b for b in eligible_bots
                if b.get("code") != author_code and bool(b.get("allowBotSeedReply", True))
            ]
        else:
            pool = eligible_bots

        if not pool:
            continue
        return cand, rng.choice(pool)
    return None


async def run_community_post_cycle(
    session: AsyncSession,
    now_kst: Optional[datetime] = None,
    *,
    portal_client: Optional[PortalCommunityClient] = None,
    llm_fn: ChatLLMFn = default_chat_llm,
    embed_fn: EmbedFn = default_embed_fn,
    dry_run: Optional[bool] = None,
    rng: Optional[random.Random] = None,
) -> Dict[str, Any]:
    local = now_kst or datetime.now(KST)
    local = local.astimezone(KST) if local.tzinfo else local.replace(tzinfo=KST)
    is_dry = settings.COMMUNITY_BOT_DRY_RUN if dry_run is None else dry_run
    r = rng or random.Random()

    if local.hour < 8:
        return {"status": "skipped_quiet_hours"}

    today_count = await _count_today_logs(session, "post", local)
    if today_count >= int(settings.COMMUNITY_BOT_DAILY_POST_LIMIT):
        return {"status": "skipped_daily_limit", "today": today_count}

    client = portal_client or PortalCommunityClient()
    bots = await client.get_active_bots()
    if not bots:
        return {"status": "skipped_no_active_bots"}

    cooldown_keys = await load_recent_seed_keys(session, local)
    candidates = await collect_live_seeds(session, local)
    seed = pick_weighted_seed(candidates, cooldown_keys, local, rng=r)
    if seed is None:
        return {"status": "skipped_no_seed"}

    bot = _choose_bot_for_seed(bots, seed, r)
    if bot is None:
        return {"status": "skipped_bot_limits"}

    recent_vecs = await _load_recent_post_embeddings(session, local)
    generated = await generate_post(
        bot=bot,
        seed=seed,
        recent_embeddings=recent_vecs,
        llm_fn=llm_fn,
        embed_fn=embed_fn,
    )
    if generated is None:
        return {"status": "generation_failed", "seed_key": seed.seed_key}

    category, title, content, vec = generated
    created_post_id: Optional[int] = None
    if not is_dry:
        created_post_id = await client.create_post(
            persona_code=str(bot["code"]),
            category=category,
            title=title,
            content=content,
            anonymous=True,
        )
        if created_post_id is None:
            return {"status": "publish_failed"}

    log_row = CommunityBotLog(
        action_type="post",
        persona_code=str(bot["code"]),
        seed_type=seed.seed_type,
        seed_key=seed.seed_key,
        created_post_id=created_post_id,
        title=title,
        content=content,
        embedding_json=vec,
        dry_run=is_dry,
        created_at=local,
    )
    session.add(log_row)
    await session.commit()
    logger.info(f"[COMMUNITY_BOT] post dry_run={is_dry} code={bot['code']} postId={created_post_id} title={title}")
    return {"status": "ok", "dry_run": is_dry, "post_id": created_post_id, "persona_code": bot["code"], "title": title}


async def run_community_reply_cycle(
    session: AsyncSession,
    now_kst: Optional[datetime] = None,
    *,
    portal_client: Optional[PortalCommunityClient] = None,
    llm_fn: ChatLLMFn = default_chat_llm,
    dry_run: Optional[bool] = None,
    rng: Optional[random.Random] = None,
) -> Dict[str, Any]:
    local = now_kst or datetime.now(KST)
    local = local.astimezone(KST) if local.tzinfo else local.replace(tzinfo=KST)
    is_dry = settings.COMMUNITY_BOT_DRY_RUN if dry_run is None else dry_run
    r = rng or random.Random()

    if local.hour < 8:
        return {"status": "skipped_quiet_hours"}

    today_count = await _count_today_logs(session, "reply", local)
    if today_count >= int(settings.COMMUNITY_BOT_DAILY_REPLY_LIMIT):
        return {"status": "skipped_daily_limit", "today": today_count}

    client = portal_client or PortalCommunityClient()
    bots = await client.get_active_bots()
    candidates = await client.get_candidates(hours=3, max_replies=1)
    if not bots or not candidates:
        return {"status": "skipped_no_candidates"}

    picked = _select_reply_target(candidates, bots, local, r)
    if picked is None:
        return {"status": "skipped_no_eligible_target"}

    target_post, bot = picked
    reply_text = await generate_reply(
        bot=bot,
        post_category=str(target_post.get("category") or "자유게시판"),
        post_title=str(target_post.get("title") or ""),
        post_content=str(target_post.get("content") or ""),
        campus_context="확인된 추가 캠퍼스 근거 없음 (현장 혼잡도/미확인 규정 단정 금지)",
        check_field_hallucination=True,
        llm_fn=llm_fn,
    )
    if reply_text is None:
        return {"status": "skipped_by_policy", "target_post_id": target_post.get("postId")}

    target_post_id = int(target_post["postId"])
    if not is_dry:
        reply_id = await client.create_reply(
            persona_code=str(bot["code"]),
            post_id=target_post_id,
            content=reply_text,
            anonymous=True,
        )
        if reply_id is None:
            return {"status": "publish_failed"}

    log_row = CommunityBotLog(
        action_type="reply",
        persona_code=str(bot["code"]),
        target_post_id=target_post_id,
        title=str(target_post.get("title") or ""),
        content=reply_text,
        dry_run=is_dry,
        created_at=local,
    )
    session.add(log_row)
    await session.commit()
    logger.info(f"[COMMUNITY_BOT] reply dry_run={is_dry} code={bot['code']} postId={target_post_id}")
    return {"status": "ok", "dry_run": is_dry, "target_post_id": target_post_id, "persona_code": bot["code"], "reply": reply_text}
