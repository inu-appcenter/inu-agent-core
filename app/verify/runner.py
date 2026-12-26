"""범용 검증 잡 비동기 실행기 (SSRF 차단, 동시성 제한, Redis/로컬 락·상태, 콜백 재시도)."""
from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import httpx

from app.core.config import settings
from app.core.http_client import http_client_manager
from app.core.logging import logger
from app.db.base import get_sessionmaker
from app.verify.corpus import SearchFn, compute_combined_hash, fetch_corpus_pages, fetch_corpus_pages_multi
from app.verify.deep_verifier import FetchFn, ToolLLMFn, run_deep_verification
from app.verify.extractor import LLMCallFn, extract_proposals, select_prompt_pages
from app.verify.schemas import VerifyCallbackPayload, VerifyJobRequest
from app.verify.validator import validate_candidates

JOB_TIMEOUT_SECONDS = 130.0
_MAX_JOB_TIMEOUT_SECONDS = 1200.0
_MAX_CONCURRENT_JOBS = 4
_LOCK_TTL_SECONDS = 1260
_STATUS_TTL_SECONDS = 3600
_CALLBACK_MAX_RETRIES = 3
_CALLBACK_BASE_DELAY_SECONDS = 1.0
_ALLOWED_CALLBACK_PREFIX = "/internal/"

_semaphore = asyncio.Semaphore(_MAX_CONCURRENT_JOBS)
_bg_tasks: set[asyncio.Task[Any]] = set()
_local_locks: set[str] = set()
_local_statuses: Dict[str, Dict[str, Any]] = {}


