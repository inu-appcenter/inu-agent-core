"""에이전트 자체 유저 · 계정 연결 · 프로필 · 영속 대화 스레드 · 장기 기억 · 채널 · 발송 로그."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from uuid import uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.db.crawl_models import HalfVecType


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_uuid() -> str:
    return str(uuid4())


class AgentUser(Base):
    """inu-agent-core가 소유하는 에이전트 자체 유저. 원문 학번·실명·비밀번호는 저장하지 않는다."""

    __tablename__ = "agent_users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    # HMAC-SHA256(AGENT_IDENTITY_PEPPER, student_id). 서로 다른 클라이언트(INTIP·UNIDORM)를 같은 학생으로 묶을 때만 사용.
    identity_hash: Mapped[Optional[str]] = mapped_column(String(64), unique=True, index=True, nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="ACTIVE")  # ACTIVE | DELETED
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)

    identities: Mapped[List["AgentUserIdentity"]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )
    profile: Mapped[Optional["AgentProfile"]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True, uselist=False
    )
    messages: Mapped[List["AgentMessage"]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )
    memories: Mapped[List["AgentMemory"]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )
    channels: Mapped[List["AgentDeliveryChannel"]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )
    delivery_logs: Mapped[List["AgentDeliveryLog"]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )
    refresh_tokens: Mapped[List["AgentRefreshToken"]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )
    device_tokens: Mapped[List["AgentDeviceToken"]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )
    jobs: Mapped[List["AgentJob"]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )
    open_loops: Mapped[List["AgentOpenLoop"]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )
    campus_snapshot: Mapped[Optional["AgentCampusSnapshot"]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True, uselist=False
    )


class AgentUserIdentity(Base):
    """외부 인증 수단(INTIP, UNIDORM, GOOGLE_INU 등)과 AgentUser의 1:N 매핑."""

    __tablename__ = "agent_user_identities"
    __table_args__ = (
        UniqueConstraint("provider", "external_subject", name="uq_agent_identity_provider_subject"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("agent_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)  # INTIP | UNIDORM | GOOGLE_INU
    external_subject: Mapped[str] = mapped_column(String(128), nullable=False)
    linked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    user: Mapped["AgentUser"] = relationship(back_populates="identities")


class AgentProfile(Base):
    """유저별 개인화 설정 및 Opt-in 동의 상태."""

    __tablename__ = "agent_profiles"

    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("agent_users.id", ondelete="CASCADE"), primary_key=True
    )
    proactive_opt_in: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    briefing_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    briefing_time: Mapped[str] = mapped_column(String(5), nullable=False, default="08:00")
    quiet_hours_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    quiet_start: Mapped[str] = mapped_column(String(5), nullable=False, default="22:00")
    quiet_end: Mapped[str] = mapped_column(String(5), nullable=False, default="07:30")
    max_daily_proactive: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    autonomy_level: Mapped[str] = mapped_column(String(24), nullable=False, default="confirm_all")  # confirm_all | auto_safe
    campus_snapshot_opt_in: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    department: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    admission_year: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    interest_tags: Mapped[List[str]] = mapped_column(JSON, nullable=False, default=list)
    muted_topics: Mapped[List[str]] = mapped_column(JSON, nullable=False, default=list)
    consented_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)

    user: Mapped["AgentUser"] = relationship(back_populates="profile")

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "userId": self.user_id,
            "proactiveOptIn": bool(self.proactive_opt_in),
            "briefingEnabled": bool(self.briefing_enabled),
            "briefingTime": self.briefing_time,
            "quietHoursEnabled": bool(self.quiet_hours_enabled),
            "quietStart": self.quiet_start,
            "quietEnd": self.quiet_end,
            "maxDailyProactive": int(self.max_daily_proactive),
            "autonomyLevel": self.autonomy_level or "confirm_all",
            "campusSnapshotOptIn": bool(self.campus_snapshot_opt_in),
            "department": self.department,
            "admissionYear": self.admission_year,
            "interestTags": list(self.interest_tags or []),
            "mutedTopics": list(self.muted_topics or []),
            "consentedAt": self.consented_at.isoformat() if self.consented_at else None,
            "updatedAt": self.updated_at.isoformat() if self.updated_at else None,
        }


class AgentMessage(Base):
    """유저별 단일 연속 대화 타임라인 (일반 대화 + 선톡)."""

    __tablename__ = "agent_messages"
    __table_args__ = (
        Index("ix_agent_messages_user_id_id", "user_id", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("agent_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False)  # USER | ASSISTANT | PROACTIVE
    source_type: Mapped[str] = mapped_column(String(32), nullable=False, default="CHAT")  # CHAT | MORNING_BRIEF | NOTICE_ALERT | RECIPE
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    cards_json: Mapped[Optional[List[Dict[str, Any]]]] = mapped_column(JSON, nullable=True)
    actions_json: Mapped[Optional[List[Dict[str, Any]]]] = mapped_column(JSON, nullable=True)
    feedback: Mapped[str] = mapped_column(String(20), nullable=False, default="NONE")  # NONE | HELPFUL | DISMISSED | MUTE_TOPIC
    read_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    delivery_status: Mapped[str] = mapped_column(String(16), nullable=False, default="DELIVERED", index=True)  # SCHEDULED | DELIVERED | CANCELLED
    scheduled_for: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, index=True)

    user: Mapped["AgentUser"] = relationship(back_populates="messages")

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "role": self.role,
            "sourceType": self.source_type,
            "content": self.content,
            "cards": self.cards_json if self.cards_json is not None else [],
            "actions": self.actions_json if self.actions_json is not None else [],
            "feedback": self.feedback,
            "readAt": self.read_at.isoformat() if self.read_at else None,
            "deliveryStatus": self.delivery_status or "DELIVERED",
            "scheduledFor": self.scheduled_for.isoformat() if self.scheduled_for else None,
            "createdAt": self.created_at.isoformat() if self.created_at else None,
        }


class AgentMemory(Base):
    """에이전트가 기억하는 짧은 장기 사실(Fact) 단위 메모리. 사용자가 직접 조회·삭제 가능."""

    __tablename__ = "agent_memories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("agent_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    fact_text: Mapped[str] = mapped_column(String(200), nullable=False)
    category: Mapped[str] = mapped_column(String(40), nullable=False, default="general")
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="MANUAL")  # MANUAL | AUTO_CHAT | AUTO_SEARCH
    memory_type: Mapped[str] = mapped_column(String(20), nullable=False, default="FACT")  # FACT | OPEN_INTENT | PREFERENCE
    embedding: Mapped[Optional[List[float]]] = mapped_column(HalfVecType(1024), nullable=True)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    user: Mapped["AgentUser"] = relationship(back_populates="memories")

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "factText": self.fact_text,
            "category": self.category,
            "source": self.source or "MANUAL",
            "memoryType": self.memory_type or "FACT",
            "expiresAt": self.expires_at.isoformat() if self.expires_at else None,
            "createdAt": self.created_at.isoformat() if self.created_at else None,
        }


class AgentDeliveryChannel(Base):
    """선톡 알림 전달 채널 어댑터 매핑 (INTIP_PUSH, UNIDORM_PUSH, WEB_PUSH 등)."""

    __tablename__ = "agent_delivery_channels"
    __table_args__ = (
        UniqueConstraint("user_id", "channel_type", name="uq_agent_channel_user_type"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("agent_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    channel_type: Mapped[str] = mapped_column(String(32), nullable=False)  # INTIP_PUSH | UNIDORM_PUSH | WEB_PUSH
    external_target_id: Mapped[str] = mapped_column(String(128), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)

    user: Mapped["AgentUser"] = relationship(back_populates="channels")


class AgentDeliveryLog(Base):
    """Quiet Nudge 중복 방지 및 일일 발송 상한 집계용 로그."""

    __tablename__ = "agent_delivery_logs"
    __table_args__ = (
        UniqueConstraint("user_id", "event_key", name="uq_agent_delivery_user_event"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("agent_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    event_key: Mapped[str] = mapped_column(String(128), nullable=False)
    channel_type: Mapped[str] = mapped_column(String(32), nullable=False)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, index=True)

    user: Mapped["AgentUser"] = relationship(back_populates="delivery_logs")


class NoticeStructuredCache(Base):
    """공지 1건당 LLM 1회 구조화 추출 결과 캐시 (전교생 팬아웃 시 GPU 부하 통제용)."""

    __tablename__ = "notice_structured_cache"

    notice_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    source: Mapped[str] = mapped_column(String(40), nullable=False, default="inu_main")
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    url: Mapped[str] = mapped_column(String(600), nullable=False, default="")
    category: Mapped[str] = mapped_column(String(32), nullable=False, default="GENERAL", index=True)
    target_departments: Mapped[List[str]] = mapped_column(JSON, nullable=False, default=list)
    target_grades: Mapped[List[int]] = mapped_column(JSON, nullable=False, default=list)
    deadline_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    required_docs: Mapped[List[str]] = mapped_column(JSON, nullable=False, default=list)
    events_json: Mapped[List[Dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    eligibility_json: Mapped[Dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    apply_url: Mapped[str] = mapped_column(String(600), nullable=False, default="")
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    is_result_notice: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    embedding: Mapped[Optional[List[float]]] = mapped_column(HalfVecType(1024), nullable=True)
    urgency: Mapped[str] = mapped_column(String(16), nullable=False, default="MEDIUM", index=True)
    actionable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    extracted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "noticeKey": self.notice_key,
            "source": self.source,
            "title": self.title,
            "url": self.url,
            "category": self.category,
            "targetDepartments": list(self.target_departments or []),
            "targetGrades": list(self.target_grades or []),
            "deadlineAt": self.deadline_at.isoformat() if self.deadline_at else None,
            "requiredDocs": list(self.required_docs or []),
            "events": list(self.events_json or []),
            "eligibility": dict(self.eligibility_json or {}),
            "applyUrl": self.apply_url or "",
            "isResultNotice": bool(self.is_result_notice),
            "urgency": self.urgency,
            "actionable": bool(self.actionable),
            "summary": self.summary,
            "extractedAt": self.extracted_at.isoformat() if self.extracted_at else None,
        }


class AgentRefreshToken(Base):
    """단독 앱 영속 세션용 Refresh Token 해시 저장소 (원문 절대 미저장, Rotation & Replay Defense)."""

    __tablename__ = "agent_refresh_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("agent_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    device_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    user: Mapped["AgentUser"] = relationship(back_populates="refresh_tokens")


class AgentDeviceToken(Base):
    """단독 앱 직접 FCM 푸시 발송용 기기 토큰 저장소."""

    __tablename__ = "agent_device_tokens"
    __table_args__ = (
        UniqueConstraint("user_id", "device_id", name="uq_agent_device_user_device"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("agent_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    device_id: Mapped[str] = mapped_column(String(64), nullable=False)
    platform: Mapped[str] = mapped_column(String(16), nullable=False)  # ios | android
    fcm_token: Mapped[str] = mapped_column(String(512), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)

    user: Mapped["AgentUser"] = relationship(back_populates="device_tokens")


class AgentJob(Base):
    """inu-agent-core가 직접 소유·실행하는 예약 작업 (INTIP AgentReminder 의존 제거)."""

    __tablename__ = "agent_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("agent_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    goal: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    recipe_json: Mapped[Dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    target_time: Mapped[str] = mapped_column(String(5), nullable=False, default="08:00")  # HH:MM (KST)
    repeat_type: Mapped[str] = mapped_column(String(20), nullable=False, default="EVERYDAY")  # EVERYDAY | WEEKDAYS | WEEKLY | INTERVAL | ONCE
    execution_side: Mapped[str] = mapped_column(String(16), nullable=False, default="SERVER")  # SERVER | DEVICE
    interval_minutes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    weekdays_json: Mapped[List[int]] = mapped_column(JSON, nullable=False, default=list)  # 0=월..6=일
    one_shot: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    last_digest_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    last_summary: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    last_triggered_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    last_status: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)  # SENT | EMPTY | ERROR | STOPPED | COMPLETED | EXPIRED
    last_run_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    user: Mapped["AgentUser"] = relationship(back_populates="jobs")

    def to_public_dict(self) -> Dict[str, Any]:
        repeat_desc = {
            "EVERYDAY": "매일",
            "WEEKDAYS": "평일",
            "WEEKLY": "매주",
            "INTERVAL": "주기 감시",
            "ONCE": "한 번",
        }.get(self.repeat_type, self.repeat_type)
        recipe = self.recipe_json if isinstance(self.recipe_json, dict) else {}
        return {
            "id": self.id,
            "title": self.title,
            "goal": self.goal or recipe.get("goal") or self.title,
            "targetTime": self.target_time,
            "repeatType": self.repeat_type,
            "repeatTypeDesc": repeat_desc,
            "executionSide": self.execution_side or "SERVER",
            "intervalMinutes": self.interval_minutes,
            "weekdays": list(self.weekdays_json or []),
            "oneShot": bool(self.one_shot),
            "expiresAt": self.expires_at.isoformat() if self.expires_at else None,
            "lastSummary": self.last_summary,
            "lastTriggeredAt": self.last_triggered_at.isoformat() if self.last_triggered_at else None,
            "schedulesJson": None,
            "enabled": bool(self.enabled),
            "lastStatus": self.last_status,
            "lastRunAt": self.last_run_at.isoformat() if self.last_run_at else None,
            "condition": (recipe.get("condition") or {}).get("type") if isinstance(recipe.get("condition"), dict) else None,
        }


class AgentOpenLoop(Base):
    """마감일 있는 공지·할일을 해결될 때까지 D-day로 추적하는 Open-Loop 모델."""

    __tablename__ = "agent_open_loops"
    __table_args__ = (
        UniqueConstraint("user_id", "source_key", name="uq_agent_open_loop_user_source"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("agent_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source_key: Mapped[str] = mapped_column(String(128), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False, default="GENERAL")
    deadline_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    source_url: Mapped[Optional[str]] = mapped_column(String(600), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="OPEN", index=True)  # OPEN | DONE | DISMISSED
    last_reminded_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    user: Mapped["AgentUser"] = relationship(back_populates="open_loops")

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "sourceKey": self.source_key,
            "title": self.title,
            "category": self.category,
            "deadlineAt": self.deadline_at.isoformat() if self.deadline_at else None,
            "sourceUrl": self.source_url,
            "status": self.status,
            "lastRemindedAt": self.last_reminded_at.isoformat() if self.last_reminded_at else None,
            "createdAt": self.created_at.isoformat() if self.created_at else None,
        }


class AgentCampusSnapshot(Base):
    """단독 앱 온디바이스에서 동기화한 비민감 학사 요약 스냅샷 (비밀번호·학번·성적 미저장)."""

    __tablename__ = "agent_campus_snapshots"

    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("agent_users.id", ondelete="CASCADE"), primary_key=True
    )
    timetable_json: Mapped[List[Dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    lms_tasks_json: Mapped[List[Dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    library_loans_json: Mapped[List[Dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    timetable_synced_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    tasks_synced_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)

    user: Mapped["AgentUser"] = relationship(back_populates="campus_snapshot")

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "timetable": list(self.timetable_json or []),
            "lmsTasks": list(self.lms_tasks_json or []),
            "libraryLoans": list(self.library_loans_json or []),
            "timetableSyncedAt": self.timetable_synced_at.isoformat() if self.timetable_synced_at else None,
            "tasksSyncedAt": self.tasks_synced_at.isoformat() if self.tasks_synced_at else None,
            "updatedAt": self.updated_at.isoformat() if self.updated_at else None,
        }


class CommunityBotLog(Base):
    """커뮤니티 트랙 1(익명 학생 페르소나) 발행·댓글 이력 및 쿨다운/임베딩 저장소."""

    __tablename__ = "community_bot_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    action_type: Mapped[str] = mapped_column(String(16), nullable=False, index=True)  # post | reply | re_reply
    persona_code: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    seed_type: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    seed_key: Mapped[Optional[str]] = mapped_column(String(160), nullable=True, index=True)
    target_post_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    created_post_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    title: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    embedding_json: Mapped[Optional[List[float]]] = mapped_column(JSON, nullable=True)
    dry_run: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, index=True)


