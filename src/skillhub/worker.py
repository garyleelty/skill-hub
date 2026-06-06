from __future__ import annotations

import asyncio
import logging
import time

from sqlalchemy import select

from skillhub.cache import invalidate_skill_cache
from skillhub.database import get_session_factory
from skillhub.embedding import get_embedding
from skillhub.metrics import (
    CACHE_HIT_RATE,
    RETRIEVE_LATENCY,
    RETRIEVE_QPS,
    send_dead_letter_alert,
)
from skillhub.models import SkillUpdateAudit
from skillhub.qdrant import upsert_skill_vector

logger = logging.getLogger(__name__)


class SkillLoader:
    async def run_compensation_loop(self, interval: int = 30):
        logger.info("SkillLoader compensation loop started")
        while True:
            try:
                await self._process_pending_audits()
            except Exception as e:
                logger.exception("Compensation loop error: %s", e)
            await asyncio.sleep(interval)

    async def _process_pending_audits(self):
        factory = get_session_factory()
        async with factory() as session:
            stmt = select(SkillUpdateAudit).where(
                SkillUpdateAudit.vector_sync_status.in_(["pending", "partial"]),
                SkillUpdateAudit.retry_count < 3,
            ).order_by(SkillUpdateAudit.created_at)
            result = await session.execute(stmt)
            audits = list(result.scalars().all())

            for audit in audits:
                try:
                    # 创建自己的 session 来同步
                    await self._sync_audit(audit)
                    audit.vector_sync_status = "synced"
                    await session.commit()
                    logger.info(
                        "Synced audit %s for skill '%s'",
                        audit.id, audit.skill_id,
                    )
                except Exception as e:
                    logger.error("Failed to sync audit %s: %s", audit.id, e)
                    audit.retry_count += 1
                    if audit.retry_count >= 3:
                        audit.vector_sync_status = "dead_letter"
                        # 发送死信队列告警
                        send_dead_letter_alert(
                            skill_id=audit.skill_id,
                            audit_id=str(audit.id),
                            retry_count=audit.retry_count,
                            error=str(e),
                        )
                        logger.error(
                            "Audit %s moved to dead letter queue", audit.id,
                        )
                    else:
                        audit.vector_sync_status = "partial"
                    await session.commit()

    async def _sync_audit(self, audit: SkillUpdateAudit):
        """同步审计记录到向量数据库

        创建自己的 session 以避免外部 session 过期问题。
        """
        from skillhub.models import Skill

        factory = get_session_factory()
        async with factory() as session:
            stmt = select(Skill).where(Skill.skill_id == audit.skill_id)
            result = await session.execute(stmt)
            skill = result.scalar_one_or_none()
            if skill is None:
                return

            if audit.operation_type in ("create", "update", "rollback"):
                text_for_embedding = f"{skill.name}: {skill.description}"
                if skill.trigger_phrases:
                    text_for_embedding += " " + " ".join(skill.trigger_phrases)

                vector = await get_embedding(text_for_embedding)
                payload = {
                    "skill_id": skill.skill_id,
                    "name": skill.name,
                    "description": skill.description,
                    "tags": skill.tags,
                    "invocation": skill.invocation_config,
                    "input_schema": skill.input_schema,
                }
                await upsert_skill_vector(skill.skill_id, vector, payload)

            invalidate_skill_cache(skill.skill_id)


class RetrieveService:
    async def retrieve(
        self,
        query: str,
        top_k: int = 3,
        filters: dict | None = None,
    ) -> list:
        from skillhub.cache import (
            cache_embedding,
            cache_retrieve_result,
            get_cached_embedding,
            get_cached_retrieve,
        )
        from skillhub.embedding import get_embedding
        from skillhub.qdrant import hybrid_search

        start = time.time()
        RETRIEVE_QPS.inc()

        cached = await get_cached_retrieve(query, top_k, filters)
        if cached is not None:
            CACHE_HIT_RATE.labels(level="l1_l2").set(1)
            RETRIEVE_LATENCY.observe(time.time() - start)
            return cached

        CACHE_HIT_RATE.labels(level="l1_l2").set(0)

        embedding = await get_cached_embedding(query)
        if embedding is None:
            try:
                embedding = await get_embedding(query)
                await cache_embedding(query, embedding)
            except Exception as e:
                logger.warning(
                    "Embedding failed, falling back to keyword search: %s", e,
                )
                RETRIEVE_LATENCY.observe(time.time() - start)
                return await self._fallback_keyword_search(query, top_k, filters)

        try:
            tag_filters = None
            if filters and "tags" in filters:
                tag_filters = filters["tags"]
            matches = await hybrid_search(embedding, top_k, tag_filters)
        except Exception as e:
            logger.error("Qdrant search failed, falling back: %s", e)
            matches = await self._fallback_keyword_search(query, top_k, filters)

        await cache_retrieve_result(query, top_k, filters, matches)
        RETRIEVE_LATENCY.observe(time.time() - start)
        return matches

    async def _fallback_keyword_search(
        self,
        query: str,
        top_k: int,
        filters: dict | None,
    ) -> list:
        from sqlalchemy import or_

        from skillhub.database import get_session_factory
        from skillhub.models import Skill
        from skillhub.schemas import InvocationConfig, SkillMatch

        factory = get_session_factory()
        async with factory() as session:
            stmt = select(Skill).where(Skill.status == "active")
            conditions = []
            for word in query.split():
                if len(word) >= 2:
                    conditions.append(Skill.description.ilike(f"%{word}%"))
                    conditions.append(Skill.name.ilike(f"%{word}%"))
            if conditions:
                stmt = stmt.where(or_(*conditions))
            stmt = stmt.limit(top_k)
            result = await session.execute(stmt)
            skills = list(result.scalars().all())

        matches = []
        for skill in skills:
            invocation_data = skill.invocation_config or {}
            invocation = InvocationConfig(
                type=invocation_data.get("type", "http"),
                url=invocation_data.get("url", ""),
                method=invocation_data.get("method", "POST"),
                headers=invocation_data.get("headers", {}),
            )
            matches.append(
                SkillMatch(
                    skill_id=skill.skill_id,
                    name=skill.name,
                    description=skill.description,
                    similarity_score=0.0,
                    invocation=invocation,
                    input_schema=skill.input_schema or {},
                )
            )
        return matches
