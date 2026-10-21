"""add skill feedback table

Revision ID: 002_skill_feedback
Revises: 001_initial
Create Date: 2026-05-27
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision: str = "002_skill_feedback"
down_revision: str | None = "001_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UUID_PK = dict(
    primary_key=True,
    server_default=sa.text("uuid_generate_v4()"),
)


def upgrade() -> None:
    op.create_table(
        "skill_feedback",
        sa.Column("id", UUID(as_uuid=True), **_UUID_PK),
        sa.Column("skill_id", sa.String(255), nullable=False),
        sa.Column("request_id", sa.String(255), nullable=True),
        sa.Column("chosen_skill_id", sa.String(255), nullable=True),
        sa.Column(
            "execution_success", sa.Boolean,
            nullable=False, server_default=sa.text("true"),
        ),
        sa.Column("comment", sa.Text, nullable=True),
        sa.Column("created_at", sa.DateTime, server_default=sa.text("now()")),
    )
    op.create_index(
        "ix_skill_feedback_skill_id", "skill_feedback", ["skill_id"],
    )
    op.create_index(
        "ix_skill_feedback_request_id", "skill_feedback", ["request_id"],
    )
    op.create_index(
        "ix_skill_feedback_skill_created",
        "skill_feedback", ["skill_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_skill_feedback_skill_created", table_name="skill_feedback")
    op.drop_index("ix_skill_feedback_request_id", table_name="skill_feedback")
    op.drop_index("ix_skill_feedback_skill_id", table_name="skill_feedback")
    op.drop_table("skill_feedback")
