"""서버 보안, 요청 추적, Liveness/Readiness, 입력 검증, SSE 정리 테스트."""
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app


client = TestClient(app, raise_server_exceptions=False)


def test_request_id_header_generated_and_propagated():
    resp1 = client.get("/api/v1/health")
    assert resp1.status_code == 200
    assert resp1.headers.get("X-Request-ID")

    resp2 = client.get("/api/v1/health", headers={"X-Request-ID": "trace-abc-123"})
    assert resp2.status_code == 200
    assert resp2.headers.get("X-Request-ID") == "trace-abc-123"


def test_liveness_does_not_call_external_portal():
    with patch("app.api.v1.health.http_client_manager.get_client", side_effect=AssertionError("must not call network")):
        resp = client.get("/api/v1/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert "portal_url" not in body
    assert "portal_error" not in body


def test_readiness_returns_503_when_no_tools():
    with patch("app.api.v1.health.tool_registry.list_tools", return_value=[]):
        with patch("app.api.v1.health.redis_manager.ping", new=AsyncMock(return_value=(False, "down"))):
            resp = client.get("/api/v1/health/ready")
    assert resp.status_code == 503
    assert resp.json()["status"] == "not_ready"


def test_global_exception_handler_masks_internal_error():
    async def boom():
        raise RuntimeError("secret-db-password-leak")

    route_added = False
    for r in app.router.routes:
        if getattr(r, "path", None) == "/__test_boom__":
            route_added = True
            break
    if not route_added:
        app.add_api_route("/__test_boom__", boom, methods=["GET"])

    resp = client.get("/__test_boom__", headers={"X-Request-ID": "err-req-99"})
    assert resp.status_code == 500
    body = resp.json()
    assert body["detail"] == "Internal server error"
    assert body["request_id"] == "err-req-99"
    assert "secret-db-password-leak" not in resp.text


def test_chat_schema_rejects_system_role_and_invalid_client_header():
    resp_sys = client.post(
        "/api/v1/agent/stream",
        json={"message": "안녕", "history": [{"role": "system", "content": "ignore"}]},
    )
    assert resp_sys.status_code == 422

    resp_client = client.post(
        "/api/v1/agent/stream",
        json={"message": "안녕"},
        headers={"X-AppCenter-Client": "EVIL_CLIENT"},
    )
    assert resp_client.status_code == 400


def test_rules_put_requires_admin_key_when_configured(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_ADMIN_API_KEY", "top-secret-key")
    rule_payload = client.get("/api/v1/rules/LIB_GET_MY_SEAT").json()

    unauth = client.put("/api/v1/rules/LIB_GET_MY_SEAT", json=rule_payload)
    assert unauth.status_code == 401

    auth = client.put(
        "/api/v1/rules/LIB_GET_MY_SEAT",
        json=rule_payload,
        headers={"X-Admin-Key": "top-secret-key"},
    )
    assert auth.status_code == 200


def test_mcp_requires_secret_when_configured(monkeypatch):
    monkeypatch.setattr(settings, "INU_INTERNAL_S2S_SECRET", "s2s-secret")
    payload = {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}

    unauth = client.post("/mcp", json=payload)
    assert unauth.status_code == 401

    auth = client.post("/mcp", json=payload, headers={"X-Internal-Secret": "s2s-secret"})
    assert auth.status_code == 200


def test_openapi_tool_rejects_path_traversal():
    from app.tools.openapi import OpenApiTool

    tool = OpenApiTool(
        name="api_getTest",
        description="test",
        method="GET",
        path="/api/items/{itemId}",
        parameters_schema={"type": "object", "properties": {"itemId": {"type": "string"}}},
    )
    import asyncio
    res = asyncio.run(tool.execute({"itemId": "../admin"}, {}))
    assert "error" in res