def _origin(url: str) -> tuple[str, str, int]:
    parsed = urlparse((url or "").strip())
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in {"http", "https"} or not host:
        raise ValueError("유효한 http/https URL이 아닙니다.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("callbackUrl에 userinfo를 포함할 수 없습니다.")
    port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    return scheme, host, port


def validate_callback_url(callback_url: str) -> None:
    """callbackUrl이 INU_PORTAL_SERVER_URL 동일 오리진 + /internal/ 경로인지 검증해 SSRF를 차단한다."""
    allowed_base = (settings.INU_PORTAL_SERVER_URL or "").strip()
    if not allowed_base:
        raise ValueError("INU_PORTAL_SERVER_URL이 설정되지 않아 콜백을 허용할 수 없습니다.")
    allowed_origin = _origin(allowed_base)
    target_origin = _origin(callback_url)
    if target_origin != allowed_origin:
        raise ValueError("허용되지 않은 callbackUrl 오리진입니다.")
    parsed = urlparse((callback_url or "").strip())
    if not (parsed.path or "").startswith(_ALLOWED_CALLBACK_PREFIX):
        raise ValueError(f"callbackUrl 경로는 {_ALLOWED_CALLBACK_PREFIX}로 시작해야 합니다.")


async def _acquire_job_lock(job_id: str) -> bool:
    try:
        from app.core.redis_client import redis_manager

        client = await redis_manager.get_client()
        if client is not None:
            ok = await client.set(f"verify:job:{job_id}", "1", nx=True, ex=_LOCK_TTL_SECONDS)
            return bool(ok)
    except Exception as exc:
        logger.debug(f"[VERIFY] redis lock unavailable ({type(exc).__name__}), using local lock")
    if job_id in _local_locks:
        return False
    _local_locks.add(job_id)
    return True


async def _release_local_lock(job_id: str) -> None:
    _local_locks.discard(job_id)


async def _save_job_status(job_id: str, payload: Dict[str, Any]) -> None:
    _local_statuses[job_id] = dict(payload)
    try:
        from app.core.redis_client import redis_manager

        client = await redis_manager.get_client()
        if client is not None:
            await client.set(
                f"verify:status:{job_id}",
                json.dumps(payload, ensure_ascii=False),
                ex=_STATUS_TTL_SECONDS,
            )
    except Exception as exc:
        logger.debug(f"[VERIFY] redis status save failed ({type(exc).__name__})")


async def get_job_status(job_id: str) -> Optional[Dict[str, Any]]:
    try:
        from app.core.redis_client import redis_manager

        client = await redis_manager.get_client()
        if client is not None:
            raw = await client.get(f"verify:status:{job_id}")
            if raw:
                return json.loads(raw)
    except Exception as exc:
        logger.debug(f"[VERIFY] redis status load failed ({type(exc).__name__})")
    return _local_statuses.get(job_id)


async def post_callback(
    callback_url: str,
    payload: VerifyCallbackPayload,
    http_client: Optional[httpx.AsyncClient] = None,
    max_retries: int = _CALLBACK_MAX_RETRIES,
    base_delay: float = _CALLBACK_BASE_DELAY_SECONDS,
) -> bool:
    """X-Internal-Secret 헤더와 함께 콜백을 전송한다 (4xx는 429 제외 즉시 중단, 5xx/네트워크 오류 지수 백오프)."""
    validate_callback_url(callback_url)
    headers = {
        "Content-Type": "application/json",
        "X-Internal-Secret": settings.INU_INTERNAL_S2S_SECRET or "",
    }
    body = payload.model_dump()
    client = http_client if http_client is not None else http_client_manager.get_client()

    for attempt in range(max_retries):
        try:
            resp = await client.post(callback_url, json=body, headers=headers, timeout=15.0)
            if 200 <= resp.status_code < 300:
                return True
            if 400 <= resp.status_code < 500 and resp.status_code != 429:
                logger.error(f"[VERIFY] callback non-retryable HTTP {resp.status_code}")
                return False
            logger.warning(f"[VERIFY] callback HTTP {resp.status_code} (attempt {attempt + 1}/{max_retries})")
        except Exception as exc:
            logger.warning(f"[VERIFY] callback error {type(exc).__name__} (attempt {attempt + 1}/{max_retries})")

        if attempt + 1 < max_retries:
            await asyncio.sleep(base_delay * (2 ** attempt))
    return False


async def execute_verify_job(
    req: VerifyJobRequest,
    llm_fn: Optional[LLMCallFn] = None,
    http_client: Optional[httpx.AsyncClient] = None,
    session_override: Any = None,
    tool_llm_fn: Optional[ToolLLMFn] = None,
    search_fn: Optional[SearchFn] = None,
    fetch_fn: Optional[FetchFn] = None,
) -> VerifyCallbackPayload:
    """단일 검증 잡을 실행하고 결과를 콜백으로 전송한다."""
    async def _execute_with_session(session: Any, sessionmaker: Any = None) -> VerifyCallbackPayload:
        if req.strategy == "ENTITY_DRIVEN":
            base_pages = []
            resolved_sources = req.resolved_sources()
            if resolved_sources:
                try:
                    if session is not None:
                        raw_pages = (
                            await fetch_corpus_pages_multi(session, resolved_sources, search_fn=search_fn)
                            if search_fn is not None
                            else await fetch_corpus_pages_multi(session, resolved_sources)
                        )
                    elif sessionmaker is not None:
                        async with sessionmaker() as src_session:
                            raw_pages = (
                                await fetch_corpus_pages_multi(src_session, resolved_sources, search_fn=search_fn)
                                if search_fn is not None
                                else await fetch_corpus_pages_multi(src_session, resolved_sources)
                            )
                    else:
                        raw_pages = []
                    base_pages = select_prompt_pages(raw_pages)
                except Exception as exc:
                    logger.warning(f"[VERIFY_JOB] job={req.jobId} base_pages load failed: {type(exc).__name__}")
                    base_pages = []

            deep_cfg = req.deepVerify
            if deep_cfg is None or not deep_cfg.enabled:
                from app.verify.schemas import DeepVerifyConfig

                deep_cfg = DeepVerifyConfig(
                    enabled=True,
                    maxItems=min(len(req.currentItems), 100),
                    maxTurnsPerItem=5,
                    timeoutPerItemSeconds=90.0,
                    includeUnmentionedCurrentItems=True,
                    allowBrowserFallback=False,
                )
            entity_req = req.model_copy(update={"deepVerify": deep_cfg})
            proposals = await run_deep_verification(
                [],
                base_pages,
                entity_req,
                session=session,
                sessionmaker=sessionmaker,
                tool_llm_fn=tool_llm_fn,
                search_fn=search_fn,
                fetch_fn=fetch_fn,
            )

            if base_pages and req.mode in ("DISCOVER", "BOTH"):
                try:
                    discover_req = req.model_copy(update={"mode": "DISCOVER", "strategy": "CORPUS_SOURCE"})
                    discover_candidates = await extract_proposals(base_pages, discover_req, llm_fn=llm_fn)
                    discovered = [
                        p for p in validate_candidates(discover_candidates, base_pages, discover_req)
                        if p.action == "CREATE"
                    ]
                    seen_keys = {p.dedupKey for p in proposals}
                    for prop in discovered:
                        if prop.dedupKey not in seen_keys:
                            seen_keys.add(prop.dedupKey)
                            proposals.append(prop)
                    if discovered:
                        logger.info(f"[VERIFY_JOB] job={req.jobId} entity_driven discover_create={len(discovered)}")
                except Exception as exc:
                    logger.warning(f"[VERIFY_JOB] job={req.jobId} discover pass failed: {type(exc).__name__}")

            return VerifyCallbackPayload(
                jobId=req.jobId,
                domain=req.domain,
                status="COMPLETED",
                latestContentHash=None,
                proposals=proposals,
            )

        raw_pages = (
            await fetch_corpus_pages_multi(session, req.resolved_sources(), search_fn=search_fn)
            if search_fn is not None
            else await fetch_corpus_pages_multi(session, req.resolved_sources())
        )
        pages = select_prompt_pages(raw_pages)
        if not pages:
            return VerifyCallbackPayload(
                jobId=req.jobId,
                domain=req.domain,
                status="FAILED",
                errorDetail="조건에 맞는 crawl_pages 문서가 없습니다.",
            )

        # LLM에 실제 전달되는 페이지 집합 기준으로 결합 해시를 계산한다.
        combined_hash = compute_combined_hash(pages)
        if req.lastContentHash and req.lastContentHash == combined_hash:
            return VerifyCallbackPayload(
                jobId=req.jobId,
                domain=req.domain,
                status="SKIPPED_UNCHANGED",
                latestContentHash=combined_hash,
                proposals=[],
            )

        candidates = await extract_proposals(pages, req, llm_fn=llm_fn)
        proposals = validate_candidates(candidates, pages, req)
        if req.deepVerify is not None and req.deepVerify.enabled:
            proposals = await run_deep_verification(
                proposals,
                pages,
                req,
                session=session,
                sessionmaker=sessionmaker,
                tool_llm_fn=tool_llm_fn,
                search_fn=search_fn,
                fetch_fn=fetch_fn,
            )
        return VerifyCallbackPayload(
            jobId=req.jobId,
            domain=req.domain,
            status="COMPLETED",
            latestContentHash=combined_hash,
            proposals=proposals,
        )

    async def _run() -> VerifyCallbackPayload:
        if session_override is not None:
            return await _execute_with_session(session_override, sessionmaker=None)
        sm = get_sessionmaker()
        if sm is None:
            raise RuntimeError("DATABASE_URL이 설정되지 않았습니다.")
        if req.strategy == "ENTITY_DRIVEN":
            return await _execute_with_session(None, sessionmaker=sm)
        async with sm() as session:
            return await _execute_with_session(session, sessionmaker=sm)

    timeout_seconds = JOB_TIMEOUT_SECONDS
    if req.deepVerify is not None and req.deepVerify.enabled:
        timeout_seconds = min(
            _MAX_JOB_TIMEOUT_SECONDS,
            JOB_TIMEOUT_SECONDS + req.deepVerify.maxItems * req.deepVerify.timeoutPerItemSeconds,
        )

    await _save_job_status(req.jobId, {"jobId": req.jobId, "domain": req.domain, "status": "RUNNING"})
    try:
        async with _semaphore:
            payload = await asyncio.wait_for(_run(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        payload = VerifyCallbackPayload(
            jobId=req.jobId,
            domain=req.domain,
            status="FAILED",
            errorDetail=f"{int(timeout_seconds)}초 타임아웃 초과",
        )
    except Exception as exc:
        logger.error(f"[VERIFY] job={req.jobId} failed ({type(exc).__name__})", exc_info=True)
        payload = VerifyCallbackPayload(
            jobId=req.jobId,
            domain=req.domain,
            status="FAILED",
            errorDetail=f"검증 처리 중 오류가 발생했습니다 ({type(exc).__name__})",
        )

    delivered = False
    try:
        delivered = await post_callback(req.callbackUrl, payload, http_client=http_client)
    except Exception as exc:
        logger.error(f"[VERIFY] job={req.jobId} callback failed ({type(exc).__name__}): {exc}")

    await _save_job_status(
        req.jobId,
        {
            "jobId": req.jobId,
            "domain": req.domain,
            "status": payload.status,
            "latestContentHash": payload.latestContentHash,
            "proposalCount": len(payload.proposals),
            "callbackDelivered": delivered,
            "errorDetail": payload.errorDetail,
        },
    )
    await _release_local_lock(req.jobId)
    return payload


async def schedule_verify_job(req: VerifyJobRequest) -> bool:
    """중복 실행 락 획득 후 백그라운드 태스크로 검증 잡을 등록한다."""
    locked = await _acquire_job_lock(req.jobId)
    if not locked:
        return False
    await _save_job_status(req.jobId, {"jobId": req.jobId, "domain": req.domain, "status": "ACCEPTED"})
    task = asyncio.create_task(execute_verify_job(req), name=f"verify-job-{req.jobId}")
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return True


async def shutdown_verify_jobs(timeout: float = 10.0) -> None:
    """서버 종료 시 실행 중인 검증 태스크를 안전하게 드레인/취소한다."""
    if not _bg_tasks:
        return
    pending = list(_bg_tasks)
    _, still_running = await asyncio.wait(pending, timeout=timeout)
    for task in still_running:
        task.cancel()
    if still_running:
        await asyncio.gather(*still_running, return_exceptions=True)
