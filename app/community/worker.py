"""커뮤니티 트랙 1 에이전트 주도 실행 워커 (실시간 브리핑 + 2단계 기획 + 선택적 RAG + 댓글 다건 폴백)."""
from __future__ import annotations

import random
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.community.campus_briefing import gather_live_campus_briefing, lookup_inu_fact
from app.community.generator import (
    ChatLLMFn,
    EmbedFn,
    RagLookupFn,
    default_chat_llm,
    default_embed_fn,
    generate_post,
    generate_reply,
    plan_community_post,
)
from app.community.portal_client import PortalCommunityClient
from app.community.runtime_config import is_within_active_hours, load_runtime_config
from app.community.schedule_plan import reply_delay_minutes_for_post, target_reply_count_for_post
from app.community.seed_picker import load_recent_seed_keys
from app.core.config import settings
from app.core.logging import logger
from app.db.models import CommunityBotLog
from app.proactive.nudge_guard import KST

BOT_SEED_REPLY_PROBABILITY = 0.50
ORGANIC_TRAFFIC_DAMPEN_THRESHOLD = 3
CAMPUS_FACT_MODE_PROBABILITY = 0.35
MAX_REPLY_CANDIDATE_ATTEMPTS = 5


async def _count_today_logs(session: Optional[AsyncSession], action_type: str, now_kst: datetime) -> int:
    if session is None:
        return 0
    try:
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
    except Exception as exc:
        logger.debug(f"[COMMUNITY_BOT] count logs fallback ({type(exc).__name__})")
        return 0


async def _load_recent_post_embeddings(session: Optional[AsyncSession], now_kst: datetime, days: int = 14) -> List[List[float]]:
    if session is None:
        return []
    try:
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
    except Exception as exc:
        logger.debug(f"[COMMUNITY_BOT] load embeddings fallback ({type(exc).__name__})")
        return []


async def _safe_record_log(session: Optional[AsyncSession], row: CommunityBotLog) -> None:
    if session is None:
        return
    try:
        session.add(row)
        await session.commit()
    except Exception as exc:
        logger.warning(f"[COMMUNITY_BOT] log write skipped ({type(exc).__name__})")
        try:
            await session.rollback()
        except Exception:
            pass


async def _load_post_bot_reply_history(
    session: Optional[AsyncSession],
    post_ids: Sequence[int],
) -> Dict[int, Tuple[set[str], List[str]]]:
    """후보 게시글별로 이미 댓글을 단 봇 코드 집합과 기존 댓글 텍스트 목록을 조회한다."""
    if session is None or not post_ids:
        return {}
    try:
        rows = (
            await session.execute(
                select(
                    CommunityBotLog.target_post_id,
                    CommunityBotLog.persona_code,
                    CommunityBotLog.content,
                )
                .where(CommunityBotLog.action_type == "reply")
                .where(CommunityBotLog.target_post_id.in_(list(post_ids)))
                .order_by(CommunityBotLog.created_at.asc())
            )
        ).all()
        history: Dict[int, Tuple[set[str], List[str]]] = {}
        for post_id, persona_code, content in rows:
            if post_id is None:
                continue
            pid = int(post_id)
            codes, texts = history.setdefault(pid, (set(), []))
            if persona_code:
                codes.add(str(persona_code))
            if content:
                texts.append(str(content).strip())
        return history
    except Exception as exc:
        logger.debug(f"[COMMUNITY_BOT] load reply history fallback ({type(exc).__name__})")
        return {}


