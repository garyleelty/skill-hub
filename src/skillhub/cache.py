from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from cachetools import LRUCache

from skillhub.config import get_settings
from skillhub.redis import get_redis
from skillhub.schemas import SkillMatch

logger = logging.getLogger(__name__)

_lru_cache: LRUCache | None = None


def _get_lru_cache() -> LRUCache:
    global _lru_cache
    if _lru_cache is None:
        settings = get_settings()
        _lru_cache = LRUCache(maxsize=settings.lru_cache_max_size)
    return _lru_cache


def _cache_key(query: str, top_k: int, filters: dict | None) -> str:
    raw = json.dumps(
        {"query": query, "top_k": top_k, "filters": filters},
        sort_keys=True,
    )
    return f"retrieve:{hashlib.sha256(raw.encode()).hexdigest()}"


def _skill_cache_key(skill_id: str) -> str:
    return f"skill_manifest:{skill_id}"


def get_from_l1(key: str) -> Any | None:
    cache = _get_lru_cache()
    return cache.get(key)


def set_to_l1(key: str, value: Any, ttl: int | None = None):
    cache = _get_lru_cache()
    cache[key] = value


def invalidate_l1(key: str | None = None):
    cache = _get_lru_cache()
    if key:
        cache.pop(key, None)
    else:
        cache.clear()


async def get_from_l2(key: str) -> Any | None:
    try:
        redis = await get_redis()
        data = await redis.get(key)
        if data:
            return json.loads(data)
    except Exception as e:
        logger.warning("L2 Redis cache read failed for key '%s': %s", key, e)
    return None


async def set_to_l2(key: str, value: Any, ttl: int | None = None):
    try:
        redis = await get_redis()
        settings = get_settings()
        effective_ttl = ttl or settings.cache_ttl_seconds
        await redis.setex(key, effective_ttl, json.dumps(value, default=str))
    except Exception as e:
        logger.warning("L2 Redis cache write failed for key '%s': %s", key, e)


async def invalidate_l2(pattern: str | None = None):
    try:
        redis = await get_redis()
        if pattern:
            keys = []
            async for key in redis.scan_iter(match=pattern):
                keys.append(key)
            if keys:
                await redis.delete(*keys)
        else:
            await redis.flushdb()
    except Exception as e:
        logger.warning("L2 Redis cache invalidation failed: %s", e)


async def get_cached_retrieve(
    query: str, top_k: int, filters: dict | None,
) -> list[SkillMatch] | None:
    key = _cache_key(query, top_k, filters)
    result = get_from_l1(key)
    if result is not None:
        return result

    data = await get_from_l2(key)
    if data is not None:
        matches = [SkillMatch(**m) for m in data]
        set_to_l1(key, matches)
        return matches

    return None


async def cache_retrieve_result(
    query: str, top_k: int, filters: dict | None, matches: list[SkillMatch],
):
    key = _cache_key(query, top_k, filters)
    set_to_l1(key, matches)
    await set_to_l2(key, [m.model_dump() for m in matches])


async def get_cached_embedding(query: str) -> list[float] | None:
    key = f"embedding:{hashlib.sha256(query.encode()).hexdigest()}"
    data = await get_from_l2(key)
    if data is not None:
        return data
    return None


async def cache_embedding(query: str, embedding: list[float]):
    key = f"embedding:{hashlib.sha256(query.encode()).hexdigest()}"
    await set_to_l2(key, embedding, ttl=3600)


async def invalidate_skill_cache(skill_id: str):
    manifest_key = _skill_cache_key(skill_id)
    invalidate_l1(manifest_key)
    await invalidate_l2("retrieve:*")
    invalidate_l1()


def on_skill_changed(data: dict):
    logger.info("Cache invalidation triggered by pg_notify: %s", data)
    invalidate_l1()
