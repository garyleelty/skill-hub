from __future__ import annotations

import logging
import uuid
from typing import Any

from qdrant_client import AsyncQdrantClient
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    MatchAny,
    PointStruct,
    VectorParams,
)

from skillhub.config import get_settings
from skillhub.schemas import InvocationConfig, SkillMatch

logger = logging.getLogger(__name__)

_qdrant_client: AsyncQdrantClient | None = None

#: 命名空间：用于把业务 skill_id 稳定地映射为合法的 Qdrant point id
SKILL_NAMESPACE = uuid.NAMESPACE_URL


def point_id_for_skill(skill_id: str) -> str:
    """把业务 ``skill_id`` 映射为 Qdrant 合法的 point id。

    Qdrant 的 point id 只能是 UUID 或无符号整数，原始的 ``skill_id``（例如
    ``"weather-query"``）会在写入时被服务端拒绝。这里使用 UUID5 做确定性映射：
    同一个 ``skill_id`` 永远得到同一个 point id，因此 upsert / delete 都能命中
    同一个点。原始 ``skill_id`` 仍然保存在 payload 中，调用方可以还原。

    Args:
        skill_id: 业务侧的技能标识

    Returns:
        形如 ``"0f2c...-...."`` 的 UUID 字符串
    """
    return str(uuid.uuid5(SKILL_NAMESPACE, f"skillhub:{skill_id}"))


async def get_qdrant() -> AsyncQdrantClient:
    global _qdrant_client
    if _qdrant_client is None:
        settings = get_settings()
        client_kwargs: dict[str, Any] = {}
        if settings.qdrant_api_key:
            client_kwargs["api_key"] = settings.qdrant_api_key
        client_kwargs["timeout"] = settings.qdrant_timeout_seconds
        _qdrant_client = AsyncQdrantClient(url=settings.qdrant_url, **client_kwargs)
    return _qdrant_client


async def _collection_vector_size(client: Any, collection_name: str) -> int | None:
    """读取已存在集合的向量维度；无法获取时返回 ``None``。"""
    getter = getattr(client, "get_collection", None)
    if getter is None:
        return None
    try:
        info = await getter(collection_name=collection_name)
    except Exception as e:  # pragma: no cover - 依赖具体服务端实现
        logger.warning(
            "Failed to inspect Qdrant collection '%s': %s", collection_name, e,
        )
        return None

    config = getattr(info, "config", None)
    params = getattr(config, "params", None)
    vectors = getattr(params, "vectors", None)
    if vectors is None:
        return None
    if isinstance(vectors, dict):
        # 具名向量配置
        sizes = [v.size for v in vectors.values() if getattr(v, "size", None)]
        return sizes[0] if sizes else None
    return getattr(vectors, "size", None)


async def ensure_collection():
    client = await get_qdrant()
    settings = get_settings()
    collections = await client.get_collections()
    exists = any(c.name == settings.qdrant_collection for c in collections.collections)

    if exists:
        existing_size = await _collection_vector_size(client, settings.qdrant_collection)
        if (
            existing_size is not None
            and existing_size != settings.qdrant_vector_dimension
        ):
            logger.error(
                "Qdrant collection '%s' already exists with vector size %d, but the "
                "configured dimension is %d. Upserts with the configured embedding "
                "model will fail until the collection is recreated.",
                settings.qdrant_collection,
                existing_size,
                settings.qdrant_vector_dimension,
            )
        return

    if not settings.auto_create_collection:
        logger.info(
            "Qdrant collection '%s' does not exist and auto_create_collection is "
            "disabled; skipping collection creation",
            settings.qdrant_collection,
        )
        return

    await client.create_collection(
        collection_name=settings.qdrant_collection,
        vectors_config=VectorParams(
            size=settings.qdrant_vector_dimension,
            distance=Distance.COSINE,
        ),
    )
    logger.info(
        "Created Qdrant collection '%s' with dimension %d",
        settings.qdrant_collection,
        settings.qdrant_vector_dimension,
    )