def _select_reply_targets(
    candidates: List[Dict[str, Any]],
    bots: List[Dict[str, Any]],
    now_kst: datetime,
    rng: random.Random,
    *,
    force: bool = False,
    max_targets: int = MAX_REPLY_CANDIDATE_ATTEMPTS,
    replied_bots_by_post: Optional[Dict[int, set[str]]] = None,
) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
    eligible_bots = [
        b for b in bots
        if force or int(b.get("todayReplyCount") or 0) < int(b.get("dailyReplyLimit") or 0)
    ]
    if not eligible_bots:
        return []

    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    targets: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    for cand in candidates:
        if len(targets) >= max_targets:
            break
        post_id = int(cand.get("postId") or 0)
        author_is_bot = bool(cand.get("authorIsBot"))
        bot_reply_count = int(cand.get("botReplyCount") or 0)
        if not force:
            target_count = target_reply_count_for_post(post_id, author_is_bot)
            if target_count <= 0 or bot_reply_count >= target_count:
                continue
        created_raw = str(cand.get("createdAt") or "").strip()
        if created_raw and not force:
            try:
                created_dt = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
                if created_dt.tzinfo is None:
                    created_dt = created_dt.replace(tzinfo=KST)
                age_min = (local - created_dt.astimezone(KST)).total_seconds() / 60.0
                min_delay = reply_delay_minutes_for_post(post_id, reply_index=bot_reply_count)
                if age_min < min_delay or age_min > 180:
                    continue
            except ValueError:
                logger.debug(f"[COMMUNITY_BOT] skip candidate with invalid createdAt={created_raw}")
                continue

        author_code = cand.get("authorBotCode")
        already_replied = (replied_bots_by_post or {}).get(post_id, set())
        if author_is_bot:
            pool = [
                b for b in eligible_bots
                if b.get("code") != author_code
                and b.get("code") not in already_replied
                and bool(b.get("allowBotSeedReply", True))
            ]
        else:
            pool = [b for b in eligible_bots if b.get("code") not in already_replied]

        if not pool:
            continue
        targets.append((cand, rng.choice(pool)))
    return targets


