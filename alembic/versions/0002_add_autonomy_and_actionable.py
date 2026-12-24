"""agent_profiles.autonomy_level 및 notice_structured_cache.actionable 멱등 추가.

Revision ID: 0002_add_autonomy_and_actionable
Revises: 0001_initial_schema
Create Date: 2026-12-24
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
from sqlalchemy import text

revision: str = "0002_add_autonomy_and_actionable"
down_revision: Union[str, None] = "0001_initial_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        bind.execute(
            text(
                "ALTER TABLE agent_profiles "
                "ADD COLUMN IF NOT EXISTS autonomy_level VARCHAR(24) NOT NULL DEFAULT 'confirm_all'"
            )
        )
        bind.execute(
            text(
                "ALTER TABLE notice_structured_cache "
                "ADD COLUMN IF NOT EXISTS actionable BOOLEAN NOT NULL DEFAULT FALSE"
            )
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        bind.execute(text("ALTER TABLE agent_profiles DROP COLUMN IF EXISTS autonomy_level"))
        bind.execute(text("ALTER TABLE notice_structured_cache DROP COLUMN IF EXISTS actionable"))
