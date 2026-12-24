"""Stage 4 범용 능동 감시·루틴 엔진 스키마 확장: SERVER/DEVICE 실행 레인, 주기/요일/1회성/만료/브리핑 요약.

Revision ID: 0004_agent_watch_engine
Revises: 0003_proactive_upgrade
Create Date: 2026-12-25
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
from sqlalchemy import text

revision: str = "0004_agent_watch_engine"
down_revision: Union[str, None] = "0003_proactive_upgrade"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for stmt in (
        "ALTER TABLE agent_jobs ADD COLUMN IF NOT EXISTS execution_side VARCHAR(16) NOT NULL DEFAULT 'SERVER'",
        "ALTER TABLE agent_jobs ADD COLUMN IF NOT EXISTS interval_minutes INTEGER",
        "ALTER TABLE agent_jobs ADD COLUMN IF NOT EXISTS weekdays_json JSONB NOT NULL DEFAULT '[]'::jsonb",
        "ALTER TABLE agent_jobs ADD COLUMN IF NOT EXISTS one_shot BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE agent_jobs ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ",
        "ALTER TABLE agent_jobs ADD COLUMN IF NOT EXISTS last_digest_hash VARCHAR(64)",
        "ALTER TABLE agent_jobs ADD COLUMN IF NOT EXISTS last_summary VARCHAR(300)",
        "ALTER TABLE agent_jobs ADD COLUMN IF NOT EXISTS last_triggered_at TIMESTAMPTZ",
        "CREATE INDEX IF NOT EXISTS ix_agent_jobs_expires_at ON agent_jobs (expires_at)",
    ):
        bind.execute(text(stmt))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for stmt in (
        "DROP INDEX IF EXISTS ix_agent_jobs_expires_at",
        "ALTER TABLE agent_jobs DROP COLUMN IF EXISTS last_triggered_at",
        "ALTER TABLE agent_jobs DROP COLUMN IF EXISTS last_summary",
        "ALTER TABLE agent_jobs DROP COLUMN IF EXISTS last_digest_hash",
        "ALTER TABLE agent_jobs DROP COLUMN IF EXISTS expires_at",
        "ALTER TABLE agent_jobs DROP COLUMN IF EXISTS one_shot",
        "ALTER TABLE agent_jobs DROP COLUMN IF EXISTS weekdays_json",
        "ALTER TABLE agent_jobs DROP COLUMN IF EXISTS interval_minutes",
        "ALTER TABLE agent_jobs DROP COLUMN IF EXISTS execution_side",
    ):
        bind.execute(text(stmt))
