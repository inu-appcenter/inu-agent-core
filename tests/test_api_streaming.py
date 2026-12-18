"""
공통 API SSE 스트리밍 및 인증/클라이언트 헤더 유틸리티 단위 테스트
"""
import json
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.api.v1.streaming import (
    create_sse_response,
    merge_auth_context,
    resolve_client_header,
    safe_stream_error,
)
from app.core.config import settings
from app.llm.schemas import AgentStreamEvent


def _make_request() -> Request:
    scope = {"type": "http", "method": "POST", "path": "/api/v1/agent/stream", "headers": []}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive=receive)


def test_resolve_client_header_normalizes_and_rejects_invalid():
    assert resolve_client_header("", "WEB") == "WEB"
    assert resolve_client_header(" intip ", "WEB") == "INTIP"
    assert resolve_client_header("unidorm", "WEB") == "UNIDORM"
    with pytest.raises(HTTPException) as exc:
        resolve_client_header("unknown", "WEB")
    assert exc.value.status_code == 400


def test_merge_auth_context_preserves_none_option():
    ctx_none, has_auth = merge_auth_context(None, "", "", preserve_none=True)
    assert ctx_none is None
    assert has_auth is False

    ctx_dict, has_auth2 = merge_auth_context(None, "", "", preserve_none=False)
    assert ctx_dict == {}
    assert has_auth2 is False

    merged, has_auth3 = merge_auth_context({"isApp": True}, "Bearer tok_abc", "")
    assert has_auth3 is True
    assert merged["auth"] == "tok_abc"
    assert merged["authorization"] == "Bearer tok_abc"
    assert merged["accessToken"] == "tok_abc"
    assert merged["isApp"] is True


def test_safe_stream_error_masks_in_production(monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(settings, "DEBUG", False)
    assert safe_stream_error(RuntimeError("secret db url")) == "일시적인 처리 오류가 발생했습니다."

    monkeypatch.setattr(settings, "DEBUG", True)
    assert safe_stream_error(RuntimeError("detail")) == "detail"


@pytest.mark.asyncio
async def test_create_sse_response_streams_and_handles_error(monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(settings, "DEBUG", False)

    async def failing_stream():
        yield AgentStreamEvent(event_type="TOKEN", content="안녕")
        raise ValueError("internal stack")

    resp = create_sse_response(failing_stream(), _make_request(), log_prefix="[TEST]")
    chunks = [chunk async for chunk in resp.body_iterator]
    assert len(chunks) == 2
    first = json.loads(chunks[0].removeprefix("data: ").strip())
    second = json.loads(chunks[1].removeprefix("data: ").strip())
    assert first == {"event_type": "TOKEN", "content": "안녕"}
    assert second == {"event_type": "ERROR", "error": "일시적인 처리 오류가 발생했습니다."}
