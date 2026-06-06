from __future__ import annotations

import asyncio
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
_lru_lock: asyncio.Lock | None = None


def _get_lru_lock() -> asyncio.Lock:
    """获取或创建 LRU 缓存锁"""
    global _lru_lock
    if _lru_lock is None:
        _lru_lock = asyncio.Lock()
    return _lru_lock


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


async def get_from_l1(key: str) -> Any | None:
    """从 L1 缓存获取，使用锁保护"""
    cache = _get_lru_cache()
    lock = _get_lru_lock()
    async with lock:
        return cache.get(key)


async def set_to_l1(key: str, value: Any, ttl: int | None = None):
    """设置 L1 缓存，使用锁保护"""
    cache = _get_lru_cache()
    lock = _get_lru_lock()
    async with lock:
        cache[key] = value


async def invalidate_l1(key: str | None = None):
    """失效 L1 缓存，使用锁保护"""
    cache = _get_lru_cache()
    lock = _get_lru_lock()
    async with lock:
        if key:
            cache.pop(key, None)
        else:
            cache.clear()


# 向后兼容：提供同步版本，内部使用异步锁
def get_from_l1_sync(key: str) -> Any | None:
    """同步版本：从 L1 缓存获取（用于非异步上下文）"""
    cache = _get_lru_cache()
    return cache.get(key)


def set_to_l1_sync(key: str, value: Any, ttl: int | None = None):
    """同步版本：设置 L1 缓存（用于非异步上下文）"""
    cache = _get_lru_cache()
    cache[key] = value


def invalidate_l1_sync(key: str | None = None):
    """同步版本：失效 L1 缓存（用于非异步上下文）"""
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
    result = await get_from_l1(key)
    if result is not None:
        return result

    data = await get_from_l2(key)
    if data is not None:
        matches = [SkillMatch(**m) for m in data]
        await set_to_l1(key, matches)
        return matches

    return None


async def cache_retrieve_result(
    query: str, top_k: int, filters: dict | None, matches: list[SkillMatch],
):
    key = _cache_key(query, top_k, filters)
    await set_to_l1(key, matches)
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
    await invalidate_l1(manifest_key)
    await invalidate_l2("retrieve:*")
    await invalidate_l1()


def on_skill_changed(data: dict):
    """pg_notify 回调（同步），使用同步版本失效缓存"""
    logger.info("Cache invalidation triggered by pg_notify: %s", data)
    invalidate_l1_sync()
