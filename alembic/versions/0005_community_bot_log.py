"""커뮤니티 트랙 1 로그·쿨다운·임베딩 테이블 추가.

Revision ID: 0005_community_bot_log
Revises: 0004_agent_watch_engine
Create Date: 2026-12-27
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0005_community_bot_log"
down_revision: Union[str, None] = "0004_agent_watch_engine"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "community_bot_logs" in inspector.get_table_names():
        return
    op.create_table(
        "community_bot_logs",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("action_type", sa.String(length=16), nullable=False),
        sa.Column("persona_code", sa.String(length=40), nullable=False),
        sa.Column("seed_type", sa.String(length=32), nullable=True),
        sa.Column("seed_key", sa.String(length=160), nullable=True),
        sa.Column("target_post_id", sa.Integer(), nullable=True),
        sa.Column("created_post_id", sa.Integer(), nullable=True),
        sa.Column("title", sa.String(length=255), nullable=True),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("embedding_json", sa.JSON(), nullable=True),
        sa.Column("dry_run", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_community_bot_logs_action_type", "community_bot_logs", ["action_type"])
    op.create_index("ix_community_bot_logs_persona_code", "community_bot_logs", ["persona_code"])
    op.create_index("ix_community_bot_logs_seed_key", "community_bot_logs", ["seed_key"])
    op.create_index("ix_community_bot_logs_target_post_id", "community_bot_logs", ["target_post_id"])
    op.create_index("ix_community_bot_logs_created_at", "community_bot_logs", ["created_at"])


def downgrade() -> None:
    op.drop_table("community_bot_logs")
