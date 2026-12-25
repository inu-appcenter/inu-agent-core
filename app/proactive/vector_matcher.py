"""KURE-v1 임베딩 기반 공지 <-> 사용자 기억(AgentMemory) 역매칭 엔진."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Set

import numpy as np
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.anonymizer import sanitize_text
from app.core.logging import logger
from app.db.models import AgentMemory, AgentProfile, NoticeStructuredCache
from app.proactive.channels import ChannelAdapter
from app.proactive.composer import ComposedProactive, _CATEGORY_KO
from app.proactive.open_loops import upsert_open_loop_from_notice

DEFAULT_MATCH_THRESHOLD = 0.75
_EXPECTED_DIM = 1024


@dataclass(frozen=True)
class MemoryMatch:
    user_id: str
    memory_id: int
    fact_text: str
    similarity: float


def _cosine(a: List[float], b: List[float]) -> float:
    va = np.asarray(a, dtype=np.float32)
    vb = np.asarray(b, dtype=np.float32)
    na = float(np.linalg.norm(va))
    nb = float(np.linalg.norm(vb))
    if na == 0.0 or nb == 0.0 or va.shape != vb.shape:
        return 0.0
    return float(np.dot(va, vb) / (na * nb))


async def match_memories_for_notice(
    session: AsyncSession,
    notice: NoticeStructuredCache,
    *,
    threshold: float = DEFAULT_MATCH_THRESHOLD,
    limit: int = 200,
) -> List[MemoryMatch]:
    """신규 공지 임베딩으로 유사한 기억을 가진 유저(유저당 최고점 1건)를 역조회한다."""
    emb = notice.embedding
    if emb is None or len(emb) == 0:
        return []
    now_utc = datetime.now(timezone.utc)
    bind = session.get_bind()
    is_pg = bind is not None and bind.dialect.name == "postgresql"

    best_by_user: Dict[str, MemoryMatch] = {}
    if is_pg and len(emb) == _EXPECTED_DIM:
        vec_literal = "[" + ",".join(f"{float(x):.6f}" for x in emb) + "]"
        sql = text(
            """
            SELECT DISTINCT ON (user_id) id, user_id, fact_text,
                   1.0 - (embedding <=> CAST(:vec AS halfvec(1024))) AS sim
            FROM agent_memories
            WHERE embedding IS NOT NULL
              AND (expires_at IS NULL OR expires_at > :now_utc)
            ORDER BY user_id, embedding <=> CAST(:vec AS halfvec(1024)) ASC
            LIMIT :lim
            """
        )
        rows = (await session.execute(sql, {"vec": vec_literal, "now_utc": now_utc, "lim": limit})).all()
        for mem_id, uid, fact, sim in rows:
            score = float(sim or 0.0)
            if score >= threshold:
                best_by_user[uid] = MemoryMatch(user_id=uid, memory_id=int(mem_id), fact_text=str(fact), similarity=score)
    else:
        mem_rows = (
            await session.execute(
                select(AgentMemory)
                .where(AgentMemory.embedding.is_not(None))
                .order_by(AgentMemory.id.desc())
                .limit(500)
            )
        ).scalars().all()
        for m in mem_rows:
            if m.expires_at is not None:
                exp = m.expires_at if m.expires_at.tzinfo else m.expires_at.replace(tzinfo=timezone.utc)
                if exp <= now_utc:
                    continue
            if not m.embedding:
                continue
            score = _cosine(emb, m.embedding)
            if score < threshold:
                continue
            prev = best_by_user.get(m.user_id)
            if prev is None or score > prev.similarity:
                best_by_user[m.user_id] = MemoryMatch(
                    user_id=m.user_id,
                    memory_id=m.id,
                    fact_text=m.fact_text,
                    similarity=score,
                )

    return sorted(best_by_user.values(), key=lambda x: -x.similarity)


async def dispatch_vector_matched_notice(
    session: AsyncSession,
    notice: NoticeStructuredCache,
    already_sent_user_ids: Set[str],
    now_kst: datetime,
    adapters: Dict[str, ChannelAdapter],
    threshold: float = DEFAULT_MATCH_THRESHOLD,
) -> Dict[str, int]:
    """벡터 역매칭에 걸린 유저에게 개인화 근거를 명시한 선톡을 발송한다."""
    from app.proactive.service import _deliver_to_user

    # rollback() 이후 ORM lazy reload(MissingGreenlet) 방지를 위해 스칼라 값을 미리 추출한다.
    notice_key = notice.notice_key
    notice_title = notice.title
    notice_summary = notice.summary
    notice_category = notice.category
    notice_is_result = bool(notice.is_result_notice)
    notice_url = notice.url if (notice.url or "").startswith(("https://", "http://")) else ""
    cat_ko = _CATEGORY_KO.get(notice_category, "일반")

    matches = await match_memories_for_notice(session, notice, threshold=threshold)
    candidates = [m for m in matches if m.user_id not in already_sent_user_ids]
    if not candidates:
        return {"matched": 0, "sent": 0}

    uids = [c.user_id for c in candidates]
    profiles = (
        await session.execute(
            select(AgentProfile).where(
                AgentProfile.user_id.in_(uids),
                AgentProfile.proactive_opt_in.is_(True),
            )
        )
    ).scalars().all()
    prof_by_uid = {p.user_id: p for p in profiles}

    source_type = "RESULT_ALERT" if notice_is_result else "NOTICE_ALERT"
    event_key = f"vecmatch:{notice_key}"
    sent = 0
    for c in candidates:
        prof = prof_by_uid.get(c.user_id)
        if prof is None:
            continue
        try:
            hint = sanitize_text(c.fact_text)[:60]
            body_lines = [
                f"지난번에 관심 두셨던 '{hint}' 관련 공지가 올라왔어요.",
                sanitize_text(notice_title),
            ]
            if notice_summary:
                body_lines.append(sanitize_text(notice_summary)[:160])
            actions: List[Dict[str, Any]] = [
                {"type": "PROMPT", "label": "내용 자세히 보기", "prompt": f"'{notice_title}' 공지 핵심 조건과 일정 알려줘"},
                {"type": "PROMPT", "label": "마감 리마인더", "prompt": f"'{notice_title}' 마감 전날 알려줘"},
            ]
            if notice_url:
                actions.append({"type": "LINK", "label": "원문 열기", "url": notice_url})

            composed = ComposedProactive(
                title=f"[맞춤] {sanitize_text(notice_title)[:36]}",
                body="\n".join(body_lines),
                cards=[
                    {
                        "card_type": "LIST_CARD",
                        "title": "결과 발표 안내" if notice_is_result else "관심 주제 새 공지",
                        "items": [{"title": notice_title, "subtitle": f"근거: {hint}", "link": notice_url or None}],
                    }
                ],
                actions=actions,
                topic_tags=[notice_category, cat_ko, source_type],
            )
            ok, _reason = await _deliver_to_user(session, prof, event_key, source_type, composed, adapters, now_kst)
            if ok:
                sent += 1
                fresh_notice = (
                    await session.execute(
                        select(NoticeStructuredCache).where(NoticeStructuredCache.notice_key == notice_key)
                    )
                ).scalar_one_or_none()
                if fresh_notice is not None:
                    await upsert_open_loop_from_notice(session, c.user_id, fresh_notice)
                    await session.commit()
        except Exception as exc:
            await session.rollback()
            logger.warning(f"[VEC_MATCH] deliver failed user={c.user_id} ({type(exc).__name__})")
    return {"matched": len(candidates), "sent": sent}
