import httpx
import pytest
from fastapi.testclient import TestClient

from app.agent import integrations
from app.core.auth_token import clean_token, extract_token, first_token
from app.main import app

client = TestClient(app)
REAL_ASYNC_CLIENT = httpx.AsyncClient


@pytest.fixture(autouse=True)
def clear_cache():
    integrations._cache.clear()
    yield
    integrations._cache.clear()


def fake_members(monkeypatch, handler):
    """앱 서버 GET /api/members를 handler(request)로 바꾼다."""
    seen = []

    def make(*args, **kwargs):
        def wrapped(request):
            seen.append(request)
            return handler(request)
        kwargs["transport"] = httpx.MockTransport(wrapped)
        return REAL_ASYNC_CLIENT(*args, **kwargs)

    monkeypatch.setattr(integrations.httpx, "AsyncClient", make)
    return seen


def test_token_helpers():
    assert clean_token("Bearer abc ") == "abc"
    assert clean_token("bearer abc") == "abc"
    assert extract_token({"jwt": "x"}) == "x"
    assert extract_token({"auth": "", "accessToken": "Bearer y"}) == "y"
    assert first_token("", "Bearer z") == "z"


def test_mask_student_id():
    assert integrations.mask_student_id("202312345") == "2023***45"
    assert integrations.mask_student_id("12345") == "*****"
    assert integrations.mask_student_id(None) == ""


def test_no_token_is_none():
    res = client.get("/api/v1/agent/integrations")
    assert res.status_code == 200
    assert res.json() == {"intip": {"status": "none"}}


def test_live_token_is_linked_and_masked(monkeypatch, caplog):
    seen = fake_members(monkeypatch, lambda r: httpx.Response(
        200, json={"data": {"id": 1, "studentId": "202312345", "displayName": "홍길동"}, "msg": "ok"}))
    res = client.get("/api/v1/agent/integrations", headers={"Authorization": "Bearer secret-token"})
    body = res.json()["intip"]
    assert body == {"status": "linked", "studentId": "2023***45", "displayName": "홍길동"}
    assert seen[0].url.path == "/api/members"
    assert seen[0].headers["Auth"] == "secret-token"
    assert "secret-token" not in caplog.text and "202312345" not in caplog.text

    # 60초 안에는 앱 서버를 다시 부르지 않는다
    client.get("/api/v1/agent/integrations", headers={"Auth": "secret-token"})
    assert len(seen) == 1


@pytest.mark.parametrize("response", [
    httpx.Response(401, json={"data": 401, "msg": "인증이 실패하였습니다."}),
    httpx.Response(200, json={"data": 401, "msg": "인증이 실패하였습니다."}),
])
def test_rejected_token_is_expired(monkeypatch, response):
    fake_members(monkeypatch, lambda r: response)
    res = client.get("/api/v1/agent/integrations", headers={"Auth": "old"})
    assert res.json()["intip"] == {"status": "expired"}


def test_server_trouble_is_unknown_and_not_cached(monkeypatch):
    def boom(request):
        raise httpx.ConnectError("down", request=request)
    fake_members(monkeypatch, boom)
    assert client.get("/api/v1/agent/integrations", headers={"Auth": "t"}).json()["intip"] == {"status": "unknown"}
    seen = fake_members(monkeypatch, lambda r: httpx.Response(500))
    assert client.get("/api/v1/agent/integrations", headers={"Auth": "t"}).json()["intip"] == {"status": "unknown"}
    assert len(seen) == 1  # 실패는 캐시하지 않아 다시 물어본다
