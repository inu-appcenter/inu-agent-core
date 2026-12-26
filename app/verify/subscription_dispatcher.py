"""크롤러 변경 스트림 기반 범용 구독 디스패처.

새로 수집되거나 본문 해시가 바뀐 페이지를 활성 VerifySubscription의 match_topic과
임베딩 코사인 유사도로 1차 필터링하고, 일일 상한 내 구독에 대해서만 제안 추출·콜백을 전송한다.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, List, Optional, Sequence
from urllib.parse import urlparse

import numpy as np
from sqlalchemy import select

from app.core.logging import logger
from app.verify.corpus import CorpusPage, _extract_path_key
from app.verify.extractor import LLMCallFn, extract_proposals
from app.verify.runner import post_callback, validate_callback_url
from app.verify.schemas import VerifyCallbackPayload, VerifyJobRequest
from app.verify.subscription_models import VerifySubscription
from app.verify.validator import validate_candidates

_KST = timezone(timedelta(hours=9))
_DEFAULT_SIM_THRESHOLD = 0.42


@dataclass(frozen=True)
class ChangedPageEvent:
    url: str
    title: str
    body_text: str
    content_hash: str
    published_at: Optional[datetime] = None


def _cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    va = np.asarray(a, dtype=np.float32)
    vb = np.asarray(b, dtype=np.float32)
    if va.shape != vb.shape or va.size == 0:
        return 0.0
    denom = float(np.linalg.norm(va) * np.linalg.norm(vb))
    if denom == 0.0:
        return 0.0
    return float(np.dot(va, vb) / denom)


def _today_kst() -> str:
    return datetime.now(_KST).date().isoformat()


def _make_stream_job_id(sub_id: str, content_hash: str) -> str:
    digest = hashlib.sha256(f"{sub_id}:{content_hash}".encode("utf-8")).hexdigest()[:12]
    safe_sub = sub_id[:80]
    return f"stream_{safe_sub}__{digest}"


async def dispatch_verify_subscriptions(
    sessionmaker: Any,
    changed_pages: Sequence[ChangedPageEvent],
    *,
    embedder: Any = None,
    llm_fn: Optional[LLMCallFn] = None,
    http_client: Any = None,
    similarity_threshold: float = _DEFAULT_SIM_THRESHOLD,
) -> int:
    """변경 페이지 목록을 활성 구독과 매칭해 제안 추출·콜백을 수행하고 처리 건수를 반환한다."""
    if not changed_pages or sessionmaker is None:
        return 0

    try:
        async with sessionmaker() as session:
            subs = (
                await session.execute(
                    select(VerifySubscription).where(VerifySubscription.enabled.is_(True))
                )
            ).scalars().all()
            if not subs:
                return 0

            if embedder is None:
                from app.crawler.embedder import default_embedder

                embedder = default_embedder()

            # 구독 토픽 임베딩이 아직 없으면 1회 생성해 저장한다.
            missing_topic_subs = [s for s in subs if not s.topic_embedding]
            if missing_topic_subs:
                try:
                    topic_vecs = await embedder.embed([s.match_topic for s in missing_topic_subs])
                    for sub, vec in zip(missing_topic_subs, topic_vecs):
                        if vec:
                            sub.topic_embedding = [float(x) for x in vec]
                    await session.commit()
                except Exception as exc:
                    logger.warning(f"[VERIFY_STREAM] topic embed failed: {type(exc).__name__}")
                    return 0

            page_texts = [f"{p.title}\n{(p.body_text or '')[:1000]}" for p in changed_pages]
            try:
                page_vecs = await embedder.embed(page_texts)
            except Exception as exc:
                logger.warning(f"[VERIFY_STREAM] page embed failed: {type(exc).__name__}")
                return 0

            today = _today_kst()
            dispatched = 0

            for sub in subs:
                if not sub.topic_embedding:
                    continue
                if sub.jobs_today_date != today:
                    sub.jobs_today = 0
                    sub.jobs_today_date = today

                try:
                    validate_callback_url(sub.callback_url)
                except ValueError as exc:
                    logger.warning(f"[VERIFY_STREAM] sub={sub.subscription_id} blocked callback: {exc}")
                    continue

                for page_ev, page_vec in zip(changed_pages, page_vecs):
                    if sub.jobs_today >= sub.max_jobs_per_day:
                        break
                    if not page_vec:
                        continue
                    sim = _cosine_similarity(sub.topic_embedding, page_vec)
                    if sim < similarity_threshold:
                        continue

                    corpus_page = CorpusPage(
                        id=-1,
                        canonical_url=page_ev.url,
                        path_key=_extract_path_key(page_ev.url),
                        host=(urlparse(page_ev.url).hostname or "").lower(),
                        title=page_ev.title or "",
                        body_text=page_ev.body_text or "",
                        content_hash=page_ev.content_hash or "",
                        crawled_at=datetime.now(timezone.utc),
                        published_at=page_ev.published_at,
                        source_role="STREAM",
                    )
                    job_id = _make_stream_job_id(sub.subscription_id, page_ev.content_hash)
                    req = VerifyJobRequest(
                        jobId=job_id,
                        domain=sub.domain,
                        strategy="CORPUS_SOURCE",
                        mode=sub.mode,  # type: ignore[arg-type]
                        callbackUrl=sub.callback_url,
                        source={"pathPatterns": ["%"], "maxPages": 1},  # type: ignore[arg-type]
                        itemSchema=sub.item_schema_json,
                        instructions=sub.instructions,
                        currentItems=[],
                    )

                    try:
                        candidates = await extract_proposals([corpus_page], req, llm_fn=llm_fn)
                        proposals = validate_candidates(candidates, [corpus_page], req)
                        if not proposals:
                            continue
                        payload = VerifyCallbackPayload(
                            jobId=job_id,
                            domain=sub.domain,
                            status="COMPLETED",
                            latestContentHash=page_ev.content_hash,
                            proposals=proposals,
                        )
                        await post_callback(sub.callback_url, payload, http_client=http_client)
                        sub.jobs_today += 1
                        dispatched += 1
                        logger.info(
                            f"[VERIFY_STREAM] sub={sub.subscription_id} sim={sim:.3f} proposals={len(proposals)} url={page_ev.url}"
                        )
                    except Exception as exc:
                        logger.warning(
                            f"[VERIFY_STREAM] sub={sub.subscription_id} dispatch failed ({type(exc).__name__})"
                        )

            await session.commit()
            return dispatched
    except Exception as exc:
        logger.warning(f"[VERIFY_STREAM] dispatcher error: {type(exc).__name__}")
        return 0
