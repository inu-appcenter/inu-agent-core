"""에이전트 자기 제어 도구군(manage_agent_*) 단위 테스트."""
from __future__ import annotations

import pytest
import pytest_asyncio

from app.core.config import settings
from app.core.jwt_auth import issue_agent_jwt
from app.db.base import close_db, get_sessionmaker, init_db
from app.db.models import (
    AgentJob,
    AgentMessage,
    AgentOpenLoop,
    AgentProfile,
    AgentUser,
)
from app.tools.agent_self_tools import (
    ManageAgentJobsTool,
    ManageAgentMemoryTool,
    ManageAgentOpenLoopsTool,
    ManageAgentProfileTool,
)


@pytest_asyncio.fixture
async def test_db(monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setattr(settings, "AGENT_JWT_SECRET", "test-secret-key-for-self-tools-123456")
    await init_db()
    sm = get_sessionmaker()
    assert sm is not None
    async with sm() as session:
        user_a = AgentUser(status="ACTIVE")
        user_b = AgentUser(status="ACTIVE")
        session.add_all([user_a, user_b])
        await session.flush()
        session.add_all(
            [
                AgentProfile(user_id=user_a.id, interest_tags=[], muted_topics=[]),
                AgentProfile(user_id=user_b.id, interest_tags=[], muted_topics=[]),
            ]
        )
        await session.commit()
        ids = {"a": user_a.id, "b": user_b.id}
    try:
        yield sm, ids
    finally:
        await close_db()


@pytest.mark.asyncio
async def test_profile_requires_auth(test_db):
    tool = ManageAgentProfileTool()
    res = await tool.execute({"action": "GET"}, {})
    assert res["status_code"] == 401
    assert res["auth_required"] is True
    assert res["auth_kind"] == "agent"


@pytest.mark.asyncio
async def test_profile_get_update_cancel_scheduled_and_jwt_fallback(test_db):
    sm, ids = test_db
    user_a = ids["a"]
    async with sm() as session:
        session.add(
            AgentMessage(
                user_id=user_a,
                role="PROACTIVE",
                source_type="MORNING_BRIEF",
                content="scheduled-brief",
                delivery_status="SCHEDULED",
            )
        )
        session.add(
            AgentMessage(
                user_id=user_a,
                role="PROACTIVE",
                source_type="MORNING_BRIEF",
                content="delivered-brief",
                delivery_status="DELIVERED",
            )
        )
        await session.commit()

    tool = ManageAgentProfileTool()
    token_a, _ = issue_agent_jwt(user_a)
    ctx_jwt = {"x_agent_auth": f"Bearer {token_a}"}

    got = await tool.execute({"action": "GET"}, ctx_jwt)
    assert got["profile"]["briefingEnabled"] is False
    assert got["profile"]["autonomyLevel"] == "confirm_all"

    # 잘못된 시간 형식 거부
    bad = await tool.execute({"action": "UPDATE", "briefingTime": "25:99"}, {"agent_user_id": user_a})
    assert bad["persisted"] is False
    assert "HH:MM" in bad["error"]

    # 브리핑 켜기 + 증분 태그 추가 + 자율성 변경
    updated = await tool.execute(
        {
            "action": "UPDATE",
            "proactiveOptIn": True,
            "briefingEnabled": True,
            "briefingTime": "08:30",
            "autonomyLevel": "auto_safe",
            "addInterestTags": ["장학", "취업", "장학"],
        },
        {"agent_user_id": user_a},
    )
    prof = updated["profile"]
    assert prof["proactiveOptIn"] is True
    assert prof["briefingEnabled"] is True
    assert prof["briefingTime"] == "08:30"
    assert prof["autonomyLevel"] == "auto_safe"
    assert prof["interestTags"] == ["장학", "취업"]
    assert prof["consentedAt"] is not None

    # 증분 제거 및 뮤트 추가 + 브리핑 끄기 -> SCHEDULED 메시지 CANCELLED 전이
    turned_off = await tool.execute(
        {
            "action": "UPDATE",
            "briefingEnabled": False,
            "removeInterestTags": ["장학"],
            "addMutedTopics": ["행사"],
        },
        {"agent_user_id": user_a},
    )
    assert turned_off["profile"]["briefingEnabled"] is False
    assert turned_off["profile"]["interestTags"] == ["취업"]
    assert turned_off["profile"]["mutedTopics"] == ["행사"]
    assert turned_off["cancelledScheduledCount"] == 1

    async with sm() as session:
        from sqlalchemy import select

        msgs = (
            await session.execute(select(AgentMessage).where(AgentMessage.user_id == user_a))
        ).scalars().all()
        by_content = {m.content: m.delivery_status for m in msgs}
        assert by_content["scheduled-brief"] == "CANCELLED"
        assert by_content["delivered-brief"] == "DELIVERED"


@pytest.mark.asyncio
async def test_memory_crud_and_owner_isolation(test_db):
    _, ids = test_db
    ctx_a = {"agent_user_id": ids["a"]}
    ctx_b = {"agent_user_id": ids["b"]}
    tool = ManageAgentMemoryTool()

    added = await tool.execute(
        {"action": "ADD", "factText": "2026-2학기 교환학생 준비", "category": "goal"},
        ctx_a,
    )
    mem_id = added["memory"]["id"]

    listed_a = await tool.execute({"action": "LIST"}, ctx_a)
    assert len(listed_a["memories"]) == 1

    # 타인 접근 차단
    upd_b = await tool.execute({"action": "UPDATE", "memoryId": mem_id, "factText": "변조"}, ctx_b)
    assert upd_b["status_code"] == 404
    del_b = await tool.execute({"action": "DELETE", "memoryId": mem_id}, ctx_b)
    assert del_b["status_code"] == 404

    upd_a = await tool.execute(
        {"action": "UPDATE", "memoryId": mem_id, "factText": "유럽 교환학생 준비"},
        ctx_a,
    )
    assert upd_a["memory"]["factText"] == "유럽 교환학생 준비"

    await tool.execute({"action": "ADD", "factText": "두 번째 기억"}, ctx_a)
    cleared = await tool.execute({"action": "CLEAR"}, ctx_a)
    assert cleared["deleted"] == 2
    assert (await tool.execute({"action": "LIST"}, ctx_a))["memories"] == []


@pytest.mark.asyncio
async def test_open_loops_and_owner_isolation(test_db):
    sm, ids = test_db
    async with sm() as session:
        loop = AgentOpenLoop(
            user_id=ids["a"],
            source_key="notice-100",
            title="국가장학금 신청 마감",
            category="SCHOLARSHIP",
            status="OPEN",
        )
        session.add(loop)
        await session.commit()
        await session.refresh(loop)
        loop_id = loop.id

    tool = ManageAgentOpenLoopsTool()
    listed = await tool.execute({"action": "LIST"}, {"agent_user_id": ids["a"]})
    assert len(listed["items"]) == 1
    assert listed["items"][0]["id"] == loop_id

    blocked = await tool.execute(
        {"action": "UPDATE_STATUS", "loopId": loop_id, "status": "DONE"},
        {"agent_user_id": ids["b"]},
    )
    assert blocked["status_code"] == 404

    updated = await tool.execute(
        {"action": "UPDATE_STATUS", "loopId": loop_id, "status": "DONE"},
        {"agent_user_id": ids["a"]},
    )
    assert updated["item"]["status"] == "DONE"
    assert (await tool.execute({"action": "LIST"}, {"agent_user_id": ids["a"]}))["items"] == []


@pytest.mark.asyncio
async def test_jobs_list_toggle_delete_and_owner_isolation(test_db):
    sm, ids = test_db
    async with sm() as session:
        job = AgentJob(
            user_id=ids["a"],
            title="장학 공지 감시",
            goal="장학 공지 확인",
            recipe_json={},
            target_time="08:00",
            repeat_type="EVERYDAY",
            enabled=True,
        )
        session.add(job)
        await session.commit()
        await session.refresh(job)
        job_id = job.id

    tool = ManageAgentJobsTool()
    listed = await tool.execute({"action": "LIST"}, {"agent_user_id": ids["a"]})
    assert len(listed["jobs"]) == 1
    assert listed["jobs"][0]["id"] == job_id

    blocked = await tool.execute(
        {"action": "TOGGLE", "jobId": job_id, "enabled": False},
        {"agent_user_id": ids["b"]},
    )
    assert blocked["status_code"] == 404

    toggled = await tool.execute(
        {"action": "TOGGLE", "jobId": job_id, "enabled": False},
        {"agent_user_id": ids["a"]},
    )
    assert toggled["job"]["enabled"] is False

    deleted = await tool.execute({"action": "DELETE", "jobId": job_id}, {"agent_user_id": ids["a"]})
    assert deleted["ok"] is True
    assert (await tool.execute({"action": "LIST"}, {"agent_user_id": ids["a"]}))["jobs"] == []