async def run_community_post_cycle(
    session: Optional[AsyncSession],
    now_kst: Optional[datetime] = None,
    *,
    portal_client: Optional[PortalCommunityClient] = None,
    llm_fn: ChatLLMFn = default_chat_llm,
    embed_fn: EmbedFn = default_embed_fn,
    rag_fn: Optional[RagLookupFn] = lookup_inu_fact,
    dry_run: Optional[bool] = None,
    force: bool = False,
    rng: Optional[random.Random] = None,
) -> Dict[str, Any]:
    local = now_kst or datetime.now(KST)
    local = local.astimezone(KST) if local.tzinfo else local.replace(tzinfo=KST)
    is_dry = settings.COMMUNITY_BOT_DRY_RUN if dry_run is None else dry_run
    r = rng or random.Random()

    client = portal_client or PortalCommunityClient()
    runtime_cfg = await load_runtime_config(client)
    policy = runtime_cfg.policy

    if not force and not is_within_active_hours(local.hour, policy.active_start_hour, policy.active_end_hour):
        return {"status": "skipped_quiet_hours"}

    if not force:
        if not runtime_cfg.flags.get("postEnabled", False):
            return {"status": "skipped_feature_flag_disabled"}
        today_count = await _count_today_logs(session, "post", local)
        if today_count >= policy.daily_post_limit:
            return {"status": "skipped_daily_limit", "today": today_count}

    if not runtime_cfg.bot_categories:
        return {"status": "skipped_no_allowed_categories"}

    recent_posts: List[Dict[str, Any]] = []
    try:
        recent_posts = await client.get_candidates(hours=48 if force else 2, max_replies=10)
    except Exception as exc:
        logger.warning(f"[COMMUNITY_BOT] post cycle get_candidates failed ({type(exc).__name__})")
        recent_posts = []

    if not force:
        organic_count = sum(1 for c in recent_posts if not bool(c.get("authorIsBot")))
        if organic_count >= ORGANIC_TRAFFIC_DAMPEN_THRESHOLD:
            return {"status": "skipped_organic_traffic", "organic_count": organic_count}

    bots = await client.get_active_bots()
    if not bots:
        return {"status": "skipped_no_active_bots"}

    eligible_bots = (
        bots
        if force
        else [b for b in bots if int(b.get("todayPostCount") or 0) < int(b.get("dailyPostLimit") or 0)]
    )
    if not eligible_bots:
        return {"status": "skipped_bot_limits"}
    bot = r.choice(eligible_bots)

    # 바로생성(force=True)에서도 최근 24시간 주제 쿨다운은 유지해 같은 주제 연타를 방지한다.
    cooldown_days = 1 if force else 14
    cooldown_keys: set[str] = set()
    if session is not None:
        try:
            cooldown_keys = await load_recent_seed_keys(session, local, days=cooldown_days)
        except Exception as exc:
            logger.warning(f"[COMMUNITY_BOT] load_recent_seed_keys failed ({type(exc).__name__})")
            if not force:
                return {"status": "skipped_cooldown_unavailable"}
            cooldown_keys = set()

    recent_titles = [str(p.get("title") or "").strip() for p in recent_posts if p.get("title")]
    briefing = await gather_live_campus_briefing(
        session,
        local,
        recent_post_titles=recent_titles,
        cooldown_keys=cooldown_keys,
    )

    campus_fact_prob = max(0.0, min(1.0, policy.campus_fact_ratio / 100.0))
    roll = r.random()
    if briefing.has_fact_sources() and roll < campus_fact_prob:
        target_mode = "campus_fact"
    elif roll < campus_fact_prob + (1.0 - campus_fact_prob) * 0.55:
        target_mode = "seasonal_campus"
    else:
        target_mode = "timely_everyday"
    plan = await plan_community_post(
        bot=bot,
        briefing=briefing,
        cooldown_keys=cooldown_keys,
        target_mode=target_mode,
        allowed_categories=runtime_cfg.bot_categories,
        llm_fn=llm_fn,
    )
    if plan is None:
        return {"status": "planning_failed", "target_mode": target_mode}

    verified_fact: Optional[str] = None
    if rag_fn is not None and plan.get("rag_query"):
        verified_fact = await rag_fn(plan["rag_query"])

    recent_vecs = await _load_recent_post_embeddings(session, local)
    generated = await generate_post(
        bot=bot,
        briefing=briefing,
        plan=plan,
        verified_fact=verified_fact,
        recent_embeddings=recent_vecs,
        allowed_categories=runtime_cfg.bot_categories,
        llm_fn=llm_fn,
        embed_fn=embed_fn,
    )
    if generated is None:
        return {"status": "generation_failed", "topic_key": plan.get("topic_key")}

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
            seed_type=plan["mode"],
            seed_key=plan["topic_key"],
            created_post_id=created_post_id,
            title=title,
            content=content,
            embedding_json=vec,
            dry_run=False,
            created_at=local,
        )
        await _safe_record_log(session, log_row)
    logger.info(
        f"[COMMUNITY_BOT] post dry_run={is_dry} force={force} mode={plan['mode']} "
        f"topic={plan['topic_key']} rag={bool(verified_fact)} code={bot['code']} postId={created_post_id} title={title}"
    )
    return {
        "status": "ok",
        "dry_run": is_dry,
        "mode": plan["mode"],
        "topic_key": plan["topic_key"],
        "rag_used": bool(verified_fact),
        "post_id": created_post_id,
        "persona_code": bot["code"],
        "category": category,
        "title": title,
        "content": content,
    }