async def upsert_skill_vector(skill_id: str, vector: list[float], payload: dict[str, Any]):
    client = await get_qdrant()
    settings = get_settings()
    point_payload = dict(payload or {})
    # 保留原始 skill_id，调用方需要能够从 point payload 还原业务主键
    point_payload.setdefault("skill_id", skill_id)
    point = PointStruct(
        id=point_id_for_skill(skill_id),
        vector=vector,
        payload=point_payload,
    )
    await client.upsert(
        collection_name=settings.qdrant_collection,
        points=[point],
    )
    logger.info("Upserted vector for skill '%s' (point id %s)", skill_id, point.id)


async def delete_skill_vector(skill_id: str):
    client = await get_qdrant()
    settings = get_settings()
    from qdrant_client.models import PointIdsList
    await client.delete(
        collection_name=settings.qdrant_collection,
        points_selector=PointIdsList(points=[point_id_for_skill(skill_id)]),
    )
    logger.info("Deleted vector for skill '%s'", skill_id)


async def _query_points(
    client: Any,
    *,
    collection_name: str,
    query: list[float],
    query_filter: Filter | None,
    limit: int,
    with_payload: bool = True,
) -> list[Any]:
    """执行向量检索，兼容新旧两种 qdrant-client API。

    qdrant-client >= 1.10 提供了 :meth:`query_points`，而更早的客户端只有
    :meth:`search`（该方法在 1.18 中已被移除）。这里做一层兼容封装。
    """
    query_points = getattr(client, "query_points", None)
    if query_points is not None:
        response = await query_points(
            collection_name=collection_name,
            query=query,
            query_filter=query_filter,
            limit=limit,
            with_payload=with_payload,
        )
        # 1.10+ 返回 QueryResponse，需要取 .points
        points = getattr(response, "points", None)
        if points is not None:
            return list(points)
        # 某些实现直接返回列表
        if isinstance(response, list):
            return response
        return []

    search = getattr(client, "search", None)
    if search is None:
        raise AttributeError(
            "Qdrant client supports neither query_points() nor search()"
        )
    # 旧版 API：参数名为 query_vector，且直接返回点列表
    return list(
        await search(
            collection_name=collection_name,
            query_vector=query,
            query_filter=query_filter,
            limit=limit,
            with_payload=with_payload,
        )
    )


async def hybrid_search(
    query_vector: list[float],
    top_k: int = 3,
    tag_filters: list[str] | None = None,
) -> list[SkillMatch]:
    client = await get_qdrant()
    settings = get_settings()

    qdrant_filter = None
    if tag_filters:
        # 注意：``MatchValue`` 只接受单个 value，"匹配任意一个"必须用 ``MatchAny``，
        # 否则 qdrant-client 会在构造 filter 时直接抛 ValidationError。
        conditions = [FieldCondition(key="tags", match=MatchAny(any=list(tag_filters)))]
        qdrant_filter = Filter(must=conditions)

    try:
        results = await _query_points(
            client,
            collection_name=settings.qdrant_collection,
            query=query_vector,
            query_filter=qdrant_filter,
            limit=top_k,
            with_payload=True,
        )
    except Exception as e:
        logger.error("Qdrant search failed: %s", e)
        raise

    matches = []
    for result in results:
        payload = result.payload or {}
        invocation_data = payload.get("invocation", {})
        invocation = InvocationConfig(
            type=invocation_data.get("type", "http"),
            url=invocation_data.get("url", ""),
            method=invocation_data.get("method", "POST"),
            headers=invocation_data.get("headers", {}),
        )
        matches.append(
            SkillMatch(
                skill_id=payload.get("skill_id", str(result.id)),
                name=payload.get("name", ""),
                description=payload.get("description", ""),
                similarity_score=result.score,
                invocation=invocation,
                input_schema=payload.get("input_schema", {}),
            )
        )
    return matches


async def close_qdrant():
    global _qdrant_client
    if _qdrant_client is not None:
        await _qdrant_client.close()
        _qdrant_client = None
