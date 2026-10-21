from __future__ import annotations

import asyncio
import inspect
import logging
import time
from typing import Any

from sqlalchemy import case, func, select

from skillhub.cache import invalidate_skill_cache
from skillhub.config import get_settings
from skillhub.database import get_session_factory
from skillhub.embedding import get_embedding
from skillhub.metrics import (
    CACHE_HIT_RATE,
    RETRIEVE_LATENCY,
    RETRIEVE_QPS,
    send_dead_letter_alert,
)
from skillhub.models import SkillFeedback, SkillUpdateAudit
from skillhub.qdrant import upsert_skill_vector

logger = logging.getLogger(__name__)


async def _open_session(factory: Any = None):
    """根据 session 工厂打开一个数据库会话。

    兼容三种形态：

    - ``async_sessionmaker``（可调用）→ 调用后得到 ``AsyncSession``
    - 协程形式的工厂 → 先 ``await``，再按上面处理
    - 本身就是会话对象（如测试替身）→ 直接使用
    """
    if factory is None:
        factory = get_session_factory()
    if inspect.isawaitable(factory):
        factory = await factory
    if callable(factory):
        factory = factory()
        if inspect.isawaitable(factory):
            factory = await factory
    return factory


def _row_value(row: Any, index: int, name: str, default: Any = None) -> Any:
    """从查询结果行中安全取值（兼容 Row / 序列 / 普通对象）。"""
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


async def fetch_feedback_success_rates(skill_ids: list[str]) -> dict[str, float]:
    """批量查询每个技能的正向反馈成功率。

    返回 ``{skill_id: success_rate}``，没有反馈的技能不会出现在结果中。
    """
    if not skill_ids:
        return {}

    session = await _open_session()
    async with session as scoped:
        stmt = (
            select(
                SkillFeedback.skill_id,
                func.count(SkillFeedback.id),
                func.sum(case((SkillFeedback.execution_success.is_(True), 1), else_=0)),
            )
            .where(SkillFeedback.skill_id.in_(skill_ids))
            .group_by(SkillFeedback.skill_id)
        )
        result = await scoped.execute(stmt)
        rows = result.all()

    rates: dict[str, float] = {}
    for row in rows:
        skill_id = _row_value(row, 0, "skill_id")
        total = int(_row_value(row, 1, "total", 0) or 0)
        success = int(_row_value(row, 2, "success_count", 0) or 0)
        if skill_id and total > 0:
            rates[str(skill_id)] = success / total
    return rates


class SkillLoader:
    async def run_compensation_loop(self, interval: int | None = None):
        """周期性补偿向量同步失败的审计记录。

        ``interval`` 缺省时取 ``settings.compensation_interval_seconds``。
        """
        if interval is None:
            interval = get_settings().compensation_interval_seconds
        logger.info("SkillLoader compensation loop started (interval=%ss)", interval)
        while True:
            try:
                await self._process_pending_audits()
            except Exception as e:
                logger.exception("Compensation loop error: %s", e)
            await asyncio.sleep(interval)

    async def _process_pending_audits(self):
        settings = get_settings()
        max_retries = settings.compensation_max_retries
        factory = get_session_factory()
        session = await _open_session(factory)
        async with session as scoped:
            stmt = select(SkillUpdateAudit).where(
                SkillUpdateAudit.vector_sync_status.in_(["pending", "partial"]),
                SkillUpdateAudit.retry_count < max_retries,
            ).order_by(SkillUpdateAudit.created_at)
            result = await scoped.execute(stmt)
            audits = list(result.scalars().all())

            for audit in audits:
                try:
                    # 创建自己的 session 来同步
                    synced = await self._sync_audit(audit)
                    if not synced:
                        # 技能已不存在，无需再同步向量
                        audit.vector_sync_status = "skipped"
                        await scoped.commit()
                        logger.info(
                            "Skipped audit %s: skill '%s' no longer exists",
                            audit.id, audit.skill_id,
                        )
                        continue
                    audit.vector_sync_status = "synced"
                    await scoped.commit()
                    logger.info(
                        "Synced audit %s for skill '%s'",
                        audit.id, audit.skill_id,
                    )
                except Exception as e:
                    logger.error("Failed to sync audit %s: %s", audit.id, e)
                    audit.retry_count += 1
                    if audit.retry_count >= max_retries:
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
                    await scoped.commit()

    async def _sync_audit(self, audit: SkillUpdateAudit) -> bool:
        """同步审计记录到向量数据库

        创建自己的 session 以避免外部 session 过期问题。

        Returns:
            ``True`` 表示同步完成；``False`` 表示技能已不存在（应跳过）。
        """
        from skillhub.models import Skill

        factory = get_session_factory()
        session = await _open_session(factory)
        async with session as scoped:
            stmt = select(Skill).where(Skill.skill_id == audit.skill_id)
            result = await scoped.execute(stmt)
            skill = result.scalar_one_or_none()
            if skill is None:
                return False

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

            await invalidate_skill_cache(skill.skill_id)
            return True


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

        # 反馈闭环：正向反馈越多的技能，排序越靠前
        matches = await self.apply_feedback_boost(matches)

        await cache_retrieve_result(query, top_k, filters, matches)
        RETRIEVE_LATENCY.observe(time.time() - start)
        return matches

    async def apply_feedback_boost(self, matches: list) -> list:
        """根据正向反馈成功率对匹配结果加权并重新排序。

        加成公式：``similarity_score += settings.feedback_boost * success_rate``。

        该步骤采用失败开放（fail-open）策略：任何异常都不会影响检索结果，
        直接返回未加权的原始匹配。
        """
        try:
            if not matches:
                return matches

            settings = get_settings()
            weight = settings.feedback_boost
            if not weight or weight <= 0:
                return matches

            skill_ids = [
                str(getattr(m, "skill_id", "") or "") for m in matches
            ]
            rates = await fetch_feedback_success_rates(skill_ids)
            if not rates:
                return matches

            updated = []
            for match in matches:
                rate = rates.get(str(getattr(match, "skill_id", "") or ""), 0.0)
                score = float(getattr(match, "similarity_score", 0.0) or 0.0)
                updated.append((match, score + weight * rate))

            for match, score in updated:
                match.similarity_score = score

            updated_matches = [m for m, _ in updated]
            updated_matches.sort(key=lambda m: m.similarity_score, reverse=True)
            return updated_matches
        except Exception as e:
            logger.warning("Feedback boost skipped: %s", e)
            return matches

    async def _fallback_keyword_search(
        self,
        query: str,
        top_k: int,
        filters: dict | None,
    ) -> list:
        from sqlalchemy import or_

        from skillhub.models import Skill
        from skillhub.schemas import InvocationConfig, SkillMatch

        factory = get_session_factory()
        session = await _open_session(factory)
        async with session as scoped:
            stmt = select(Skill).where(Skill.status == "active")
            conditions = []
            for word in query.split():
                if len(word) >= 2:
                    conditions.append(Skill.description.ilike(f"%{word}%"))
                    conditions.append(Skill.name.ilike(f"%{word}%"))
            if conditions:
                stmt = stmt.where(or_(*conditions))
            stmt = stmt.limit(top_k)
            result = await scoped.execute(stmt)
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
