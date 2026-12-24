"""선톡 고도화(Stage 1~3) 스키마 확장: 다중 일정·벡터 임베딩·예약 발송·온디바이스 스냅샷.

Revision ID: 0003_proactive_upgrade
Revises: 0002_add_autonomy_and_actionable
Create Date: 2026-12-25
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
from sqlalchemy import text

revision: str = "0003_proactive_upgrade"
down_revision: Union[str, None] = "0002_add_autonomy_and_actionable"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for stmt in (
        "ALTER TABLE agent_profiles ADD COLUMN IF NOT EXISTS campus_snapshot_opt_in BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE agent_messages ADD COLUMN IF NOT EXISTS delivery_status VARCHAR(16) NOT NULL DEFAULT 'DELIVERED'",
        "ALTER TABLE agent_messages ADD COLUMN IF NOT EXISTS scheduled_for TIMESTAMPTZ",
        "ALTER TABLE agent_memories ADD COLUMN IF NOT EXISTS source VARCHAR(16) NOT NULL DEFAULT 'MANUAL'",
        "ALTER TABLE agent_memories ADD COLUMN IF NOT EXISTS memory_type VARCHAR(20) NOT NULL DEFAULT 'FACT'",
        "ALTER TABLE agent_memories ADD COLUMN IF NOT EXISTS embedding HALFVEC(1024)",
        "ALTER TABLE notice_structured_cache ADD COLUMN IF NOT EXISTS events_json JSONB NOT NULL DEFAULT '[]'::jsonb",
        "ALTER TABLE notice_structured_cache ADD COLUMN IF NOT EXISTS eligibility_json JSONB NOT NULL DEFAULT '{}'::jsonb",
        "ALTER TABLE notice_structured_cache ADD COLUMN IF NOT EXISTS apply_url VARCHAR(600) NOT NULL DEFAULT ''",
        "ALTER TABLE notice_structured_cache ADD COLUMN IF NOT EXISTS content_hash VARCHAR(64) NOT NULL DEFAULT ''",
        "ALTER TABLE notice_structured_cache ADD COLUMN IF NOT EXISTS is_result_notice BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE notice_structured_cache ADD COLUMN IF NOT EXISTS embedding HALFVEC(1024)",
        """
        CREATE TABLE IF NOT EXISTS agent_campus_snapshots (
            user_id VARCHAR(36) PRIMARY KEY REFERENCES agent_users(id) ON DELETE CASCADE,
            timetable_json JSONB NOT NULL DEFAULT '[]'::jsonb,
            lms_tasks_json JSONB NOT NULL DEFAULT '[]'::jsonb,
            library_loans_json JSONB NOT NULL DEFAULT '[]'::jsonb,
            timetable_synced_at TIMESTAMPTZ,
            tasks_synced_at TIMESTAMPTZ,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        "CREATE INDEX IF NOT EXISTS ix_agent_messages_delivery_status ON agent_messages (delivery_status)",
        "CREATE INDEX IF NOT EXISTS ix_agent_messages_scheduled_for ON agent_messages (scheduled_for)",
        "CREATE INDEX IF NOT EXISTS idx_notice_cache_embedding_hnsw ON notice_structured_cache USING hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 64)",
        "CREATE INDEX IF NOT EXISTS idx_agent_memories_embedding_hnsw ON agent_memories USING hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 64)",
    ):
        bind.execute(text(stmt))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for stmt in (
        "DROP INDEX IF EXISTS idx_agent_memories_embedding_hnsw",
        "DROP INDEX IF EXISTS idx_notice_cache_embedding_hnsw",
        "DROP INDEX IF EXISTS ix_agent_messages_scheduled_for",
        "DROP INDEX IF EXISTS ix_agent_messages_delivery_status",
        "DROP TABLE IF EXISTS agent_campus_snapshots",
        "ALTER TABLE notice_structured_cache DROP COLUMN IF EXISTS embedding",
        "ALTER TABLE notice_structured_cache DROP COLUMN IF EXISTS is_result_notice",
        "ALTER TABLE notice_structured_cache DROP COLUMN IF EXISTS content_hash",
        "ALTER TABLE notice_structured_cache DROP COLUMN IF EXISTS apply_url",
        "ALTER TABLE notice_structured_cache DROP COLUMN IF EXISTS eligibility_json",
        "ALTER TABLE notice_structured_cache DROP COLUMN IF EXISTS events_json",
        "ALTER TABLE agent_memories DROP COLUMN IF EXISTS embedding",
        "ALTER TABLE agent_memories DROP COLUMN IF EXISTS memory_type",
        "ALTER TABLE agent_memories DROP COLUMN IF EXISTS source",
        "ALTER TABLE agent_messages DROP COLUMN IF EXISTS scheduled_for",
        "ALTER TABLE agent_messages DROP COLUMN IF EXISTS delivery_status",
        "ALTER TABLE agent_profiles DROP COLUMN IF EXISTS campus_snapshot_opt_in",
    ):
        bind.execute(text(stmt))
