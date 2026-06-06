from __future__ import annotations

import logging
from typing import Any

from qdrant_client import AsyncQdrantClient
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    MatchValue,
    PointStruct,
    VectorParams,
)

from skillhub.config import get_settings
from skillhub.schemas import InvocationConfig, SkillMatch

logger = logging.getLogger(__name__)

_qdrant_client: AsyncQdrantClient | None = None


async def get_qdrant() -> AsyncQdrantClient:
    global _qdrant_client
    if _qdrant_client is None:
        settings = get_settings()
        _qdrant_client = AsyncQdrantClient(url=settings.qdrant_url)
    return _qdrant_client


async def ensure_collection():
    client = await get_qdrant()
    settings = get_settings()
    collections = await client.get_collections()
    exists = any(c.name == settings.qdrant_collection for c in collections.collections)
    if not exists:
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
    point = PointStruct(
        id=skill_id,
        vector=vector,
        payload=payload,
    )
    await client.upsert(
        collection_name=settings.qdrant_collection,
        points=[point],
    )
    logger.info("Upserted vector for skill '%s'", skill_id)


async def delete_skill_vector(skill_id: str):
    client = await get_qdrant()
    settings = get_settings()
    from qdrant_client.models import PointIdsList
    await client.delete(
        collection_name=settings.qdrant_collection,
        points_selector=PointIdsList(points=[skill_id]),
    )
    logger.info("Deleted vector for skill '%s'", skill_id)


async def hybrid_search(
    query_vector: list[float],
    top_k: int = 3,
    tag_filters: list[str] | None = None,
) -> list[SkillMatch]:
    client = await get_qdrant()
    settings = get_settings()

    qdrant_filter = None
    if tag_filters:
        conditions = [FieldCondition(key="tags", match=MatchValue(any=tag_filters))]
        qdrant_filter = Filter(must=conditions)

    try:
        results = await client.search(
            collection_name=settings.qdrant_collection,
            query_vector=query_vector,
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
