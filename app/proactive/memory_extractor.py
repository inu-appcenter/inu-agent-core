"""대화·검색 이력 비동기 자동 기억 추출 및 주간 기억 통합."""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

import numpy as np
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.anonymizer import sanitize_text
from app.core.logging import logger
from app.db.models import AgentMemory, utcnow
from app.proactive.gpu_gate import batch_llm_slot

MemoryLLMFn = Callable[[str], Awaitable[str]]

_JSON_BLOCK_RE = re.compile(r"\{.*\}", re.S)
_MIN_MESSAGE_CHARS = 12
_DEDUP_COSINE_THRESHOLD = 0.92
_ALLOWED_TYPES = {"FACT", "OPEN_INTENT", "PREFERENCE"}
_ALLOWED_CATEGORIES = {"academic", "scholarship", "job", "dorm", "club", "general"}
_CREDENTIAL_RE = re.compile(r"(비밀번호|password|패스워드|주민등록|계좌번호|카드번호)", re.I)

_GREETING_ONLY_RE = re.compile(r"^(안녕|안녕하세요|감사|감사합니다|고마워|네|응|오키|ok|좋아|알겠어|확인)[\s.!~?]*$", re.I)

_SYSTEM_PROMPT = (
    "인천대 학생의 대화에서 나중에 맞춤 공지·알림·답변에 활용할 가치가 있는 장기 정보만 최대 2개 추출하세요.\n"
    "단순 일회성 질문(오늘 학식, 단순 날씨 등)이나 학번·비밀번호·전화번호 같은 민감정보는 절대 추출하지 마세요.\n"
    '반드시 JSON만 반환하세요: {"memories":[{"factText":"간결한 한국어 한 문장(100자 이내)","memoryType":"FACT|OPEN_INTENT|PREFERENCE","category":"academic|scholarship|job|dorm|club|general","ttlDays":null}]}'
)


def should_extract_memory(user_message: str) -> bool:
    text = (user_message or "").strip()
    if len(text) < _MIN_MESSAGE_CHARS:
        return False
    if _GREETING_ONLY_RE.match(text):
        return False
    return True


def _cosine(a: List[float], b: List[float]) -> float:
    va = np.asarray(a, dtype=np.float32)
    vb = np.asarray(b, dtype=np.float32)
    na = float(np.linalg.norm(va))
    nb = float(np.linalg.norm(vb))
    if na == 0.0 or nb == 0.0 or va.shape != vb.shape:
        return 0.0
    return float(np.dot(va, vb) / (na * nb))


async def default_memory_llm(prompt: str) -> str:
    from app.core.config import settings
    from app.llm.client import llm_client

    async def _collect() -> str:
        parts: List[str] = []
        async for tok in llm_client.stream_chat(
            messages=[
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": prompt[:2500]},
            ],
            max_tokens=260,
            temperature=0.0,
        ):
            parts.append(tok)
        return "".join(parts)

    return await asyncio.wait_for(_collect(), timeout=float(settings.LLM_TIMEOUT_SECONDS))


