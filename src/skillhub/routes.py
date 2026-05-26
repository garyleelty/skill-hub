from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from skillhub.cache import invalidate_skill_cache
from skillhub.config import get_settings
from skillhub.database import get_db
from skillhub.redis import get_redis
from skillhub.schemas import (
    FeedbackRequest,
    RetrieveData,
    RetrieveRequest,
    RetrieveResponse,
    RollbackRequest,
    RollbackResponse,
    SkillRegisterRequest,
    SkillRegisterResponse,
)
from skillhub.service import SkillService
from skillhub.worker import RetrieveService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/skills", tags=["skills"])

DB_SESSION = Depends(get_db)


async def _publish_change(skill_id: str, operation: str):
    try:
        redis = await get_redis()
        payload = json.dumps({"skill_id": skill_id, "operation": operation})
        await redis.publish("skills_changes", payload)
    except Exception as e:
        logger.warning("Failed to publish change notification: %s", e)


@router.put("/{skill_id}", response_model=SkillRegisterResponse)
async def register_or_update_skill(
    skill_id: str,
    request: SkillRegisterRequest,
    db: AsyncSession = DB_SESSION,
):
    redis = await get_redis()
    settings = get_settings()

    async with redis.lock(
        f"skill_update_lock:{skill_id}",
        timeout=settings.distributed_lock_timeout,
    ):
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
        invalidate_skill_cache(skill_id)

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


@router.post("/feedback")
async def submit_feedback(request: FeedbackRequest):
    logger.info(
        "Feedback received: request_id=%s chosen=%s success=%s",
        request.request_id,
        request.chosen_skill_id,
        request.execution_success,
    )
    return {"status": "accepted"}


@router.post("/{skill_id}/rollback", response_model=RollbackResponse)
async def rollback_skill(
    skill_id: str,
    request: RollbackRequest,
    db: AsyncSession = DB_SESSION,
):
    redis = await get_redis()
    settings = get_settings()

    async with redis.lock(
        f"skill_update_lock:{skill_id}",
        timeout=settings.distributed_lock_timeout,
    ):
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
    invalidate_skill_cache(skill_id)
    return result


@router.get("/{skill_id}")
async def get_skill(skill_id: str, db: AsyncSession = DB_SESSION):
    service = SkillService(db)
    skill = await service.get_skill(skill_id)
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
    service = SkillService(db)
    skills = await service.list_skills(status=status, tag=tag, offset=offset, limit=limit)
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
        ]
    }


@router.delete("/{skill_id}")
async def deprecate_skill(skill_id: str, db: AsyncSession = DB_SESSION):
    service = SkillService(db)
    success = await service.deprecate_skill(skill_id)
    if not success:
        raise HTTPException(status_code=404, detail=f"Skill '{skill_id}' not found")
    await db.commit()
    await _publish_change(skill_id, "deprecate")
    invalidate_skill_cache(skill_id)
    return {"status": "deprecated", "skill_id": skill_id}
