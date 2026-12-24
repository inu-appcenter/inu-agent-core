"""감사 리포트 P0/P1 보완 사항 검증 테스트."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agent.interrupts import is_off_topic_question, resolve_pending_with_message
from app.agent.state import AgentTask, PendingInterrupt
from app.agent.turn_context import _NO_CREDIT_RE
from app.api.v1 import auth as auth_api
from app.api.v1 import jobs as jobs_api
from app.api.v1 import me as me_api
from app.core.config import settings
from app.core.jwt_auth import JWT_ALGORITHM, JWT_ISSUER, issue_agent_jwt, verify_agent_jwt
from app.db.base import close_db, get_sessionmaker, init_db
from app.db.models import AgentDeliveryLog, AgentMessage, AgentProfile, AgentUser, NoticeStructuredCache
from app.proactive.nudge_guard import KST, evaluate_nudge
from app.proactive.open_loops import format_dday, upsert_open_loop_from_notice
from app.proactive.service import _deliver_to_user
from app.proactive.composer import ComposedProactive


@pytest.fixture()
def test_app(monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setattr(settings, "AGENT_JWT_SECRET", "test-audit-secret-key-at-least-32-bytes")
    monkeypatch.setattr(settings, "AGENT_IDENTITY_PEPPER", "test-audit-pepper-key-at-least-32-bytes")
    monkeypatch.setattr(settings, "INU_INTERNAL_S2S_SECRET", "test-internal-secret-at-least-32-bytes")
    monkeypatch.setattr(settings, "PORTAL_AUTH_MODE", "dev_seed")
    monkeypatch.setattr(settings, "PORTAL_DEV_SEED_USERS", '{"202101234": "pw1234"}')

    asyncio.run(close_db())
    asyncio.run(init_db())

    app = FastAPI()
    app.include_router(auth_api.router, prefix="/api/v1")
    app.include_router(me_api.router, prefix="/api/v1")
    app.include_router(jobs_api.router, prefix="/api/v1")
    yield app
    asyncio.run(close_db())


def test_validate_production_config_blocks_missing_secrets(monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(settings, "AGENT_JWT_SECRET", "")
    monkeypatch.setattr(settings, "AGENT_IDENTITY_PEPPER", "")
    monkeypatch.setattr(settings, "INU_INTERNAL_S2S_SECRET", "")
    with pytest.raises(RuntimeError, match="AGENT_JWT_SECRET"):
        settings.validate_production_config()


def test_verify_agent_jwt_rejects_wrong_typ(test_app):
    token, _ = issue_agent_jwt("u-1")
    assert verify_agent_jwt(token) == "u-1"

    bad_payload = {
        "sub": "u-1",
        "iss": JWT_ISSUER,
        "typ": "refresh",
        "exp": int((datetime.now(timezone.utc) + timedelta(minutes=10)).timestamp()),
    }
    bad_token = jwt.encode(bad_payload, settings.AGENT_JWT_SECRET, algorithm=JWT_ALGORITHM)
    assert verify_agent_jwt(bad_token) is None


def test_no_credit_regex_blocks_high_risk_browser_actions():
    for text in ("게시글 삭제", "예약 취소", "계정 탈퇴", "정기결제 해지", "좌석 반납", "결제 진행", "delete item", "cancel booking"):
        assert _NO_CREDIT_RE.search(text) is not None


def test_off_topic_question_detection_and_interrupt_note():
    assert is_off_topic_question("오늘 학식 뭐야?") is True
    assert is_off_topic_question("컴공 과사 어디") is True
    assert is_off_topic_question("네") is False

    task = AgentTask(task_id="t-1", user_id="u-1", client="WEB", messages=[])
    task.pending = PendingInterrupt(
        kind="user_input",
        tool_call_id="call_1",
        tool_name="ask_user",
        payload={"question": "언제로 예약할까요?"},
    )
    resolve_pending_with_message(task, "오늘 점심 학식 뭐야?")
    assert task.pending is None
    last = task.messages[-1]["content"]
    assert "interrupted_question" in last
    assert "언제로 예약할까요?" in last


def test_memories_edit_open_loops_onboarding_preview_and_autonomy(test_app):
    client = TestClient(test_app)
    res = client.post(
        "/api/v1/auth/portal-login",
        json={"studentId": "202101234", "password": "pw1234", "deviceId": "dev-1234"},
    )
    assert res.status_code == 200
    token = res.json()["accessToken"]
    headers = {"X-Agent-Auth": token}

    # autonomyLevel 저장
    prof_res = client.put(
        "/api/v1/me/profile",
        headers=headers,
        json={"proactiveOptIn": True, "briefingEnabled": True, "briefingTime": "08:30", "autonomyLevel": "auto_safe"},
    )
    assert prof_res.status_code == 200
    assert prof_res.json()["profile"]["autonomyLevel"] == "auto_safe"

    # 기억 생성 및 편집
    mem_res = client.post("/api/v1/me/memories", headers=headers, json={"factText": "복수전공 관심"})
    assert mem_res.status_code == 200
    mem_id = mem_res.json()["memory"]["id"]

    upd_res = client.patch(
        f"/api/v1/me/memories/{mem_id}",
        headers=headers,
        json={"factText": "컴공 복수전공 준비 중", "category": "academic"},
    )
    assert upd_res.status_code == 200
    assert upd_res.json()["memory"]["factText"] == "컴공 복수전공 준비 중"

    # 온보딩 프리뷰 1회 생성 및 중복 방지
    prev1 = client.post("/api/v1/me/onboarding-preview", headers=headers)
    assert prev1.status_code == 200
    assert prev1.json()["created"] is True
    assert prev1.json()["message"]["sourceType"] == "ONBOARDING"
    prev2 = client.post("/api/v1/me/onboarding-preview", headers=headers)
    assert prev2.json()["created"] is False


def test_open_loop_dday_delivery_lock_and_self_throttling(test_app):
    async def _run():
        sm = get_sessionmaker()
        assert sm is not None
        now_kst = datetime(2026, 12, 24, 10, 0, tzinfo=KST)
        assert format_dday(now_kst + timedelta(days=3), now_kst) == "D-3"
        assert format_dday(now_kst, now_kst) == "D-Day"

        async with sm() as session:
            user = AgentUser(identity_hash="hash-audit-1", status="ACTIVE")
            session.add(user)
            await session.flush()
            profile = AgentProfile(user_id=user.id, proactive_opt_in=True, max_daily_proactive=5)
            session.add(profile)
            await session.flush()

            notice = NoticeStructuredCache(
                notice_key="nk-1",
                source="inu_main",
                title="국가장학금 신청 마감",
                url="https://www.inu.ac.kr/notice/1",
                category="SCHOLARSHIP",
                deadline_at=now_kst + timedelta(days=3),
                urgency="HIGH",
                actionable=True,
                summary="신청하세요",
            )
            session.add(notice)
            await session.flush()

            loop = await upsert_open_loop_from_notice(session, user.id, notice)
            assert loop is not None
            assert loop.status == "OPEN"

            # 동일 event_key 중복 발송 차단 확인 (DeliveryLog 선점)
            composed = ComposedProactive(title="테스트", body="본문", topic_tags=["SCHOLARSHIP"])
            ok1, _ = await _deliver_to_user(session, profile, "notice:nk-1", "NOTICE_ALERT", composed, {}, now_kst)
            ok2, reason2 = await _deliver_to_user(session, profile, "notice:nk-1", "NOTICE_ALERT", composed, {}, now_kst)
            assert ok1 is True
            assert ok2 is False
            assert reason2 == "duplicate_event"

            # 미열람 연속 3건 -> throttle_notice=True
            for i in range(3):
                session.add(AgentMessage(user_id=user.id, role="PROACTIVE", source_type="NOTICE_ALERT", content=f"msg {i}"))
            await session.commit()
            decision = await evaluate_nudge(session, profile, "notice:new-1", ["SCHOLARSHIP"], now_kst)
            assert decision.allowed is True
            assert decision.throttle_notice is True

            # DeliveryLog 1건만 유지
            from sqlalchemy import func, select
            cnt = (await session.execute(select(func.count(AgentDeliveryLog.id)).where(AgentDeliveryLog.user_id == user.id))).scalar_one()
            assert cnt == 1

    asyncio.run(_run())


def test_agent_stream_room_scope_isolation(test_app, monkeypatch):
    from app.api.v1 import agent as agent_api
    from app.llm.schemas import AgentStreamEvent

    test_app.include_router(agent_api.router, prefix="/api/v1")
    called = []

    def _fake_wrap(stream, user_id, msg):
        called.append((user_id, msg))
        return stream

    async def _fake_stream(*_args, **_kwargs):
        yield AgentStreamEvent(event_type="DONE", content="")

    monkeypatch.setattr(agent_api, "wrap_stream_with_persistence", _fake_wrap)
    monkeypatch.setattr(agent_api.agent_runtime, "start", _fake_stream)

    token, _ = issue_agent_jwt("u-scope-1")
    headers = {"X-Agent-Auth": token}
    client = TestClient(test_app)

    # CHAT_ROOM 요청은 영속 타임라인에 저장하지 않음
    r1 = client.post(
        "/api/v1/agent/stream",
        headers=headers,
        json={"message": "일반 채팅 테스트", "clientContext": {"roomScope": "CHAT_ROOM"}},
    )
    assert r1.status_code == 200
    assert called == []

    # 기본값/TIMELINE 요청은 영속 타임라인에 저장
    r2 = client.post(
        "/api/v1/agent/stream",
        headers=headers,
        json={"message": "에이전트 타임라인 테스트", "clientContext": {"roomScope": "TIMELINE"}},
    )
    assert r2.status_code == 200
    assert len(called) == 1
    assert called[0][1] == "에이전트 타임라인 테스트"

    # list_my_messages는 CHAT_ROOM source_type을 제외
    async def _check_filter():
        sm = get_sessionmaker()
        assert sm is not None
        async with sm() as session:
            user = AgentUser(identity_hash="hash-room-scope-1", status="ACTIVE")
            session.add(user)
            await session.flush()
            session.add(AgentProfile(user_id=user.id, interest_tags=[], muted_topics=[]))
            session.add(AgentMessage(user_id=user.id, role="USER", source_type="CHAT_ROOM", content="일반방"))
            session.add(AgentMessage(user_id=user.id, role="USER", source_type="CHAT", content="타임라인방"))
            await session.commit()
            return user.id

    uid = asyncio.run(_check_filter())
    t2, _ = issue_agent_jwt(uid)
    res = client.get("/api/v1/me/messages", headers={"X-Agent-Auth": t2})
    assert res.status_code == 200
    assert [m["content"] for m in res.json()["messages"]] == ["타임라인방"]
