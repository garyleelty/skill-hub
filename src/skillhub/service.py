from __future__ import annotations

import hashlib
import logging
import uuid
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from skillhub.config import get_settings
from skillhub.metrics import UPDATE_TOTAL
from skillhub.models import (
    Skill,
    SkillFeedback,
    SkillUpdateAudit,
    SkillVersion,
    utcnow,
)
from skillhub.schemas import (
    FeedbackSummary,
    RollbackResponse,
    SkillManifest,
    SkillRegisterResponse,
    SkillStats,
)

logger = logging.getLogger(__name__)


def _row_value(row: Any, index: int, name: str, default: Any = None) -> Any:
    """从查询结果行中安全取值。

    兼容三种形态：SQLAlchemy ``Row``（支持 ``_mapping`` / 下标）、
    纯序列（测试替身）以及普通对象（属性访问）。
    """
    if row is None:
        return default
    mapping = getattr(row, "_mapping", None)
    if mapping is not None:
        try:
            if name in mapping:
                return mapping[name]
        except TypeError:
            pass
    try:
        return row[index]
    except (TypeError, IndexError, KeyError):
        pass
    return getattr(row, name, default)


def _compute_description_hash(manifest: SkillManifest) -> str:
    raw = f"{manifest.name}:{manifest.description}:{','.join(sorted(manifest.tags))}"
    return hashlib.sha256(raw.encode()).hexdigest()


def _increment_version(current: str) -> str:
    """内部版本号递增，默认 patch"""
    return increment_version(current, "patch")


def increment_version(current: str, part: str = "patch") -> str:
    """语义化版本号递增

    Args:
        current: 当前版本号 (如 "1.0.0")
        part: 要递增的部分 (patch/minor/major)

    Returns:
        递增后的版本号
    """
    parts = current.split(".")
    if len(parts) != 3:
        return "1.0.1"

    try:
        major, minor, patch = int(parts[0]), int(parts[1]), int(parts[2])
    except ValueError:
        return "1.0.1"

    if part == "major":
        return f"{major + 1}.0.0"
    elif part == "minor":
        return f"{major}.{minor + 1}.0"
    else:  # patch
        return f"{major}.{minor}.{patch + 1}"


