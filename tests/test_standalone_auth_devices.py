"""단독 앱 독자 포털 인증 보안 테스트: Rate Limit, dev_seed 차단, Refresh Rotation & Replay Defense, 기기 FCM 등록."""
from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.api.v1 import auth as auth_mod
from app.api.v1 import me as me_mod
from app.core.config import settings
from app.core.jwt_auth import verify_agent_jwt
from app.core.portal_auth import login_rate_limiter
from app.db.base import close_db, get_sessionmaker, init_db
from app.db.models import AgentDeliveryChannel, AgentDeviceToken, AgentRefreshToken, AgentUser


@pytest.fixture
def standalone_app(monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "development")
    monkeypatch.setattr(settings, "DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setattr(settings, "AGENT_JWT_SECRET", "test-standalone-jwt-secret-1234567890")
    monkeypatch.setattr(settings, "AGENT_IDENTITY_PEPPER", "test-standalone-pepper-1234567890")
    monkeypatch.setattr(settings, "PORTAL_AUTH_MODE", "dev_seed")
    monkeypatch.setattr(settings, "PORTAL_DEV_SEED_USERS", json.dumps({"202312345": "correct-pw"}))
    login_rate_limiter._failures.clear()

    app = FastAPI()
    app.include_router(auth_mod.router, prefix="/api/v1")
    app.include_router(me_mod.router, prefix="/api/v1")
    yield app
    asyncio.run(close_db())


def test_portal_login_rotation_replay_defense_and_devices(standalone_app):
    with TestClient(standalone_app) as client:
        # 1) 로그인 성공 — 원문 학번/비번 미노출, Access + Refresh 발급
        res = client.post(
            "/api/v1/auth/portal-login",
            json={"studentId": "202312345", "password": "correct-pw", "deviceId": "dev-ios-1", "department": "컴퓨터공학부"},
        )
        assert res.status_code == 200
        data = res.json()
        assert verify_agent_jwt(data["accessToken"]) == data["userId"]
        assert "202312345" not in str(data)
        assert "correct-pw" not in str(data)
        refresh_1 = data["refreshToken"]

        # 2) 기기 FCM 토큰 등록 & AGENT_APP_PUSH 채널 생성
        headers = {"X-Agent-Auth": f"Bearer {data['accessToken']}"}
        dev_res = client.post(
            "/api/v1/me/devices",
            json={"deviceId": "dev-ios-1", "platform": "ios", "fcmToken": "fcm-sample-token-12345"},
            headers=headers,
        )
        assert dev_res.status_code == 200
        assert dev_res.json()["channel"] == "AGENT_APP_PUSH"

        # 3) Refresh Token 회전 성공
        rot = client.post("/api/v1/auth/refresh", json={"refreshToken": refresh_1, "deviceId": "dev-ios-1"})
        assert rot.status_code == 200
        refresh_2 = rot.json()["refreshToken"]
        assert refresh_2 != refresh_1

        # 4) Replay Defense: 이미 회전된 refresh_1 재사용 -> 401 + refresh_2까지 전체 폐기!
        replay = client.post("/api/v1/auth/refresh", json={"refreshToken": refresh_1, "deviceId": "dev-ios-1"})
        assert replay.status_code == 401
        after_replay = client.post("/api/v1/auth/refresh", json={"refreshToken": refresh_2, "deviceId": "dev-ios-1"})
        assert after_replay.status_code == 401

        # 5) 재로그인 후 로그아웃 -> refresh 차단
        relogin = client.post(
            "/api/v1/auth/portal-login",
            json={"studentId": "202312345", "password": "correct-pw", "deviceId": "dev-ios-1"},
        ).json()
        assert client.post(
            "/api/v1/auth/logout",
            json={"refreshToken": relogin["refreshToken"], "deviceId": "dev-ios-1"},
        ).status_code == 200
        assert client.post(
            "/api/v1/auth/refresh",
            json={"refreshToken": relogin["refreshToken"], "deviceId": "dev-ios-1"},
        ).status_code == 401

        # 6) 기기 토큰 삭제
        del_res = client.delete("/api/v1/me/devices/dev-ios-1", headers={"X-Agent-Auth": f"Bearer {relogin['accessToken']}"})
        assert del_res.status_code == 200


def test_portal_login_rate_limit_and_production_blocks_dev_seed(standalone_app, monkeypatch):
    with TestClient(standalone_app) as client:
        for _ in range(5):
            r = client.post(
                "/api/v1/auth/portal-login",
                json={"studentId": "202312345", "password": "wrong", "deviceId": "dev-1"},
            )
            assert r.status_code == 401
        # 6번째 시도 -> 429 차단
        blocked = client.post(
            "/api/v1/auth/portal-login",
            json={"studentId": "202312345", "password": "correct-pw", "deviceId": "dev-1"},
        )
        assert blocked.status_code == 429

        # production 환경에서는 dev_seed 강제 차단 (503)
        login_rate_limiter._failures.clear()
        monkeypatch.setattr(settings, "APP_ENV", "production")
        prod_res = client.post(
            "/api/v1/auth/portal-login",
            json={"studentId": "202312345", "password": "correct-pw", "deviceId": "dev-1"},
        )
        assert prod_res.status_code == 503
