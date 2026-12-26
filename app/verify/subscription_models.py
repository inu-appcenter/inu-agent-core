"""범용 변경 스트림 데이터 검증 구독 SQLAlchemy 모델."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import JSON, Boolean, DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class VerifySubscription(Base):
    """크롤러 변경 페이지를 주제 유사도로 필터링해 각 도메인 콜백으로 전달하는 범용 구독."""

    __tablename__ = "verify_subscriptions"

    subscription_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    domain: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    callback_url: Mapped[str] = mapped_column(String(1024), nullable=False)
    mode: Mapped[str] = mapped_column(String(20), nullable=False, default="BOTH")
    match_topic: Mapped[str] = mapped_column(String(500), nullable=False)
    item_schema_json: Mapped[Dict[str, Any]] = mapped_column(JSON, nullable=False)
    instructions: Mapped[str] = mapped_column(Text, nullable=False)
    max_jobs_per_day: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    topic_embedding: Mapped[Optional[List[float]]] = mapped_column(JSON, nullable=True)
    jobs_today: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    jobs_today_date: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )
