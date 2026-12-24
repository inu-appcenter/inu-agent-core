"""Stage 4 범용 능동 감시·루틴 엔진(SERVER + DEVICE + 브리핑 연동 + P2 임베딩 보충) 테스트."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.agent.jobs.recipe import RecipeError, validate_recipe
from app.core.config import settings
from app.core.jwt_auth import issue_agent_jwt
from app.db.base import close_db, get_sessionmaker, init_db
from app.db.models import AgentDeliveryChannel, AgentJob, AgentMessage, AgentProfile, AgentUser, NoticeStructuredCache
from app.main import app
from app.proactive.briefing_synthesizer import build_user_suffix
from app.proactive.notice_extractor import RawNotice, extract_and_cache_notice
from app.proactive.nudge_guard import KST
from app.proactive.scheduler import ProactiveScheduler
from app.proactive.service import _load_watch_highlights
from app.tools.agent_job_tool import ScheduleAgentJobTool


@pytest.fixture()
def stage4_db(monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setattr(settings, "AGENT_JWT_SECRET", "stage4-test-secret-key-at-least-32-chars")
    asyncio.run(close_db())
    asyncio.run(init_db())
    yield
    asyncio.run(close_db())


def test_device_recipe_allows_query_and_blocks_mutation():
    ok_recipe = validate_recipe(
        {
            "execution_side": "DEVICE",
            "goal": "이번 학기 성적 공개 알림",
            "steps": [{"tool": "PORTAL_GET_SEMESTER_GRADES", "args": {}}],
            "condition": {"type": "count_increase"},
            "fallback": "none",
        }
    )
    assert ok_recipe.execution_side == "DEVICE"
    assert ok_recipe.condition.type == "count_increase"

    with pytest.raises(RecipeError):
        validate_recipe(
            {
                "execution_side": "DEVICE",
                "goal": "열람실 좌석 자동 예약",
                "steps": [{"tool": "LIB_RESERVE_SEAT", "args": {}}],
                "fallback": "none",
            }
        )

    with pytest.raises(RecipeError):
        validate_recipe(
            {
                "execution_side": "DEVICE",
                "goal": "외박 자동 신청",
                "steps": [{"tool": "DORM_APPLY_SLEEPOVER", "args": {}}],
                "fallback": "none",
            }
        )


def test_device_watch_lifecycle_and_briefing_highlights(stage4_db):
    async def _seed_user():
        sm = get_sessionmaker()
        assert sm is not None
        async with sm() as session:
            user = AgentUser(identity_hash="hash-stage4-dev", status="ACTIVE")
            session.add(user)
            await session.flush()
            session.add(AgentProfile(user_id=user.id, proactive_opt_in=True, briefing_enabled=True))
            session.add(
                AgentDeliveryChannel(
                    user_id=user.id,
                    channel_type="AGENT_APP_PUSH",
                    external_target_id="fcm-tok-1",
                    enabled=True,
                )
            )
            await session.commit()
            return user.id

    uid = asyncio.run(_seed_user())
    token, _ = issue_agent_jwt(uid)
    headers = {"X-Agent-Auth": f"Bearer {token}"}

    # 1) ScheduleAgentJobTool로 DEVICE 성적 감시 생성 (oneShot + INTERVAL)
    tool = ScheduleAgentJobTool()
    created = asyncio.run(
        tool.execute(
            {
                "goal": "포탈에 이번 학기 성적 나오면 알려줘",
                "executionSide": "DEVICE",
                "deviceActionId": "PORTAL_GET_SEMESTER_GRADES",
                "repeatType": "INTERVAL",
                "intervalMinutes": 30,
                "oneShot": True,
                "ttlDays": 14,
            },
            {"agent_user_id": uid},
        )
    )
    assert created["ok"] is True
    job_id = created["saved"]["id"]
    assert created["saved"]["executionSide"] == "DEVICE"
    assert created["saved"]["intervalMinutes"] == 30
    assert created["saved"]["oneShot"] is True
    assert created["saved"]["expiresAt"] is not None

    with TestClient(app) as client:
        # 2) 기기 감시 목록 조회
        r_list = client.get("/api/v1/agent/jobs/device", headers=headers)
        assert r_list.status_code == 200
        watches = r_list.json()["watches"]
        assert len(watches) == 1
        assert watches[0]["id"] == job_id

        # 3) 최초 기준선 시드 (changed=False)
        r_seed = client.post(
            f"/api/v1/agent/jobs/{job_id}/device-report",
            headers=headers,
            json={"changed": False, "digestHash": "hash-v1", "status": "OK"},
        )
        assert r_seed.status_code == 200
        assert r_seed.json()["job"]["lastStatus"] == "EMPTY"
        assert r_seed.json()["job"]["enabled"] is True

        # 4) 변화 감지 보고 (localNotified=True, oneShot -> COMPLETED)
        r_hit = client.post(
            f"/api/v1/agent/jobs/{job_id}/device-report",
            headers=headers,
            json={
                "changed": True,
                "digestHash": "hash-v2",
                "summaryTitle": "새 성적 2과목 등록",
                "summaryBody": "포탈에 이번 학기 성적 2과목이 새로 올라왔어요.",
                "status": "OK",
                "localNotified": True,
            },
        )
        assert r_hit.status_code == 200
        hit_job = r_hit.json()["job"]
        assert hit_job["lastStatus"] == "COMPLETED"
        assert hit_job["enabled"] is False

        # 5) 타임라인 기록 및 브리핑 watch_highlights 확인 (TestClient lifespan 종료 전)
        async def _check_briefing():
            sm = get_sessionmaker()
            assert sm is not None
            now = datetime.now(KST)
            from sqlalchemy import select

            async with sm() as session:
                msgs = (await session.execute(select(AgentMessage).where(AgentMessage.user_id == uid))).scalars().all()
                assert len(msgs) == 1
                assert "새 성적 2과목 등록" in msgs[0].content

                highlights = await _load_watch_highlights(session, uid, now)
                assert any("새 성적 2과목 등록" in h for h in highlights)

                prof = (await session.execute(select(AgentProfile).where(AgentProfile.user_id == uid))).scalar_one()
                suffix = build_user_suffix(prof, [], [], [], now, watch_highlights=highlights)
                assert "감시·루틴 현황:" in suffix
                assert "새 성적 2과목 등록" in suffix

        asyncio.run(_check_briefing())


def test_scheduler_server_interval_weekly_and_expiry(stage4_db, monkeypatch):
    executed_ids = []

    async def fake_execute(session, job, *, manual=False, adapters=None, runner_fn=None):
        executed_ids.append(job.id)
        job.last_run_at = datetime.now(timezone.utc)
        job.last_status = "EMPTY"
        await session.commit()
        return {"status": "ok", "notify": False}

    import app.api.v1.jobs as jobs_api

    monkeypatch.setattr(jobs_api, "execute_and_record_job", fake_execute)

    async def _run():
        sm = get_sessionmaker()
        assert sm is not None
        now_kst = datetime(2026, 12, 28, 9, 0, tzinfo=KST)  # 월요일 (weekday=0)
        now_utc = now_kst.astimezone(timezone.utc)

        async with sm() as session:
            user = AgentUser(identity_hash="hash-stage4-sched", status="ACTIVE")
            session.add(user)
            await session.flush()

            j_interval = AgentJob(
                user_id=user.id,
                title="열람실 빈자리",
                goal="열람실 빈자리",
                recipe_json={"execution_side": "SERVER", "goal": "열람실", "steps": [{"tool": "library_reading_rooms_status"}]},
                target_time="00:00",
                repeat_type="INTERVAL",
                execution_side="SERVER",
                interval_minutes=30,
                last_run_at=now_utc - timedelta(minutes=35),
                enabled=True,
            )
            j_weekly_hit = AgentJob(
                user_id=user.id,
                title="월요일 요약",
                goal="월요일 요약",
                recipe_json={"execution_side": "SERVER", "goal": "요약", "steps": [{"tool": "search_notices"}]},
                target_time="09:00",
                repeat_type="WEEKLY",
                execution_side="SERVER",
                weekdays_json=[0],
                enabled=True,
            )
            j_weekly_skip = AgentJob(
                user_id=user.id,
                title="화요일 요약",
                goal="화요일 요약",
                recipe_json={"execution_side": "SERVER", "goal": "요약", "steps": [{"tool": "search_notices"}]},
                target_time="09:00",
                repeat_type="WEEKLY",
                execution_side="SERVER",
                weekdays_json=[1],
                enabled=True,
            )
            j_device = AgentJob(
                user_id=user.id,
                title="성적 감시",
                goal="성적 감시",
                recipe_json={"execution_side": "DEVICE", "goal": "성적", "steps": [{"tool": "PORTAL_GET_SEMESTER_GRADES"}]},
                target_time="09:00",
                repeat_type="INTERVAL",
                execution_side="DEVICE",
                interval_minutes=15,
                enabled=True,
            )
            j_expired = AgentJob(
                user_id=user.id,
                title="만료 감시",
                goal="만료 감시",
                recipe_json={"execution_side": "SERVER", "goal": "만료", "steps": [{"tool": "search_notices"}]},
                target_time="09:00",
                repeat_type="EVERYDAY",
                execution_side="SERVER",
                expires_at=now_utc - timedelta(minutes=1),
                enabled=True,
            )
            session.add_all([j_interval, j_weekly_hit, j_weekly_skip, j_device, j_expired])
            await session.commit()
            ids = (j_interval.id, j_weekly_hit.id, j_weekly_skip.id, j_device.id, j_expired.id)

        await ProactiveScheduler._run_due_jobs(sm, now_kst)

        assert ids[0] in executed_ids
        assert ids[1] in executed_ids
        assert ids[2] not in executed_ids
        assert ids[3] not in executed_ids  # DEVICE는 서버가 실행하지 않음
        assert ids[4] not in executed_ids

        async with sm() as session:
            from sqlalchemy import select

            ex_row = (await session.execute(select(AgentJob).where(AgentJob.id == ids[4]))).scalar_one()
            assert ex_row.enabled is False
            assert ex_row.last_status == "EXPIRED"

    asyncio.run(_run())


def test_notice_extractor_backfills_missing_embedding_on_cache_hit(stage4_db):
    class _FixedEmbedder:
        def __init__(self):
            self.calls = 0

        async def embed(self, texts):
            self.calls += 1
            return [[0.5] + [0.0] * 1023 for _ in texts]

    async def _run():
        sm = get_sessionmaker()
        assert sm is not None
        raw = RawNotice(
            title="임베딩 보충 테스트 공지",
            url="https://www.inu.ac.kr/notice/backfill-1",
            body="본문 내용입니다.",
            content_hash="same-hash-1",
        )
        async with sm() as session:
            first, hit1 = await extract_and_cache_notice(session, raw, llm_fn=None, embedder=None)
            assert hit1 is False
            assert first.embedding is None

            emb = _FixedEmbedder()
            second, hit2 = await extract_and_cache_notice(session, raw, llm_fn=None, embedder=emb)
            assert hit2 is True
            assert emb.calls == 1
            assert second.embedding is not None and len(second.embedding) == 1024

            # 이미 채워졌으면 재호출하지 않음
            third, hit3 = await extract_and_cache_notice(session, raw, llm_fn=None, embedder=emb)
            assert hit3 is True
            assert emb.calls == 1
            assert third.embedding is not None

    asyncio.run(_run())


def test_stage45_erp_rules_guardrails_and_self_heal(stage4_db):
    from app.rules.catalog import DEFAULT_ACTION_RULES

    new_five = (
        "PORTAL_GET_PROVISIONAL_GRADES",
        "PORTAL_GET_COURSE_EVAL_STATUS",
        "PORTAL_GET_GRADUATION_PROGRESS",
        "PORTAL_GET_ATTENDANCE_APPEALS",
        "PORTAL_GET_DORM_APPLICATION",
    )
    for aid in new_five:
        assert aid in DEFAULT_ACTION_RULES
        assert DEFAULT_ACTION_RULES[aid].action_type == "QUERY"
        rec = validate_recipe(
            {
                "execution_side": "DEVICE",
                "goal": f"{aid} 감시",
                "steps": [{"tool": aid, "args": {}}],
                "fallback": "none",
            }
        )
        assert rec.execution_side == "DEVICE"

    async def _seed_user():
        sm = get_sessionmaker()
        assert sm is not None
        async with sm() as session:
            user = AgentUser(identity_hash="hash-stage45-guard", status="ACTIVE")
            session.add(user)
            await session.commit()
            return user.id

    uid = asyncio.run(_seed_user())
    tool = ScheduleAgentJobTool()

    # 1) DEVICE 최소 주기 30분 강제 (15분 요청 -> 30분 보정)
    created = asyncio.run(
        tool.execute(
            {
                "goal": "확정전 성적 공개 알림",
                "executionSide": "DEVICE",
                "deviceActionId": "PORTAL_GET_PROVISIONAL_GRADES",
                "repeatType": "INTERVAL",
                "intervalMinutes": 15,
            },
            {"agent_user_id": uid},
        )
    )
    assert created["ok"] is True
    assert created["saved"]["intervalMinutes"] == 30
    first_id = created["saved"]["id"]

    # 2) 유저당 활성 DEVICE 감시 최대 5개 제한
    for idx in range(4):
        r = asyncio.run(
            tool.execute(
                {
                    "goal": f"감시 {idx}",
                    "executionSide": "DEVICE",
                    "deviceActionId": new_five[idx + 1],
                    "repeatType": "INTERVAL",
                    "intervalMinutes": 60,
                },
                {"agent_user_id": uid},
            )
        )
        assert r["ok"] is True

    sixth = asyncio.run(
        tool.execute(
            {
                "goal": "초과 감시",
                "executionSide": "DEVICE",
                "deviceActionId": "PORTAL_GET_PROVISIONAL_GRADES",
                "repeatType": "INTERVAL",
                "intervalMinutes": 60,
            },
            {"agent_user_id": uid},
        )
    )
    assert "error" in sixth and "최대 5개" in sixth["error"]

    # 3) 연속 3회 ERROR 보고 시 STOPPED + enabled=False 자동 전환
    token, _ = issue_agent_jwt(uid)
    headers = {"X-Agent-Auth": f"Bearer {token}"}
    with TestClient(app) as client:
        for expected_status, expected_enabled in (("ERROR", True), ("ERROR", True), ("STOPPED", False)):
            res = client.post(
                f"/api/v1/agent/jobs/{first_id}/device-report",
                headers=headers,
                json={"changed": False, "digestHash": "", "status": "ERROR"},
            )
            assert res.status_code == 200
            assert res.json()["job"]["lastStatus"] == expected_status
            assert res.json()["job"]["enabled"] is expected_enabled

