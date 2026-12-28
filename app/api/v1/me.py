"""에이전트 유저 본인 API (/api/v1/me/*): 영속 메시지 · 읽음 · 피드백 · 프로필 · 장기 기억 · 탈퇴."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.jwt_auth import get_current_agent_user_id
from app.db.base import get_db_session
from app.db.models import (
    AgentCampusSnapshot,
    AgentDeliveryChannel,
    AgentDeviceToken,
    AgentMemory,
    AgentMessage,
    AgentOpenLoop,
    AgentProfile,
    AgentUser,
    utcnow,
)

router = APIRouter(prefix="/me")

_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


def _normalize_string_list(items: List[str], max_items: int = 20, max_len: int = 40) -> List[str]:
    seen = set()
    out: List[str] = []
    for raw in items:
        val = str(raw or "").strip()[:max_len]
        if not val or val in seen:
            continue
        seen.add(val)
        out.append(val)
        if len(out) >= max_items:
            break
    return out


class MessageFeedbackRequest(BaseModel):
    feedback: Literal["HELPFUL", "DISMISSED", "MUTE_TOPIC"]
    topic: Optional[str] = Field(default=None, max_length=40)

    model_config = {"extra": "ignore"}


class ProfileUpdateRequest(BaseModel):
    proactiveOptIn: Optional[bool] = None
    briefingEnabled: Optional[bool] = None
    briefingTime: Optional[str] = None
    quietHoursEnabled: Optional[bool] = None
    quietStart: Optional[str] = None
    quietEnd: Optional[str] = None
    maxDailyProactive: Optional[int] = Field(default=None, ge=0, le=5)
    autonomyLevel: Optional[Literal["confirm_all", "auto_safe"]] = None
    campusSnapshotOptIn: Optional[bool] = None
    department: Optional[str] = Field(default=None, max_length=80)
    admissionYear: Optional[int] = Field(default=None, ge=1990, le=2100)
    interestTags: Optional[List[str]] = None
    mutedTopics: Optional[List[str]] = None

    model_config = {"extra": "ignore"}

    @field_validator("briefingTime", "quietStart", "quietEnd")
    @classmethod
    def _check_hhmm(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        s = v.strip()
        if not _HHMM_RE.match(s):
            raise ValueError("시간 형식은 HH:MM 이어야 합니다.")
        return s


class MemoryCreateRequest(BaseModel):
    factText: str = Field(..., min_length=1, max_length=200)
    category: str = Field(default="general", max_length=40)
    expiresAt: Optional[datetime] = None

    model_config = {"extra": "ignore"}


class MemoryUpdateRequest(BaseModel):
    factText: str = Field(..., min_length=1, max_length=200)
    category: Optional[str] = Field(default=None, max_length=40)

    model_config = {"extra": "ignore"}


class OpenLoopUpdateRequest(BaseModel):
    status: Literal["OPEN", "DONE", "DISMISSED"]

    model_config = {"extra": "ignore"}


async def _ensure_profile(session: AsyncSession, user_id: str) -> AgentProfile:
    user_res = await session.execute(select(AgentUser).where(AgentUser.id == user_id))
    user = user_res.scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=404, detail="존재하지 않는 사용자입니다.")
    prof_res = await session.execute(select(AgentProfile).where(AgentProfile.user_id == user_id))
    profile = prof_res.scalar_one_or_none()
    if profile is None:
        profile = AgentProfile(user_id=user_id, interest_tags=[], muted_topics=[])
        session.add(profile)
        await session.flush()
    return profile


@router.get("/messages", summary="영속 대화 타임라인 커서 조회")
async def list_my_messages(
    beforeId: Optional[int] = Query(default=None, ge=1),
    limit: int = Query(default=30, ge=1, le=100),
    user_id: str = Depends(get_current_agent_user_id),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    stmt = select(AgentMessage).where(
        AgentMessage.user_id == user_id,
        AgentMessage.source_type != "CHAT_ROOM",
        AgentMessage.delivery_status == "DELIVERED",
    )
    if beforeId is not None:
        stmt = stmt.where(AgentMessage.id < beforeId)
    stmt = stmt.order_by(AgentMessage.id.desc()).limit(limit + 1)

    rows = list((await session.execute(stmt)).scalars().all())
    has_more = len(rows) > limit
    page = rows[:limit]
    page.reverse()  # 화면 표시용 시간 오름차순
    next_cursor = page[0].id if (has_more and page) else None
    return {
        "messages": [m.to_public_dict() for m in page],
        "hasMore": has_more,
        "nextCursor": next_cursor,
    }


@router.post("/messages/{message_id}/read", summary="메시지 읽음 처리")
async def mark_message_read(
    message_id: int,
    user_id: str = Depends(get_current_agent_user_id),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    res = await session.execute(
        select(AgentMessage).where(AgentMessage.id == message_id, AgentMessage.user_id == user_id)
    )
    msg = res.scalar_one_or_none()
    if msg is None:
        raise HTTPException(status_code=404, detail="메시지를 찾을 수 없습니다.")
    if msg.read_at is None:
        msg.read_at = utcnow()
        await session.commit()
    return {"ok": True, "id": msg.id, "readAt": msg.read_at.isoformat()}


@router.post("/messages/{message_id}/feedback", summary="선톡·메시지 피드백")
async def submit_message_feedback(
    message_id: int,
    body: MessageFeedbackRequest,
    user_id: str = Depends(get_current_agent_user_id),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    res = await session.execute(
        select(AgentMessage).where(AgentMessage.id == message_id, AgentMessage.user_id == user_id)
    )
    msg = res.scalar_one_or_none()
    if msg is None:
        raise HTTPException(status_code=404, detail="메시지를 찾을 수 없습니다.")

    msg.feedback = body.feedback
    muted_added: Optional[str] = None
    if body.feedback == "MUTE_TOPIC":
        topic = (body.topic or msg.source_type or "").strip()[:40]
        if topic:
            profile = await _ensure_profile(session, user_id)
            current = list(profile.muted_topics or [])
            if topic not in current:
                current.append(topic)
                profile.muted_topics = current
                muted_added = topic

    await session.commit()
    return {"ok": True, "id": msg.id, "feedback": msg.feedback, "mutedTopic": muted_added}


@router.get("/profile", summary="내 개인화 프로필 조회")
async def get_my_profile(
    user_id: str = Depends(get_current_agent_user_id),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    profile = await _ensure_profile(session, user_id)
    await session.commit()
    await session.refresh(profile)
    return {"profile": profile.to_public_dict()}


@router.put("/profile", summary="내 개인화 프로필 및 Opt-in 설정 수정")
async def update_my_profile(
    body: ProfileUpdateRequest,
    user_id: str = Depends(get_current_agent_user_id),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    profile = await _ensure_profile(session, user_id)

    if body.proactiveOptIn is not None:
        if body.proactiveOptIn and not profile.proactive_opt_in and profile.consented_at is None:
            profile.consented_at = utcnow()
        profile.proactive_opt_in = body.proactiveOptIn
    if body.briefingEnabled is not None:
        profile.briefing_enabled = body.briefingEnabled
    if body.briefingTime is not None:
        profile.briefing_time = body.briefingTime
    if body.quietHoursEnabled is not None:
        profile.quiet_hours_enabled = body.quietHoursEnabled
    if body.quietStart is not None:
        profile.quiet_start = body.quietStart
    if body.quietEnd is not None:
        profile.quiet_end = body.quietEnd
    if body.maxDailyProactive is not None:
        profile.max_daily_proactive = body.maxDailyProactive
    if body.autonomyLevel is not None:
        profile.autonomy_level = body.autonomyLevel
    if body.campusSnapshotOptIn is not None:
        profile.campus_snapshot_opt_in = body.campusSnapshotOptIn
        if not body.campusSnapshotOptIn:
            await _delete_campus_snapshot_and_loops(session, user_id)
    if not profile.proactive_opt_in or not profile.briefing_enabled:
        from sqlalchemy import update

        await session.execute(
            update(AgentMessage)
            .where(
                AgentMessage.user_id == user_id,
                AgentMessage.delivery_status == "SCHEDULED",
            )
            .values(delivery_status="CANCELLED")
        )
    if body.department is not None:
        profile.department = body.department.strip() or None
    if body.admissionYear is not None:
        profile.admission_year = body.admissionYear
    if body.interestTags is not None:
        profile.interest_tags = _normalize_string_list(body.interestTags)
    if body.mutedTopics is not None:
        profile.muted_topics = _normalize_string_list(body.mutedTopics)

    profile.updated_at = utcnow()
    await session.commit()
    await session.refresh(profile)
    return {"profile": profile.to_public_dict()}


@router.get("/memories", summary="내 장기 기억 목록 조회")
async def list_my_memories(
    user_id: str = Depends(get_current_agent_user_id),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    now = datetime.now(timezone.utc)
    res = await session.execute(
        select(AgentMemory)
        .where(AgentMemory.user_id == user_id)
        .order_by(AgentMemory.id.desc())
        .limit(50)
    )
    items = [
        m.to_public_dict()
        for m in res.scalars().all()
        if m.expires_at is None or (m.expires_at if m.expires_at.tzinfo else m.expires_at.replace(tzinfo=timezone.utc)) > now
    ]
    return {"memories": items}


@router.post("/memories", summary="장기 기억 추가")
async def create_my_memory(
    body: MemoryCreateRequest,
    user_id: str = Depends(get_current_agent_user_id),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    await _ensure_profile(session, user_id)
    clean_fact = body.factText.strip()
    from app.proactive.memory_extractor import embed_memory_fact
    vec = await embed_memory_fact(clean_fact)
    mem = AgentMemory(
        user_id=user_id,
        fact_text=clean_fact,
        category=(body.category or "general").strip()[:40],
        expires_at=body.expiresAt,
        embedding=vec,
    )
    session.add(mem)
    await session.commit()
    await session.refresh(mem)
    return {"memory": mem.to_public_dict()}


@router.patch("/memories/{memory_id}", summary="장기 기억 수정")
async def update_my_memory(
    memory_id: int,
    body: MemoryUpdateRequest,
    user_id: str = Depends(get_current_agent_user_id),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    mem = (
        await session.execute(
            select(AgentMemory).where(AgentMemory.id == memory_id, AgentMemory.user_id == user_id)
        )
    ).scalar_one_or_none()
    if mem is None:
        raise HTTPException(status_code=404, detail="기억을 찾을 수 없습니다.")
    clean_fact = body.factText.strip()
    mem.fact_text = clean_fact
    if body.category is not None:
        mem.category = body.category.strip()[:40] or "general"
    from app.proactive.memory_extractor import embed_memory_fact
    vec = await embed_memory_fact(clean_fact)
    if vec is not None:
        mem.embedding = vec
    await session.commit()
    await session.refresh(mem)
    return {"memory": mem.to_public_dict()}


@router.get("/open-loops", summary="미해결 마감 항목(Open-Loop) 목록")
async def list_my_open_loops(
    status: Optional[Literal["OPEN", "DONE", "DISMISSED"]] = Query(default="OPEN"),
    user_id: str = Depends(get_current_agent_user_id),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    stmt = select(AgentOpenLoop).where(AgentOpenLoop.user_id == user_id)
    if status is not None:
        stmt = stmt.where(AgentOpenLoop.status == status)
    stmt = stmt.order_by(AgentOpenLoop.deadline_at.asc().nullslast(), AgentOpenLoop.id.desc()).limit(30)
    rows = (await session.execute(stmt)).scalars().all()
    return {"items": [r.to_public_dict() for r in rows]}


@router.patch("/open-loops/{loop_id}", summary="미해결 마감 항목 상태 변경")
async def update_my_open_loop(
    loop_id: int,
    body: OpenLoopUpdateRequest,
    user_id: str = Depends(get_current_agent_user_id),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    row = (
        await session.execute(
            select(AgentOpenLoop).where(AgentOpenLoop.id == loop_id, AgentOpenLoop.user_id == user_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="항목을 찾을 수 없습니다.")
    row.status = body.status
    await session.commit()
    await session.refresh(row)
    return {"item": row.to_public_dict()}


@router.post("/onboarding-preview", summary="온보딩 완료 직후 아침 브리핑 미리보기 및 활용법 카드 생성")
async def create_onboarding_preview(
    user_id: str = Depends(get_current_agent_user_id),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    profile = await _ensure_profile(session, user_id)
    existing = (
        await session.execute(
            select(AgentMessage.id)
            .where(AgentMessage.user_id == user_id, AgentMessage.source_type == "ONBOARDING")
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return {"ok": True, "created": False}

    interests = ", ".join(profile.interest_tags or ["학사", "장학"])
    briefing_time = profile.briefing_time or "08:00"
    dept_prefix = f"{profile.department} 맞춤으로 " if profile.department else ""
    preview_text = (
        f"준비가 끝났어요. 내일부터 매일 {briefing_time}에 {dept_prefix}'{interests}' 소식과 마감을 먼저 골라 브리핑해드릴게요.\n\n"
        "아래 버튼으로 바로 첫 작업을 맡겨보실 수 있어요."
    )
    actions = [
        {"type": "PROMPT", "label": "이번 달 학사 일정", "prompt": "이번 달 학사일정 알려줘"},
        {"type": "PROMPT", "label": "최근 장학 공지", "prompt": "최근 장학금 공지 찾아줘"},
        {"type": "PROMPT", "label": "오늘 학식 메뉴", "prompt": "오늘 학식 메뉴 알려줘"},
    ]
    msg = AgentMessage(
        user_id=user_id,
        role="PROACTIVE",
        source_type="ONBOARDING",
        content=preview_text,
        cards_json=[],
        actions_json=actions,
    )
    session.add(msg)
    await session.commit()
    await session.refresh(msg)
    return {"ok": True, "created": True, "message": msg.to_public_dict()}


@router.delete("/memories/{memory_id}", summary="장기 기억 개별 삭제")
async def delete_my_memory(
    memory_id: int,
    user_id: str = Depends(get_current_agent_user_id),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    res = await session.execute(
        delete(AgentMemory).where(AgentMemory.id == memory_id, AgentMemory.user_id == user_id)
    )
    if (res.rowcount or 0) == 0:
        raise HTTPException(status_code=404, detail="기억을 찾을 수 없습니다.")
    await session.commit()
    return {"ok": True, "deleted": 1}


@router.delete("/memories", summary="장기 기억 전체 삭제")
async def clear_my_memories(
    user_id: str = Depends(get_current_agent_user_id),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    res = await session.execute(delete(AgentMemory).where(AgentMemory.user_id == user_id))
    await session.commit()
    return {"ok": True, "deleted": int(res.rowcount or 0)}


@router.delete("", summary="에이전트 계정 및 모든 개인화 데이터 일괄 삭제")
async def delete_my_account(
    user_id: str = Depends(get_current_agent_user_id),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    res = await session.execute(select(AgentUser).where(AgentUser.id == user_id))
    user = res.scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=404, detail="존재하지 않는 사용자입니다.")
    await session.delete(user)
    await session.commit()
    return {"ok": True}


class DeviceRegisterRequest(BaseModel):
    deviceId: str = Field(..., min_length=4, max_length=64)
    platform: Literal["ios", "android"]
    fcmToken: str = Field(..., min_length=10, max_length=512)

    model_config = {"extra": "ignore"}


@router.post("/devices", summary="단독 앱 기기 FCM 푸시 토큰 등록")
async def register_my_device(
    body: DeviceRegisterRequest,
    user_id: str = Depends(get_current_agent_user_id),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    await _ensure_profile(session, user_id)
    now = utcnow()
    device_id = body.deviceId.strip()

    existing = (
        await session.execute(
            select(AgentDeviceToken).where(
                AgentDeviceToken.user_id == user_id,
                AgentDeviceToken.device_id == device_id,
            )
        )
    ).scalar_one_or_none()
    if existing is None:
        session.add(
            AgentDeviceToken(
                user_id=user_id,
                device_id=device_id,
                platform=body.platform,
                fcm_token=body.fcmToken.strip(),
                enabled=True,
                updated_at=now,
            )
        )
    else:
        existing.platform = body.platform
        existing.fcm_token = body.fcmToken.strip()
        existing.enabled = True
        existing.updated_at = now

    ch = (
        await session.execute(
            select(AgentDeliveryChannel).where(
                AgentDeliveryChannel.user_id == user_id,
                AgentDeliveryChannel.channel_type == "AGENT_APP_PUSH",
            )
        )
    ).scalar_one_or_none()
    if ch is None:
        session.add(
            AgentDeliveryChannel(
                user_id=user_id,
                channel_type="AGENT_APP_PUSH",
                external_target_id=user_id,
                enabled=True,
                updated_at=now,
            )
        )
    else:
        ch.external_target_id = user_id
        ch.enabled = True
        ch.updated_at = now

    await session.commit()
    return {"ok": True, "deviceId": device_id, "channel": "AGENT_APP_PUSH"}


@router.delete("/devices/{device_id}", summary="단독 앱 기기 FCM 푸시 토큰 해제")
async def unregister_my_device(
    device_id: str,
    user_id: str = Depends(get_current_agent_user_id),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    res = await session.execute(
        delete(AgentDeviceToken).where(
            AgentDeviceToken.user_id == user_id,
            AgentDeviceToken.device_id == device_id.strip(),
        )
    )
    if (res.rowcount or 0) == 0:
        raise HTTPException(status_code=404, detail="등록된 기기를 찾을 수 없습니다.")
    await session.commit()
    return {"ok": True, "deleted": 1}



async def _delete_campus_snapshot_and_loops(session: AsyncSession, user_id: str) -> None:
    await session.execute(delete(AgentCampusSnapshot).where(AgentCampusSnapshot.user_id == user_id))
    await session.execute(
        delete(AgentOpenLoop).where(
            AgentOpenLoop.user_id == user_id,
            (AgentOpenLoop.source_key.startswith("lms:")) | (AgentOpenLoop.source_key.startswith("lib:")),
        )
    )


class SnapshotTimetableItem(BaseModel):
    dayOfWeek: str = Field(..., min_length=1, max_length=16)
    startTime: str = Field(..., min_length=1, max_length=10)
    endTime: str = Field(default="", max_length=10)
    courseName: str = Field(..., min_length=1, max_length=100)
    room: str = Field(default="", max_length=60)

    model_config = {"extra": "ignore", "str_strip_whitespace": True}


class SnapshotLmsTaskItem(BaseModel):
    taskKey: str = Field(default="", max_length=80)
    courseName: str = Field(default="", max_length=100)
    title: str = Field(..., min_length=1, max_length=160)
    dueAt: Optional[str] = Field(default=None, max_length=32)
    submitted: bool = False

    model_config = {"extra": "ignore", "str_strip_whitespace": True}


class SnapshotLibraryLoanItem(BaseModel):
    loanKey: str = Field(default="", max_length=80)
    title: str = Field(..., min_length=1, max_length=160)
    dueDate: str = Field(..., min_length=1, max_length=32)
    renewable: bool = False

    model_config = {"extra": "ignore", "str_strip_whitespace": True}


class CampusSnapshotRequest(BaseModel):
    timetable: Optional[List[SnapshotTimetableItem]] = None
    lmsTasks: Optional[List[SnapshotLmsTaskItem]] = None
    libraryLoans: Optional[List[SnapshotLibraryLoanItem]] = None

    model_config = {"extra": "ignore"}


def _parse_snapshot_dt(raw: Optional[str]) -> Optional[datetime]:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
        if len(s) == 10 and "T" not in s and " " not in s:
            dt = dt.replace(hour=23, minute=59, second=59)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone(timedelta(hours=9)))
    except ValueError:
        return None


async def _upsert_snapshot_loop(
    session: AsyncSession,
    *,
    user_id: str,
    source_key: str,
    title: str,
    category: str,
    deadline_at: Optional[datetime],
    mark_done: bool = False,
) -> None:
    from sqlalchemy.exc import IntegrityError

    existing = (
        await session.execute(
            select(AgentOpenLoop).where(AgentOpenLoop.user_id == user_id, AgentOpenLoop.source_key == source_key)
        )
    ).scalar_one_or_none()
    if mark_done:
        if existing is not None and existing.status == "OPEN":
            existing.status = "DONE"
        return
    if existing is not None:
        existing.title = title
        existing.deadline_at = deadline_at
        if existing.status == "DONE":
            existing.status = "OPEN"
        return
    loop = AgentOpenLoop(
        user_id=user_id,
        source_key=source_key,
        title=title,
        category=category,
        deadline_at=deadline_at,
        status="OPEN",
    )
    try:
        async with session.begin_nested():
            session.add(loop)
            await session.flush()
    except IntegrityError:
        winner = (
            await session.execute(
                select(AgentOpenLoop).where(AgentOpenLoop.user_id == user_id, AgentOpenLoop.source_key == source_key)
            )
        ).scalar_one_or_none()
        if winner is not None:
            winner.title = title
            winner.deadline_at = deadline_at
            winner.status = "OPEN"


@router.get("/campus-snapshot", summary="온디바이스 학사 요약 스냅샷 조회")
async def get_my_campus_snapshot(
    user_id: str = Depends(get_current_agent_user_id),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    snap = (
        await session.execute(select(AgentCampusSnapshot).where(AgentCampusSnapshot.user_id == user_id))
    ).scalar_one_or_none()
    return {"snapshot": snap.to_public_dict() if snap is not None else None}


@router.post("/campus-snapshot", summary="온디바이스 학사 요약 스냅샷 동기화 (비민감 요약 전용)")
async def sync_my_campus_snapshot(
    body: CampusSnapshotRequest,
    user_id: str = Depends(get_current_agent_user_id),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    import hashlib

    profile = await _ensure_profile(session, user_id)
    if not profile.campus_snapshot_opt_in:
        raise HTTPException(status_code=403, detail="학사 스냅샷 동기화에 먼저 동의해 주세요.")

    now = utcnow()
    snap = (
        await session.execute(select(AgentCampusSnapshot).where(AgentCampusSnapshot.user_id == user_id))
    ).scalar_one_or_none()
    if snap is None:
        snap = AgentCampusSnapshot(
            user_id=user_id,
            timetable_json=[],
            lms_tasks_json=[],
            library_loans_json=[],
        )
        session.add(snap)

    if body.timetable is not None:
        snap.timetable_json = [item.model_dump() for item in body.timetable[:60]]
        snap.timetable_synced_at = now

    if body.lmsTasks is not None:
        cleaned_tasks = [item.model_dump() for item in body.lmsTasks[:50]]
        snap.lms_tasks_json = cleaned_tasks
        snap.tasks_synced_at = now
        seen_lms_keys: set[str] = set()
        for t in cleaned_tasks:
            course = (t.get("courseName") or "").strip()
            title = (t.get("title") or "").strip()
            raw_key = (t.get("taskKey") or "").strip() or f"{course}:{title}"
            skey = "lms:" + hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:24]
            if skey in seen_lms_keys:
                continue
            seen_lms_keys.add(skey)
            label = (f"[과제] {course} - {title}" if course else f"[과제] {title}")[:200]
            await _upsert_snapshot_loop(
                session,
                user_id=user_id,
                source_key=skey,
                title=label,
                category="ACADEMIC",
                deadline_at=_parse_snapshot_dt(t.get("dueAt")),
                mark_done=bool(t.get("submitted")),
            )

    if body.libraryLoans is not None:
        cleaned_loans = [item.model_dump() for item in body.libraryLoans[:30]]
        snap.library_loans_json = cleaned_loans
        snap.tasks_synced_at = now
        seen_lib_keys: set[str] = set()
        for l in cleaned_loans:
            title = (l.get("title") or "").strip()
            raw_key = (l.get("loanKey") or "").strip() or title
            skey = "lib:" + hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:24]
            if skey in seen_lib_keys:
                continue
            seen_lib_keys.add(skey)
            await _upsert_snapshot_loop(
                session,
                user_id=user_id,
                source_key=skey,
                title=f"[도서 반납] {title}"[:200],
                category="GENERAL",
                deadline_at=_parse_snapshot_dt(l.get("dueDate")),
                mark_done=False,
            )

        prev_lib_loops = (
            await session.execute(
                select(AgentOpenLoop).where(
                    AgentOpenLoop.user_id == user_id,
                    AgentOpenLoop.source_key.startswith("lib:"),
                    AgentOpenLoop.status == "OPEN",
                )
            )
        ).scalars().all()
        for lp in prev_lib_loops:
            if lp.source_key not in seen_lib_keys:
                lp.status = "DONE"

    snap.updated_at = now
    await session.commit()
    await session.refresh(snap)
    return {"ok": True, "snapshot": snap.to_public_dict()}


@router.delete("/campus-snapshot", summary="온디바이스 학사 요약 스냅샷 삭제")
async def delete_my_campus_snapshot(
    user_id: str = Depends(get_current_agent_user_id),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    await _delete_campus_snapshot_and_loops(session, user_id)
    await session.commit()
    return {"ok": True}