async def extract_memories_from_turn(
    sessionmaker: async_sessionmaker[AsyncSession],
    user_id: str,
    user_message: str,
    assistant_reply: str = "",
    *,
    source: str = "AUTO_CHAT",
    llm_fn: Optional[MemoryLLMFn] = default_memory_llm,
    embedder=None,
) -> Dict[str, int]:
    """단일 대화/검색 턴에서 장기 기억을 추출해 중복 검사 후 저장한다."""
    if not user_id or not should_extract_memory(user_message) or llm_fn is None:
        return {"created": 0, "updated": 0, "skipped": 1}

    safe_user = sanitize_text(user_message)[:800]
    safe_reply = sanitize_text(assistant_reply)[:600]
    prompt = f"학생 질문: {safe_user}\n에이전트 답변 요약: {safe_reply}"

    try:
        async with batch_llm_slot():
            raw_reply = await llm_fn(prompt)
        match = _JSON_BLOCK_RE.search(raw_reply or "")
        if not match:
            return {"created": 0, "updated": 0, "skipped": 1}
        parsed = json.loads(match.group(0))
        items = parsed.get("memories") if isinstance(parsed, dict) else []
        if not isinstance(items, list) or not items:
            return {"created": 0, "updated": 0, "skipped": 1}
    except Exception as exc:
        logger.debug(f"[MEMORY_EXT] skipped ({type(exc).__name__})")
        return {"created": 0, "updated": 0, "skipped": 1}

    clean_items: List[Dict[str, Any]] = []
    for raw in items[:2]:
        if not isinstance(raw, dict):
            continue
        fact = sanitize_text(str(raw.get("factText") or "")).strip()[:200]
        if len(fact) < 6 or _CREDENTIAL_RE.search(fact):
            continue
        mtype = str(raw.get("memoryType") or "FACT").upper().strip()
        if mtype not in _ALLOWED_TYPES:
            mtype = "FACT"
        cat = str(raw.get("category") or "general").strip().lower()[:40]
        if cat not in _ALLOWED_CATEGORIES:
            cat = "general"
        ttl = raw.get("ttlDays")
        expires_at = None
        if isinstance(ttl, (int, float)) and 1 <= int(ttl) <= 365:
            expires_at = utcnow() + timedelta(days=int(ttl))
        elif mtype == "OPEN_INTENT":
            expires_at = utcnow() + timedelta(days=45)
        clean_items.append({"factText": fact, "memoryType": mtype, "category": cat, "expiresAt": expires_at})

    if not clean_items:
        return {"created": 0, "updated": 0, "skipped": 1}

    vectors: List[Optional[List[float]]] = [None] * len(clean_items)
    if embedder is not None:
        try:
            raw_vecs = await embedder.embed([c["factText"] for c in clean_items])
            for idx, v in enumerate(raw_vecs[: len(clean_items)]):
                if isinstance(v, list) and v:
                    vectors[idx] = v
        except Exception as exc:
            logger.debug(f"[MEMORY_EXT] embed skipped ({type(exc).__name__})")

    created = 0
    updated = 0
    async with sessionmaker() as session:
        now_utc = utcnow()
        existing_rows = [
            m
            for m in (
                await session.execute(
                    select(AgentMemory)
                    .where(AgentMemory.user_id == user_id)
                    .order_by(AgentMemory.id.desc())
                    .limit(40)
                )
            ).scalars().all()
            if m.expires_at is None
            or (m.expires_at if m.expires_at.tzinfo else m.expires_at.replace(tzinfo=timezone.utc)) > now_utc
        ]
        for item, vec in zip(clean_items, vectors):
            dup_target: Optional[AgentMemory] = None
            for ex in existing_rows:
                if ex.fact_text.strip() == item["factText"]:
                    dup_target = ex
                    break
                if vec is not None and ex.embedding is not None:
                    if _cosine(vec, ex.embedding) >= _DEDUP_COSINE_THRESHOLD:
                        dup_target = ex
                        break
            if dup_target is not None:
                dup_target.fact_text = item["factText"]
                dup_target.memory_type = item["memoryType"]
                dup_target.category = item["category"]
                dup_target.expires_at = item["expiresAt"]
                if vec is not None:
                    dup_target.embedding = vec
                updated += 1
            else:
                row = AgentMemory(
                    user_id=user_id,
                    fact_text=item["factText"],
                    category=item["category"],
                    source=(source or "AUTO_CHAT")[:16],
                    memory_type=item["memoryType"],
                    embedding=vec,
                    expires_at=item["expiresAt"],
                )
                session.add(row)
                existing_rows.append(row)
                created += 1
        await session.commit()
    return {"created": created, "updated": updated, "skipped": 0}


async def consolidate_all_memories(session: AsyncSession, now_utc: Optional[datetime] = None) -> Dict[str, int]:
    """만료된 기억을 일괄 정리한다(주간 배치)."""
    ref = now_utc or utcnow()
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    res = await session.execute(
        delete(AgentMemory).where(
            AgentMemory.expires_at.is_not(None),
            AgentMemory.expires_at <= ref,
        )
    )
    await session.commit()
    return {"expired_deleted": int(res.rowcount or 0)}
