"""선톡 고도화 Stage 3 테스트: 온디바이스 학사 스냅샷 CRUD, Open-Loop 자동 동기화, 브리핑 통합."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1 import me as me_mod
from app.core.config import settings
from app.core.jwt_auth import issue_agent_jwt
from app.db.base import close_db, get_sessionmaker, init_db
from app.db.models import AgentCampusSnapshot, AgentOpenLoop, AgentProfile, AgentUser
from app.proactive.briefing_synthesizer import synthesize_morning_briefing
from app.proactive.nudge_guard import KST


@pytest.fixture()
def snap_app(monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setattr(settings, "AGENT_JWT_SECRET", "test-stage3-secret-key-at-least-32-bytes")
    asyncio.run(close_db())
    asyncio.run(init_db())
    app = FastAPI()
    app.include_router(me_mod.router, prefix="/api/v1")
    yield app
    asyncio.run(close_db())


def test_campus_snapshot_lifecycle_and_opt_out_cleanup(snap_app):
    async def _seed():
        sm = get_sessionmaker()
        assert sm is not None
        async with sm() as session:
            user = AgentUser(identity_hash="hash-stage3-1", status="ACTIVE")
            session.add(user)
            await session.flush()
            session.add(AgentProfile(user_id=user.id, proactive_opt_in=True, campus_snapshot_opt_in=False))
            await session.commit()
            return user.id

    uid = asyncio.run(_seed())
    token, _ = issue_agent_jwt(uid)
    headers = {"X-Agent-Auth": token}
    client = TestClient(snap_app)

    # 1) 미동의 상태에서 동기화 시 403 차단
    r_denied = client.post("/api/v1/me/campus-snapshot", headers=headers, json={"timetable": []})
    assert r_denied.status_code == 403

    # 2) 동의 후 동기화 + 민감 필드(password, gpa, studentId) 무시 확인
    r_optin = client.put("/api/v1/me/profile", headers=headers, json={"campusSnapshotOptIn": True})
    assert r_optin.status_code == 200
    assert r_optin.json()["profile"]["campusSnapshotOptIn"] is True

    due = (datetime.now(KST) + timedelta(days=2)).strftime("%Y-%m-%d")
    r_sync = client.post(
        "/api/v1/me/campus-snapshot",
        headers=headers,
        json={
            "studentId": "202199999",
            "password": "secret-password",
            "timetable": [
                {
                    "dayOfWeek": "금",
                    "startTime": "09:00",
                    "courseName": "자료구조",
                    "room": "7호관 302호",
                    "gpa": 4.5,
                }
            ],
            "lmsTasks": [
                {"taskKey": "t1", "courseName": "자료구조", "title": "3차 과제", "dueAt": due, "submitted": False}
            ],
            "libraryLoans": [
                {"loanKey": "b1", "title": "운영체제론", "dueDate": due, "renewable": True}
            ],
        },
    )
    assert r_sync.status_code == 200
    snap_data = r_sync.json()["snapshot"]
    assert "gpa" not in snap_data["timetable"][0]
    assert "password" not in str(snap_data)

    # Open-Loop 자동 생성 확인 (과제 1 + 도서 1)
    loops = client.get("/api/v1/me/open-loops?status=OPEN", headers=headers).json()["items"]
    assert len(loops) == 2

    # 3) 브리핑 합성 시 오늘 수업·과제·도서 반영 확인
    async def _check_brief():
        sm = get_sessionmaker()
        assert sm is not None
        async with sm() as session:
            from sqlalchemy import select
            prof = (await session.execute(select(AgentProfile).where(AgentProfile.user_id == uid))).scalar_one()
            snap = (await session.execute(select(AgentCampusSnapshot).where(AgentCampusSnapshot.user_id == uid))).scalar_one()
            # 2026-12-25는 금요일
            composed = await synthesize_morning_briefing(
                prof, [], [], "2°C · 맑음", datetime(2026, 12, 25, 8, 0, tzinfo=KST), snapshot=snap, llm_fn=None
            )
            assert composed is not None

    asyncio.run(_check_brief())

    # 4) 과제 제출 + 도서 반납 반영 시 Open-Loop 자동 DONE 전환
    r_done = client.post(
        "/api/v1/me/campus-snapshot",
        headers=headers,
        json={
            "lmsTasks": [
                {"taskKey": "t1", "courseName": "자료구조", "title": "3차 과제", "dueAt": due, "submitted": True}
            ],
            "libraryLoans": [],
        },
    )
    assert r_done.status_code == 200
    open_after = client.get("/api/v1/me/open-loops?status=OPEN", headers=headers).json()["items"]
    assert len(open_after) == 0

    # 5) Opt-out 시 스냅샷 및 관련 Open-Loop 자동 삭제
    r_optout = client.put("/api/v1/me/profile", headers=headers, json={"campusSnapshotOptIn": False})
    assert r_optout.status_code == 200
    assert client.get("/api/v1/me/campus-snapshot", headers=headers).json()["snapshot"] is None
    assert client.get("/api/v1/me/open-loops?status=DONE", headers=headers).json()["items"] == []
