"""/api/v1/me/* 테스트: 커서 페이지네이션, 읽음·피드백, 프로필 Opt-in, 기억 CRUD, 탈퇴 Cascade."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1 import me as me_mod
from app.core.config import settings
from app.core.jwt_auth import issue_agent_jwt
from app.db.base import close_db, get_sessionmaker, init_db
from app.db.models import AgentMessage, AgentProfile, AgentUser


@pytest.fixture
def me_app(monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setattr(settings, "AGENT_JWT_SECRET", "test-secret-key-for-me-api-123456")
    app = FastAPI()
    app.include_router(me_mod.router, prefix="/api/v1")
    return app


def test_me_requires_auth(me_app):
    with TestClient(me_app) as client:
        assert client.get("/api/v1/me/profile").status_code == 401
        assert client.get("/api/v1/me/messages").status_code == 401
        assert client.get("/api/v1/me/memories").status_code == 401


@pytest.mark.asyncio
async def test_me_full_lifecycle(me_app):
    await init_db()
    try:
        sm = get_sessionmaker()
        assert sm is not None
        async with sm() as session:
            user = AgentUser(status="ACTIVE")
            session.add(user)
            await session.flush()
            session.add(AgentProfile(user_id=user.id, interest_tags=[], muted_topics=[]))
            for i in range(1, 6):
                session.add(
                    AgentMessage(
                        user_id=user.id,
                        role="PROACTIVE" if i == 5 else "ASSISTANT",
                        source_type="NOTICE_ALERT" if i == 5 else "CHAT",
                        content=f"msg-{i}",
                    )
                )
            await session.commit()
            user_id = user.id

        token, _ = issue_agent_jwt(user_id)
        headers = {"X-Agent-Auth": f"Bearer {token}"}

        with TestClient(me_app) as client:
            # 커서 페이지네이션 (최근 3개 -> 이전 2개)
            page1 = client.get("/api/v1/me/messages?limit=3", headers=headers).json()
            assert [m["content"] for m in page1["messages"]] == ["msg-3", "msg-4", "msg-5"]
            assert page1["hasMore"] is True
            page2 = client.get(f"/api/v1/me/messages?limit=3&beforeId={page1['nextCursor']}", headers=headers).json()
            assert [m["content"] for m in page2["messages"]] == ["msg-1", "msg-2"]
            assert page2["hasMore"] is False

            # 읽음 & MUTE_TOPIC 피드백
            proactive_id = page1["messages"][-1]["id"]
            assert client.post(f"/api/v1/me/messages/{proactive_id}/read", headers=headers).status_code == 200
            fb = client.post(
                f"/api/v1/me/messages/{proactive_id}/feedback",
                json={"feedback": "MUTE_TOPIC", "topic": "장학"},
                headers=headers,
            )
            assert fb.status_code == 200
            assert fb.json()["mutedTopic"] == "장학"

            # 프로필 Opt-in 및 consentedAt 기록
            prof = client.put(
                "/api/v1/me/profile",
                json={"proactiveOptIn": True, "briefingEnabled": True, "briefingTime": "08:30", "interestTags": ["장학", "취업"]},
                headers=headers,
            ).json()["profile"]
            assert prof["proactiveOptIn"] is True
            assert prof["briefingTime"] == "08:30"
            assert prof["consentedAt"] is not None
            assert "장학" in prof["mutedTopics"]

            # 기억 CRUD
            created = client.post(
                "/api/v1/me/memories",
                json={"factText": "2026-2학기 교환학생 준비 중", "category": "goal"},
                headers=headers,
            ).json()["memory"]
            mems = client.get("/api/v1/me/memories", headers=headers).json()["memories"]
            assert len(mems) == 1
            assert client.delete(f"/api/v1/me/memories/{created['id']}", headers=headers).status_code == 200
            assert client.get("/api/v1/me/memories", headers=headers).json()["memories"] == []

            # 계정 삭제 (CASCADE)
            assert client.delete("/api/v1/me", headers=headers).status_code == 200
            assert client.get("/api/v1/me/profile", headers=headers).status_code == 404
    finally:
        await close_db()
