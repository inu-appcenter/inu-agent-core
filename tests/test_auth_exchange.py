"""/api/v1/auth/exchange 테스트: 자체 유저 JIT 생성, HMAC 해시 계정 통합, 원문 학번 미저장, 오류 처리."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.api.v1 import auth as auth_mod
from app.core.config import settings
from app.core.jwt_auth import compute_identity_hash, verify_agent_jwt
from app.db.base import close_db, get_sessionmaker, init_db
from app.db.models import AgentDeliveryChannel, AgentProfile, AgentUser, AgentUserIdentity


@pytest.fixture
def isolated_app(monkeypatch):
    import asyncio

    monkeypatch.setattr(settings, "DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setattr(settings, "AGENT_JWT_SECRET", "test-secret-key-for-unit-tests-123456")
    monkeypatch.setattr(settings, "AGENT_IDENTITY_PEPPER", "test-pepper-for-hmac-123456")
    app = FastAPI()
    app.include_router(auth_mod.router, prefix="/api/v1")
    yield app
    asyncio.run(close_db())


def test_exchange_creates_user_and_masks_student_id(isolated_app, monkeypatch):
    async def fake_verify(provider: str, token: str):
        assert provider == "INTIP"
        assert token == "valid-intip-token"
        return auth_mod.VerifiedExternalMember(
            provider="INTIP",
            external_subject="42",
            identity_hash=compute_identity_hash("202312345"),
            department="컴퓨터공학부",
            admission_year=2023,
        )

    monkeypatch.setattr(auth_mod, "verify_external_token", fake_verify)

    with TestClient(isolated_app) as client:
        res = client.post("/api/v1/auth/exchange", json={"provider": "INTIP", "token": "valid-intip-token"})
        assert res.status_code == 200
        data = res.json()
        assert data["isNewUser"] is True
        assert data["tokenType"] == "Bearer"
        assert verify_agent_jwt(data["accessToken"]) == data["userId"]
        assert data["profile"]["department"] == "컴퓨터공학부"
        assert data["profile"]["admissionYear"] == 2023
        assert "202312345" not in str(data)
        assert "set-cookie" not in {k.lower() for k in res.headers.keys()}

        # 같은 유저로 재교환 시 isNewUser == False
        res2 = client.post("/api/v1/auth/exchange", json={"provider": "INTIP", "token": "valid-intip-token"})
        assert res2.status_code == 200
        assert res2.json()["isNewUser"] is False
        assert res2.json()["userId"] == data["userId"]


def test_exchange_missing_jwt_secret_returns_503(isolated_app, monkeypatch):
    monkeypatch.setattr(settings, "AGENT_JWT_SECRET", "")
    with TestClient(isolated_app) as client:
        res = client.post("/api/v1/auth/exchange", json={"provider": "INTIP", "token": "any"})
        assert res.status_code == 503


@pytest.mark.asyncio
async def test_identity_hash_merges_same_student(monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setattr(settings, "AGENT_IDENTITY_PEPPER", "test-pepper-merge-123456")
    await init_db()
    try:
        sm = get_sessionmaker()
        assert sm is not None
        h = compute_identity_hash("202299999")
        async with sm() as session:
            u1, _, new1 = await auth_mod._find_or_create_user(
                session,
                auth_mod.VerifiedExternalMember(
                    provider="INTIP", external_subject="10", identity_hash=h, department="전자공학과", admission_year=2022
                ),
            )
            u2, p2, new2 = await auth_mod._find_or_create_user(
                session,
                auth_mod.VerifiedExternalMember(
                    provider="UNIDORM", external_subject="99", identity_hash=h, department=None, admission_year=2022
                ),
            )
            assert new1 is True
            assert new2 is False
            assert u1.id == u2.id
            assert p2.department == "전자공학과"

            users = (await session.execute(select(AgentUser))).scalars().all()
            identities = (await session.execute(select(AgentUserIdentity))).scalars().all()
            channels = (await session.execute(select(AgentDeliveryChannel))).scalars().all()
            assert len(users) == 1
            assert users[0].identity_hash == h
            assert len(identities) == 2
            assert {c.channel_type for c in channels} == {"INTIP_PUSH", "UNIDORM_PUSH"}
    finally:
        await close_db()