class SkillService:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def register_or_update(
        self,
        skill_id: str,
        manifest: SkillManifest,
        change_reason: str | None = None,
        force_update: bool = False,
        operator: str | None = None,
    ) -> SkillRegisterResponse:
        stmt = select(Skill).where(Skill.skill_id == skill_id)
        result = await self.session.execute(stmt)
        existing = result.scalar_one_or_none()

        new_hash = _compute_description_hash(manifest)
        manifest_dict = manifest.model_dump()

        if existing is None:
            skill = Skill(
                skill_id=skill_id,
                name=manifest.name,
                description=manifest.description,
                trigger_phrases=manifest.trigger_phrases,
                tags=manifest.tags,
                invocation_config=manifest.invocation.model_dump(),
                input_schema=manifest.input_schema,
                current_version="1.0.0",
                description_hash=new_hash,
                status="active",
            )
            self.session.add(skill)

            version = SkillVersion(
                skill_id=skill_id,
                version="1.0.0",
                manifest=manifest_dict,
                status="active",
            )
            self.session.add(version)

            audit = SkillUpdateAudit(
                skill_id=skill_id,
                operation_type="create",
                from_version=None,
                to_version="1.0.0",
                operator=operator,
                change_reason=change_reason,
                vector_sync_status="pending",
            )
            self.session.add(audit)

            await self.session.flush()

            UPDATE_TOTAL.labels(status="success").inc()
            return SkillRegisterResponse(
                skill_id=skill_id,
                from_version=None,
                to_version="1.0.0",
                status="success",
            )

        if not force_update and existing.description_hash == new_hash:
            UPDATE_TOTAL.labels(status="skipped").inc()
            return SkillRegisterResponse(
                skill_id=skill_id,
                from_version=existing.current_version,
                to_version=existing.current_version,
                status="skipped_no_change",
            )

        from_version = existing.current_version
        to_version = _increment_version(from_version)

        existing.name = manifest.name
        existing.description = manifest.description
        existing.trigger_phrases = manifest.trigger_phrases
        existing.tags = manifest.tags
        existing.invocation_config = manifest.invocation.model_dump()
        existing.input_schema = manifest.input_schema
        existing.current_version = to_version
        existing.description_hash = new_hash
        existing.updated_at = utcnow()

        version = SkillVersion(
            skill_id=skill_id,
            version=to_version,
            manifest=manifest_dict,
            status="active",
        )
        self.session.add(version)

        audit = SkillUpdateAudit(
            skill_id=skill_id,
            operation_type="update",
            from_version=from_version,
            to_version=to_version,
            operator=operator,
            change_reason=change_reason,
            vector_sync_status="pending",
        )
        self.session.add(audit)

        await self.session.flush()

        UPDATE_TOTAL.labels(status="success").inc()
        return SkillRegisterResponse(
            skill_id=skill_id,
            from_version=from_version,
            to_version=to_version,
            status="success",
        )

    async def rollback(
        self,
        skill_id: str,
        target_version: str,
        operator: str | None = None,
    ) -> RollbackResponse:
        stmt = select(Skill).where(Skill.skill_id == skill_id)
        result = await self.session.execute(stmt)
        skill = result.scalar_one_or_none()
        if skill is None:
            raise ValueError(f"Skill '{skill_id}' not found")

        version_stmt = select(SkillVersion).where(
            SkillVersion.skill_id == skill_id,
            SkillVersion.version == target_version,
        )
        version_result = await self.session.execute(version_stmt)
        version = version_result.scalar_one_or_none()
        if version is None:
            raise ValueError(f"Version '{target_version}' not found for skill '{skill_id}'")

        from_version = skill.current_version
        manifest = version.manifest

        skill.name = manifest.get("name", skill.name)
        skill.description = manifest.get("description", skill.description)
        skill.trigger_phrases = manifest.get("trigger_phrases", skill.trigger_phrases)
        skill.tags = manifest.get("tags", skill.tags)
        skill.invocation_config = manifest.get("invocation", skill.invocation_config)
        skill.input_schema = manifest.get("input_schema", skill.input_schema)
        skill.current_version = target_version
        skill.updated_at = utcnow()

        audit = SkillUpdateAudit(
            skill_id=skill_id,
            operation_type="rollback",
            from_version=from_version,
            to_version=target_version,
            operator=operator,
            vector_sync_status="pending",
        )
        self.session.add(audit)

        await self.session.flush()

        UPDATE_TOTAL.labels(status="success").inc()
        return RollbackResponse(
            skill_id=skill_id,
            from_version=from_version,
            to_version=target_version,
            status="success",
        )

    async def get_skill(
        self,
        skill_id: str,
        include_deprecated: bool = True,
    ) -> Skill | None:
        """按业务 ID 获取技能。

        ``include_deprecated`` 默认为 ``True``：已废弃的技能仍然需要能够按 ID
        访问（例如查看历史版本、审计或反馈），只是不会再被检索命中。
        """
        stmt = select(Skill).where(Skill.skill_id == skill_id)
        if not include_deprecated:
            stmt = stmt.where(Skill.status == "active")
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_skills(
        self,
        status: str | None = None,
        tag: str | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> list[Skill]:
        stmt = select(Skill)
        if status:
            stmt = stmt.where(Skill.status == status)
        if tag:
            stmt = stmt.where(Skill.tags.contains([tag]))
        stmt = stmt.offset(offset).limit(limit)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def count_skills(
        self,
        status: str | None = None,
        tag: str | None = None,
    ) -> int:
        """统计满足过滤条件的技能总数（不受分页影响）。"""
        stmt = select(func.count(Skill.id))
        if status:
            stmt = stmt.where(Skill.status == status)
        if tag:
            stmt = stmt.where(Skill.tags.contains([tag]))
        result = await self.session.execute(stmt)
        value = result.scalar_one_or_none()
        return int(value) if value is not None else 0

    async def list_versions(self, skill_id: str, limit: int = 50) -> list[SkillVersion]:
        """列出技能的版本历史（按创建时间倒序）。"""
        stmt = (
            select(SkillVersion)
            .where(SkillVersion.skill_id == skill_id)
            .order_by(SkillVersion.created_at.desc(), SkillVersion.version.desc())
            .limit(limit)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def list_audits(
        self,
        skill_id: str,
        limit: int = 50,
    ) -> list[SkillUpdateAudit]:
        """列出技能的更新审计（按创建时间倒序）。"""
        stmt = (
            select(SkillUpdateAudit)
            .where(SkillUpdateAudit.skill_id == skill_id)
            .order_by(SkillUpdateAudit.created_at.desc())
            .limit(limit)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def record_feedback(
        self,
        skill_id: str,
        request_id: str,
        chosen_skill_id: str | None = None,
        execution_success: bool = True,
        comment: str | None = None,
    ) -> SkillFeedback:
        """记录一条技能执行反馈。"""
        feedback = SkillFeedback(
            id=uuid.uuid4(),
            skill_id=skill_id,
            request_id=request_id,
            chosen_skill_id=chosen_skill_id,
            execution_success=execution_success,
            comment=comment,
            created_at=utcnow(),
        )
        self.session.add(feedback)
        await self.session.flush()
        return feedback

    async def get_feedback_summary(self, skill_id: str) -> FeedbackSummary:
        """聚合某个技能的历史反馈（总数 / 成功数 / 成功率）。"""
        stmt = select(
            func.count(SkillFeedback.id),
            func.sum(case((SkillFeedback.execution_success.is_(True), 1), else_=0)),
        ).where(SkillFeedback.skill_id == skill_id)
        result = await self.session.execute(stmt)
        row = result.one_or_none()
        total = int(_row_value(row, 0, "total", 0) or 0)
        success_count = int(_row_value(row, 1, "success_count", 0) or 0)
        success_rate = success_count / total if total else 0.0
        return FeedbackSummary(
            skill_id=skill_id,
            total=total,
            success_count=success_count,
            success_rate=success_rate,
        )

    async def get_stats(self) -> SkillStats:
        """全局统计：技能 / 版本 / 审计 / 反馈。"""
        stmt = select(Skill.status, func.count(Skill.id)).group_by(Skill.status)
        result = await self.session.execute(stmt)
        total_skills = 0
        active_skills = 0
        deprecated_skills = 0
        for row in result.all():
            status = _row_value(row, 0, "status")
            count = int(_row_value(row, 1, "count", 0) or 0)
            total_skills += count
            if status == "active":
                active_skills += count
            elif status == "deprecated":
                deprecated_skills += count

        total_versions = await self._count(SkillVersion)
        total_audits = await self._count(SkillUpdateAudit)
        total_feedback = await self._count(SkillFeedback)

        success_count = 0
        stmt = select(
            SkillFeedback.execution_success,
            func.count(SkillFeedback.id),
        ).group_by(SkillFeedback.execution_success)
        result = await self.session.execute(stmt)
        for row in result.all():
            if _row_value(row, 0, "execution_success"):
                success_count += int(_row_value(row, 1, "count", 0) or 0)

        return SkillStats(
            total_skills=total_skills,
            active_skills=active_skills,
            deprecated_skills=deprecated_skills,
            total_versions=total_versions,
            total_audits=total_audits,
            total_feedback=total_feedback,
            feedback_success_rate=(
                success_count / total_feedback if total_feedback else 0.0
            ),
        )

    async def _count(self, model) -> int:
        """统计某个表的行数。"""
        stmt = select(func.count(model.id))
        result = await self.session.execute(stmt)
        value = result.scalar_one_or_none()
        return int(value) if value is not None else 0

    async def deprecate_skill(self, skill_id: str) -> bool:
        stmt = select(Skill).where(Skill.skill_id == skill_id)
        result = await self.session.execute(stmt)
        skill = result.scalar_one_or_none()
        if skill is None:
            return False
        skill.status = "deprecated"
        skill.updated_at = utcnow()
        await self.session.flush()
        return True

    async def get_pending_audits(self) -> list[SkillUpdateAudit]:
        max_retries = get_settings().compensation_max_retries
        stmt = select(SkillUpdateAudit).where(
            SkillUpdateAudit.vector_sync_status.in_(["pending", "partial"]),
            SkillUpdateAudit.retry_count < max_retries,
        ).order_by(SkillUpdateAudit.created_at)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def mark_audit_synced(self, audit_id):
        stmt = select(SkillUpdateAudit).where(SkillUpdateAudit.id == audit_id)
        result = await self.session.execute(stmt)
        audit = result.scalar_one_or_none()
        if audit:
            audit.vector_sync_status = "synced"
            await self.session.flush()

    async def mark_audit_failed(self, audit_id):
        max_retries = get_settings().compensation_max_retries
        stmt = select(SkillUpdateAudit).where(SkillUpdateAudit.id == audit_id)
        result = await self.session.execute(stmt)
        audit = result.scalar_one_or_none()
        if audit:
            audit.retry_count += 1
            if audit.retry_count >= max_retries:
                audit.vector_sync_status = "dead_letter"
                logger.error(
                    "Audit %s moved to dead letter queue after %d retries",
                    audit_id, max_retries,
                )
            else:
                audit.vector_sync_status = "partial"
            await self.session.flush()
