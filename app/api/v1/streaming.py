"""
공통 SSE 스트리밍 및 인증/클라이언트 헤더 유틸리티 (chat / agent API 공용)
"""
import asyncio
import json
from typing import Any, AsyncGenerator, Dict, Optional, Tuple

from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.core.auth_token import extract_token, first_token
from app.core.errors import safe_stream_error
from app.core.logging import logger

DISCONNECT_POLL_INTERVAL_SECONDS = 0.15

ALLOWED_CLIENTS = frozenset({"INTIP", "UNIDORM", "WEB"})
SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def resolve_client_header(x_appcenter_client: str, default_client: str) -> str:
    """X-AppCenter-Client 헤더가 있으면 검증 후 대문자로 정규화하고, 없으면 기본값을 반환한다."""
    if not x_appcenter_client:
        return default_client
    candidate = x_appcenter_client.strip().upper()
    if candidate not in ALLOWED_CLIENTS:
        raise HTTPException(status_code=400, detail="지원하지 않는 X-AppCenter-Client 값입니다.")
    return candidate


def merge_auth_context(
    ctx: Optional[Dict[str, Any]],
    *headers: str,
    preserve_none: bool = False,
) -> Tuple[Optional[Dict[str, Any]], bool]:
    """요청 헤더 또는 기존 컨텍스트에서 토큰을 추출해 실행 컨텍스트에 병합한다."""
    token = first_token(*headers) or extract_token(ctx)
    if not token:
        return (ctx if preserve_none else dict(ctx or {})), False
    merged = dict(ctx or {})
    merged["auth"] = token
    merged["authorization"] = f"Bearer {token}"
    merged["accessToken"] = token
    return merged, True


async def _wait_disconnect(req: Request) -> None:
    """클라이언트 연결 종료를 주기적으로 감지해 대기 태스크를 완료한다."""
    while True:
        if await req.is_disconnected():
            return
        await asyncio.sleep(DISCONNECT_POLL_INTERVAL_SECONDS)


def create_sse_response(
    events: AsyncGenerator[BaseModel, None],
    req: Request,
    *,
    log_prefix: str = "[SSE]",
) -> StreamingResponse:
    """비동기 이벤트 제너레이터를 SSE StreamingResponse로 감싸고 연결 종료 시 즉시 취소·정리한다."""

    async def event_generator():
        aiter = events.__aiter__()
        disconnect_task = asyncio.create_task(_wait_disconnect(req))
        try:
            while True:
                next_task = asyncio.create_task(aiter.__anext__())
                done, _ = await asyncio.wait(
                    {next_task, disconnect_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if disconnect_task in done:
                    if not next_task.done():
                        next_task.cancel()
                        await asyncio.gather(next_task, return_exceptions=True)
                    logger.warning(f"{log_prefix} Client disconnected from SSE stream")
                    break
                try:
                    event = next_task.result()
                except StopAsyncIteration:
                    break
                if await req.is_disconnected():
                    logger.warning(f"{log_prefix} Client disconnected from SSE stream")
                    break
                data_str = json.dumps(event.model_dump(exclude_none=True), ensure_ascii=False)
                yield f"data: {data_str}\n\n"
        except asyncio.CancelledError:
            logger.info(f"{log_prefix} SSE stream cancelled")
            raise
        except Exception as exc:
            logger.error(f"{log_prefix} stream error: {exc}", exc_info=True)
            err_data = json.dumps(
                {"event_type": "ERROR", "error": safe_stream_error(exc)},
                ensure_ascii=False,
            )
            yield f"data: {err_data}\n\n"
        finally:
            if not disconnect_task.done():
                disconnect_task.cancel()
                await asyncio.gather(disconnect_task, return_exceptions=True)
            try:
                await events.aclose()
            except Exception as close_exc:
                logger.debug(f"{log_prefix} stream aclose ignored: {close_exc}")

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )
