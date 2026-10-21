from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from skillhub.auth import require_admin_key
from skillhub.cache import invalidate_skill_cache
from skillhub.config import get_settings
from skillhub.database import get_db
from skillhub.qdrant import delete_skill_vector
from skillhub.redis import LockAcquisitionError, distributed_lock, get_redis
from skillhub.schemas import (
    AuditInfo,
    FeedbackRequest,
    FeedbackResponse,
    FeedbackSummary,
    RetrieveData,
    RetrieveRequest,
    RetrieveResponse,
    RollbackRequest,
    RollbackResponse,
    SkillRegisterRequest,
    SkillRegisterResponse,
    SkillStats,
    SkillVersionInfo,
)
from skillhub.service import SkillService
from skillhub.worker import RetrieveService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/skills", tags=["skills"])

DB_SESSION = Depends(get_db)

#: 写操作的鉴权依赖（未配置 SKILLHUB_ADMIN_API_KEY 时自动放行）
WRITE_AUTH = Depends(require_admin_key)

MAX_PAGE_SIZE = 200


def _field(source: Any, name: str, default: Any = None) -> Any:
    """从 ORM 对象或字典中安全读取字段。"""
    if source is None:
        return default
    if isinstance(source, dict):
        return source.get(name, default)
    return getattr(source, name, default)


def _first_not_none(*values: Any) -> Any:
    """返回第一个非 None 的值。"""
    for value in values:
        if value is not None:
            return value
    return None


def _validate_pagination(offset: int, limit: int) -> None:
    if offset < 0:
        raise HTTPException(status_code=400, detail="offset must be >= 0")
    if limit < 1 or limit > MAX_PAGE_SIZE:
        raise HTTPException(
            status_code=400,
            detail=f"limit must be between 1 and {MAX_PAGE_SIZE}",
        )


@asynccontextmanager
async def _skill_lock(skill_id: str):
    """获取技能维度的分布式锁（带重试语义）。"""
    settings = get_settings()
    try:
        async with distributed_lock(
            f"skill_update_lock:{skill_id}",
            timeout=settings.distributed_lock_timeout,
            retry_times=settings.distributed_lock_retry_times,
            retry_delay=settings.distributed_lock_retry_delay,
        ):
            yield
    except LockAcquisitionError as e:
        logger.warning("Failed to acquire lock for skill '%s': %s", skill_id, e)
        raise HTTPException(
            status_code=409,
            detail=f"Skill '{skill_id}' is busy, please retry later",
        ) from e


async def _publish_change(skill_id: str, operation: str):
    try:
        redis = await get_redis()
        payload = json.dumps({"skill_id": skill_id, "operation": operation})
        await redis.publish("skills_changes", payload)
    except Exception as e:
        logger.warning("Failed to publish change notification: %s", e)


@router.put("/{skill_id}", response_model=SkillRegisterResponse, dependencies=[WRITE_AUTH])
async def register_or_update_skill(
    skill_id: str,
    request: SkillRegisterRequest,
    db: AsyncSession = DB_SESSION,
):
    async with _skill_lock(skill_id):
        service = SkillService(db)
        try:
            result = await service.register_or_update(
                skill_id=skill_id,
                manifest=request.manifest,
                change_reason=request.change_reason,
                force_update=request.force_update,
            )
            await db.commit()
        except Exception as e:
            await db.rollback()
            logger.error("Skill register/update failed: %s", e)
            raise HTTPException(status_code=500, detail=str(e)) from None

    if result.status == "success":
        await _publish_change(skill_id, "update")
        await invalidate_skill_cache(skill_id)

    return result


@router.post("/retrieve", response_model=RetrieveResponse)
async def retrieve_skills(request: RetrieveRequest):
    retrieve_svc = RetrieveService()
    settings = get_settings()
    max_k = settings.retrieve_max_top_k
    try:
        matches = await retrieve_svc.retrieve(
            query=request.query,
            top_k=min(request.top_k, max_k),
            filters=request.filters,
        )
    except Exception as e:
        logger.error("Retrieve failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e)) from None

    return RetrieveResponse(
        request_id=request.request_id,
        data=RetrieveData(matches=matches),
    )


@router.post(
    "/feedback",
    response_model=FeedbackResponse,
    status_code=201,
    dependencies=[WRITE_AUTH],
)
async def submit_feedback(
    request: FeedbackRequest,
    db: AsyncSession = DB_SESSION,
):
    """记录一次技能执行反馈（闭环数据的入口）。"""
    skill_id = request.chosen_skill_id
    if not skill_id:
        raise HTTPException(
            status_code=400,
            detail="chosen_skill_id is required to record feedback",
        )

    service = SkillService(db)
    try:
        feedback = await service.record_feedback(
            skill_id=skill_id,
            request_id=request.request_id,
            chosen_skill_id=request.chosen_skill_id,
            execution_success=request.execution_success,
            comment=request.comment,
        )
        await db.commit()
    except Exception as e:
        await db.rollback()
        logger.error("Failed to record feedback: %s", e)
        raise HTTPException(status_code=500, detail=str(e)) from None

    return FeedbackResponse(
        id=_field(feedback, "id", "") or "",
        skill_id=_first_not_none(_field(feedback, "skill_id"), skill_id) or skill_id,
        request_id=_first_not_none(
            _field(feedback, "request_id"), request.request_id,
        ),
        chosen_skill_id=_first_not_none(
            _field(feedback, "chosen_skill_id"), request.chosen_skill_id,
        ),
        execution_success=bool(
            _first_not_none(
                _field(feedback, "execution_success"), request.execution_success,
            )
        ),
        comment=_first_not_none(_field(feedback, "comment"), request.comment),
        created_at=_field(feedback, "created_at", None),
    )


@router.post("/{skill_id}/rollback", response_model=RollbackResponse, dependencies=[WRITE_AUTH])
async def rollback_skill(
    skill_id: str,
    request: RollbackRequest,
    db: AsyncSession = DB_SESSION,
):
    async with _skill_lock(skill_id):
        service = SkillService(db)
        try:
            result = await service.rollback(
                skill_id=skill_id,
                target_version=request.target_version,
            )
            await db.commit()
        except ValueError as e:
            await db.rollback()
            raise HTTPException(status_code=404, detail=str(e)) from None
        except Exception as e:
            await db.rollback()
            logger.error("Rollback failed: %s", e)
            raise HTTPException(status_code=500, detail=str(e)) from None

    await _publish_change(skill_id, "rollback")
    await invalidate_skill_cache(skill_id)
    return result


@router.get("/stats", response_model=SkillStats)
async def get_stats(db: AsyncSession = DB_SESSION):
    """全局统计。必须声明在 ``/{skill_id}`` 之前，否则会被其遮蔽。"""
    service = SkillService(db)
    stats = await service.get_stats()
    return SkillStats(
        total_skills=int(_field(stats, "total_skills", 0) or 0),
        active_skills=int(_field(stats, "active_skills", 0) or 0),
        deprecated_skills=int(_field(stats, "deprecated_skills", 0) or 0),
        total_versions=int(_field(stats, "total_versions", 0) or 0),
        total_audits=int(_field(stats, "total_audits", 0) or 0),
        total_feedback=int(_field(stats, "total_feedback", 0) or 0),
        feedback_success_rate=float(
            _field(stats, "feedback_success_rate", 0.0) or 0.0
        ),
    )


@router.get("/{skill_id}/versions", response_model=list[SkillVersionInfo])
async def list_skill_versions(
    skill_id: str,
    limit: int = 50,
    db: AsyncSession = DB_SESSION,
):
    """列出技能的版本历史。"""
    _validate_pagination(0, limit)
    service = SkillService(db)
    skill = await service.get_skill(skill_id)
    if skill is None:
        raise HTTPException(status_code=404, detail=f"Skill '{skill_id}' not found")

    versions = await service.list_versions(skill_id, limit=limit)
    return [
        SkillVersionInfo(
            skill_id=_first_not_none(_field(v, "skill_id"), skill_id) or skill_id,
            version=_field(v, "version", "") or "",
            status=_field(v, "status", None),
            manifest=_field(v, "manifest", None),
            created_at=_field(v, "created_at", None),
        )
        for v in versions
    ]


@router.get("/{skill_id}/audits", response_model=list[AuditInfo])
async def list_skill_audits(
    skill_id: str,
    limit: int = 50,
    db: AsyncSession = DB_SESSION,
):
    """列出技能的更新审计记录。"""
    _validate_pagination(0, limit)
    service = SkillService(db)
    skill = await service.get_skill(skill_id)
    if skill is None:
        raise HTTPException(status_code=404, detail=f"Skill '{skill_id}' not found")

    audits = await service.list_audits(skill_id, limit=limit)
    return [
        AuditInfo(
            id=_field(a, "id", None),
            skill_id=_first_not_none(_field(a, "skill_id"), skill_id) or skill_id,
            operation_type=_field(a, "operation_type", "") or "",
            from_version=_field(a, "from_version", None),
            to_version=_field(a, "to_version", None),
            operator=_field(a, "operator", None),
            change_reason=_field(a, "change_reason", None),
            vector_sync_status=_field(a, "vector_sync_status", None),
            retry_count=int(_field(a, "retry_count", 0) or 0),
            created_at=_field(a, "created_at", None),
        )
        for a in audits
    ]


@router.get("/{skill_id}/feedback", response_model=FeedbackSummary)
async def get_skill_feedback(skill_id: str, db: AsyncSession = DB_SESSION):
    """返回某个技能的反馈聚合结果。"""
    service = SkillService(db)
    skill = await service.get_skill(skill_id)
    if skill is None:
        raise HTTPException(status_code=404, detail=f"Skill '{skill_id}' not found")

    summary = await service.get_feedback_summary(skill_id)
    total = int(_field(summary, "total", 0) or 0)
    success_count = int(_field(summary, "success_count", 0) or 0)
    return FeedbackSummary(
        skill_id=_first_not_none(_field(summary, "skill_id"), skill_id) or skill_id,
        total=total,
        success_count=success_count,
        success_rate=float(_field(summary, "success_rate", 0.0) or 0.0),
    )


@router.get("/{skill_id}")
async def get_skill(skill_id: str, db: AsyncSession = DB_SESSION):
    service = SkillService(db)
    skill = await service.get_skill(skill_id, include_deprecated=True)
    if skill is None:
        raise HTTPException(status_code=404, detail=f"Skill '{skill_id}' not found")
    return {
        "skill_id": skill.skill_id,
        "name": skill.name,
        "description": skill.description,
        "trigger_phrases": skill.trigger_phrases,
        "tags": skill.tags,
        "invocation_config": skill.invocation_config,
        "input_schema": skill.input_schema,
        "current_version": skill.current_version,
        "status": skill.status,
        "updated_at": skill.updated_at.isoformat() if skill.updated_at else None,
    }


@router.get("/")
async def list_skills(
    status: str | None = None,
    tag: str | None = None,
    offset: int = 0,
    limit: int = 50,
    db: AsyncSession = DB_SESSION,
):
    _validate_pagination(offset, limit)
    service = SkillService(db)
    skills = await service.list_skills(status=status, tag=tag, offset=offset, limit=limit)

    # 服务实现可能不提供总数统计，此时退化为当前页长度
    count_fn = getattr(service, "count_skills", None)
    if count_fn is not None:
        total = int(await count_fn(status=status, tag=tag) or 0)
    else:
        total = len(skills)

    return {
        "data": [
            {
                "skill_id": s.skill_id,
                "name": s.name,
                "description": s.description,
                "tags": s.tags,
                "current_version": s.current_version,
                "status": s.status,
            }
            for s in skills
        ],
        "total": total,
        "offset": offset,
        "limit": limit,
    }


@router.delete("/{skill_id}", dependencies=[WRITE_AUTH])
async def deprecate_skill(skill_id: str, db: AsyncSession = DB_SESSION):
    service = SkillService(db)
    success = await service.deprecate_skill(skill_id)
    if not success:
        raise HTTPException(status_code=404, detail=f"Skill '{skill_id}' not found")
    await db.commit()

    # 同步清理向量库与缓存，避免废弃技能继续被检索命中
    try:
        await delete_skill_vector(skill_id)
    except Exception as e:
        logger.warning("Failed to delete Qdrant vector for '%s': %s", skill_id, e)

    await _publish_change(skill_id, "deprecate")
    await invalidate_skill_cache(skill_id)
    return {"status": "deprecated", "skill_id": skill_id}
