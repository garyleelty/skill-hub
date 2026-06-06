from __future__ import annotations

import hashlib
import logging
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from skillhub.metrics import UPDATE_TOTAL
from skillhub.models import Skill, SkillUpdateAudit, SkillVersion
from skillhub.schemas import RollbackResponse, SkillManifest, SkillRegisterResponse

logger = logging.getLogger(__name__)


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
        existing.updated_at = datetime.utcnow()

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
        skill.updated_at = datetime.utcnow()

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

    async def get_skill(self, skill_id: str) -> Skill | None:
        stmt = select(Skill).where(Skill.skill_id == skill_id, Skill.status == "active")
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_skills(
        self,
        status: str | None = None,
        tag: str | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> list[Skill]:
        stmt = select(Skill).offset(offset).limit(limit)
        if status:
            stmt = stmt.where(Skill.status == status)
        if tag:
            stmt = stmt.where(Skill.tags.contains([tag]))
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def deprecate_skill(self, skill_id: str) -> bool:
        stmt = select(Skill).where(Skill.skill_id == skill_id)
        result = await self.session.execute(stmt)
        skill = result.scalar_one_or_none()
        if skill is None:
            return False
        skill.status = "deprecated"
        skill.updated_at = datetime.utcnow()
        await self.session.flush()
        return True

    async def get_pending_audits(self) -> list[SkillUpdateAudit]:
        stmt = select(SkillUpdateAudit).where(
            SkillUpdateAudit.vector_sync_status.in_(["pending", "partial"]),
            SkillUpdateAudit.retry_count < 3,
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
        stmt = select(SkillUpdateAudit).where(SkillUpdateAudit.id == audit_id)
        result = await self.session.execute(stmt)
        audit = result.scalar_one_or_none()
        if audit:
            audit.retry_count += 1
            if audit.retry_count >= 3:
                audit.vector_sync_status = "dead_letter"
                logger.error("Audit %s moved to dead letter queue after 3 retries", audit_id)
            else:
                audit.vector_sync_status = "partial"
            await self.session.flush()
