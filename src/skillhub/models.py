from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import Boolean, DateTime, Index, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    """返回 **naive** 的 UTC 时间。

    表里的时间列都是 ``DateTime``（不带时区），如果塞入带时区的 datetime，
    PostgreSQL 会按 ``timestamptz`` 处理并产生时区偏移。因此这里显式去掉
    tzinfo，语义与已废弃的 ``datetime.utcnow()`` 完全一致。
    """
    return datetime.now(UTC).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class Skill(Base):
    __tablename__ = "skills"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
    )
    skill_id: Mapped[str] = mapped_column(
        String(255), unique=True, nullable=False, index=True,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    trigger_phrases: Mapped[dict] = mapped_column(JSONB, default=list)
    tags: Mapped[dict] = mapped_column(JSONB, default=list)
    invocation_config: Mapped[dict] = mapped_column(JSONB, nullable=False)
    input_schema: Mapped[dict] = mapped_column(JSONB, nullable=False)
    current_version: Mapped[str] = mapped_column(
        String(50), nullable=False, default="1.0.0",
    )
    description_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(
        String(50), nullable=False, default="active",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow,
    )

    __table_args__ = (
        Index("ix_skills_status", "status"),
    )


class SkillVersion(Base):
    __tablename__ = "skill_versions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
    )
    skill_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    version: Mapped[str] = mapped_column(String(50), nullable=False)
    manifest: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(
        String(50), nullable=False, default="staging",
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    __table_args__ = (
        Index("ix_skill_versions_skill_version", "skill_id", "version", unique=True),
    )


class SkillUpdateAudit(Base):
    __tablename__ = "skill_update_audits"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
    )
    skill_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    operation_type: Mapped[str] = mapped_column(String(50), nullable=False)
    from_version: Mapped[str | None] = mapped_column(String(50), nullable=True)
    to_version: Mapped[str] = mapped_column(String(50), nullable=False)
    operator: Mapped[str | None] = mapped_column(String(255), nullable=True)
    change_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    vector_sync_status: Mapped[str] = mapped_column(
        String(50), default="pending",
    )
    retry_count: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    __table_args__ = (
        Index("ix_audits_vector_sync", "vector_sync_status"),
    )


class SkillFeedback(Base):
    """技能执行反馈（闭环数据）。

    每条记录代表一次技能执行结果，用于计算成功率并对检索结果做正向加权。
    """

    __tablename__ = "skill_feedback"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
    )
    skill_id: Mapped[str] = mapped_column(
        String(255), nullable=False, index=True,
    )
    request_id: Mapped[str | None] = mapped_column(
        String(255), nullable=True, index=True,
    )
    chosen_skill_id: Mapped[str | None] = mapped_column(
        String(255), nullable=True,
    )
    execution_success: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True,
    )
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow,
    )

    __table_args__ = (
        Index("ix_skill_feedback_skill_created", "skill_id", "created_at"),
    )
