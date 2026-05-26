"""initial schema

Revision ID: 001_initial
Revises: None
Create Date: 2026-05-26
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision: str = "001_initial"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UUID_PK = dict(
    primary_key=True,
    server_default=sa.text("uuid_generate_v4()"),
)


def upgrade() -> None:
    op.execute('CREATE EXTENSION IF NOT EXISTS "uuid-ossp"')

    op.create_table(
        "skills",
        sa.Column("id", UUID(as_uuid=True), **_UUID_PK),
        sa.Column("skill_id", sa.String(255), unique=True, nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("description", sa.Text, nullable=False),
        sa.Column("trigger_phrases", JSONB, server_default="[]"),
        sa.Column("tags", JSONB, server_default="[]"),
        sa.Column("invocation_config", JSONB, nullable=False),
        sa.Column("input_schema", JSONB, nullable=False),
        sa.Column(
            "current_version", sa.String(50),
            nullable=False, server_default="1.0.0",
        ),
        sa.Column("description_hash", sa.String(64), nullable=True),
        sa.Column(
            "status", sa.String(50),
            nullable=False, server_default="active",
        ),
        sa.Column("created_at", sa.DateTime, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime, server_default=sa.text("now()")),
    )
    op.create_index("ix_skills_status", "skills", ["status"])

    op.create_table(
        "skill_versions",
        sa.Column("id", UUID(as_uuid=True), **_UUID_PK),
        sa.Column("skill_id", sa.String(255), nullable=False),
        sa.Column("version", sa.String(50), nullable=False),
        sa.Column("manifest", JSONB, nullable=False),
        sa.Column(
            "status", sa.String(50),
            nullable=False, server_default="staging",
        ),
        sa.Column("created_at", sa.DateTime, server_default=sa.text("now()")),
    )
    op.create_index(
        "ix_skill_versions_skill_version",
        "skill_versions",
        ["skill_id", "version"],
        unique=True,
    )

    op.create_table(
        "skill_update_audits",
        sa.Column("id", UUID(as_uuid=True), **_UUID_PK),
        sa.Column("skill_id", sa.String(255), nullable=False),
        sa.Column("operation_type", sa.String(50), nullable=False),
        sa.Column("from_version", sa.String(50), nullable=True),
        sa.Column("to_version", sa.String(50), nullable=False),
        sa.Column("operator", sa.String(255), nullable=True),
        sa.Column("change_reason", sa.Text, nullable=True),
        sa.Column(
            "vector_sync_status", sa.String(50),
            server_default="pending",
        ),
        sa.Column("retry_count", sa.Integer, server_default="0"),
        sa.Column("created_at", sa.DateTime, server_default=sa.text("now()")),
    )
    op.create_index(
        "ix_audits_vector_sync",
        "skill_update_audits",
        ["vector_sync_status"],
    )

    op.execute("""
        CREATE OR REPLACE FUNCTION notify_skills_changes()
        RETURNS TRIGGER AS $$
        BEGIN
            PERFORM pg_notify('skills_changes',
                json_build_object(
                    'skill_id', COALESCE(NEW.skill_id, OLD.skill_id),
                    'operation', TG_OP
                )::text
            );
            RETURN COALESCE(NEW, OLD);
        END;
        $$ LANGUAGE plpgsql;
    """)

    op.execute("""
        CREATE TRIGGER trg_skills_changes
        AFTER INSERT OR UPDATE OR DELETE ON skills
        FOR EACH ROW EXECUTE FUNCTION notify_skills_changes();
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_skills_changes ON skills")
    op.execute("DROP FUNCTION IF EXISTS notify_skills_changes()")
    op.drop_table("skill_update_audits")
    op.drop_table("skill_versions")
    op.drop_table("skills")