async def run_community_reply_cycle(
    session: Optional[AsyncSession],
    now_kst: Optional[datetime] = None,
    *,
    portal_client: Optional[PortalCommunityClient] = None,
    llm_fn: ChatLLMFn = default_chat_llm,
    rag_fn: Optional[RagLookupFn] = lookup_inu_fact,
    dry_run: Optional[bool] = None,
    force: bool = False,
    rng: Optional[random.Random] = None,
) -> Dict[str, Any]:
    local = now_kst or datetime.now(KST)
    local = local.astimezone(KST) if local.tzinfo else local.replace(tzinfo=KST)
    is_dry = settings.COMMUNITY_BOT_DRY_RUN if dry_run is None else dry_run
    r = rng or random.Random()

    if not force and 2 <= local.hour < 8:
        return {"status": "skipped_quiet_hours"}

    if not force:
        today_count = await _count_today_logs(session, "reply", local)
        if today_count >= int(settings.COMMUNITY_BOT_DAILY_REPLY_LIMIT):
            return {"status": "skipped_daily_limit", "today": today_count}

    client = portal_client or PortalCommunityClient()
    if not force:
        try:
            flags = await client.get_feature_flags()
        except Exception as exc:
            logger.warning(f"[COMMUNITY_BOT] reply flag check failed ({type(exc).__name__})")
            return {"status": "skipped_feature_flag_disabled"}
        if isinstance(flags, dict) and not flags.get("replyEnabled", False):
            return {"status": "skipped_feature_flag_disabled"}

    candidates = await client.get_candidates(hours=24 if force else 3, max_replies=5 if force else 3)
    if not force:
        cutoff_2h = local - timedelta(hours=2)
        organic_count = 0
        for c in candidates:
            if bool(c.get("authorIsBot")):
                continue
            raw_dt = str(c.get("createdAt") or "").strip()
            if not raw_dt:
                continue
            try:
                dt = datetime.fromisoformat(raw_dt.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=KST)
                if dt.astimezone(KST) >= cutoff_2h:
                    organic_count += 1
            except ValueError:
                continue
        if organic_count >= ORGANIC_TRAFFIC_DAMPEN_THRESHOLD:
            return {"status": "skipped_organic_traffic", "organic_count": organic_count}

    bots = await client.get_active_bots()
    if not bots or not candidates:
        return {"status": "skipped_no_candidates"}

    candidate_post_ids = [int(c["postId"]) for c in candidates if c.get("postId") is not None]
    reply_history = await _load_post_bot_reply_history(session, candidate_post_ids)
    replied_bots_map = {pid: codes for pid, (codes, _) in reply_history.items()}

    targets = _select_reply_targets(
        candidates,
        bots,
        local,
        r,
        force=force,
        replied_bots_by_post=replied_bots_map,
    )
    if not targets:
        return {"status": "skipped_no_eligible_target"}

    briefing = await gather_live_campus_briefing(session, local)
    tried_post_ids: List[int] = []

    for target_post, bot in targets:
        target_post_id = int(target_post["postId"])
        tried_post_ids.append(target_post_id)
        existing_texts = reply_history.get(target_post_id, (set(), []))[1]
        try:
            reply_text = await generate_reply(
                bot=bot,
                post_category=str(target_post.get("category") or "자유게시판"),
                post_title=str(target_post.get("title") or ""),
                post_content=str(target_post.get("content") or ""),
                briefing=briefing,
                existing_replies=existing_texts,
                check_field_hallucination=True,
                llm_fn=llm_fn,
                rag_fn=rag_fn,
            )
        except Exception as exc:
            logger.warning(f"[COMMUNITY_BOT] reply candidate {target_post_id} failed ({type(exc).__name__})")
            continue
        if reply_text is None:
            continue

        if not is_dry:
            reply_id = await client.create_reply(
                persona_code=str(bot["code"]),
                post_id=target_post_id,
                content=reply_text,
                anonymous=True,
            )
            if reply_id is None:
                return {"status": "publish_failed", "target_post_id": target_post_id}

            log_row = CommunityBotLog(
                action_type="reply",
                persona_code=str(bot["code"]),
                target_post_id=target_post_id,
                title=str(target_post.get("title") or ""),
                content=reply_text,
                dry_run=False,
                created_at=local,
            )
            await _safe_record_log(session, log_row)
        logger.info(
            f"[COMMUNITY_BOT] reply dry_run={is_dry} force={force} "
            f"code={bot['code']} postId={target_post_id} tried={tried_post_ids}"
        )
        return {
            "status": "ok",
            "dry_run": is_dry,
            "target_post_id": target_post_id,
            "persona_code": bot["code"],
            "reply": reply_text,
            "tried_post_ids": tried_post_ids,
        }

    return {"status": "skipped_by_policy", "tried_post_ids": tried_post_ids}
