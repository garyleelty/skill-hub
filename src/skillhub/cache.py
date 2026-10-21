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

#: 检索缓存 key -> 命中该缓存的 skill_id 集合
_key_to_skill_ids: dict[str, set[str]] = {}
#: skill_id -> 包含该技能的检索缓存 key 集合
_skill_to_cache_keys: dict[str, set[str]] = {}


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


# --------------------------------------------------------------------------- #
# 检索缓存 key <-> skill 映射
# --------------------------------------------------------------------------- #
async def _register_cache_key(key: str, skill_ids: set[str]) -> None:
    """登记检索缓存 key 与 skill 的对应关系。

    这样技能更新时才能**只**失效包含该技能的检索缓存，而不用清空整个缓存。
    """
    lock = _get_lru_lock()
    async with lock:
        previous = _key_to_skill_ids.get(key, set())
        for skill_id in previous - skill_ids:
            keys = _skill_to_cache_keys.get(skill_id)
            if keys is not None:
                keys.discard(key)
                if not keys:
                    _skill_to_cache_keys.pop(skill_id, None)

        if skill_ids:
            _key_to_skill_ids[key] = set(skill_ids)
            for skill_id in skill_ids:
                _skill_to_cache_keys.setdefault(skill_id, set()).add(key)
        else:
            _key_to_skill_ids.pop(key, None)


async def _pop_skill_cache_keys(skill_id: str) -> list[str]:
    """取出并移除某个 skill 关联的所有检索缓存 key。"""
    lock = _get_lru_lock()
    async with lock:
        keys = set(_skill_to_cache_keys.pop(skill_id, set()))
        for key in keys:
            skill_ids = _key_to_skill_ids.get(key)
            if skill_ids is not None:
                skill_ids.discard(skill_id)
                if not skill_ids:
                    _key_to_skill_ids.pop(key, None)
        return sorted(keys)


async def _tracked_cache_keys() -> list[str]:
    """返回所有已登记的检索缓存 key。"""
    lock = _get_lru_lock()
    async with lock:
        return sorted(_key_to_skill_ids.keys())


# --------------------------------------------------------------------------- #
# L1（进程内 LRU）
# --------------------------------------------------------------------------- #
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
    """失效 L1 缓存，使用锁保护

    Args:
        key: 要失效的缓存 key；为 ``None`` 时清空整个 L1 缓存
    """
    cache = _get_lru_cache()
    lock = _get_lru_lock()
    async with lock:
        if key:
            cache.pop(key, None)
        else:
            cache.clear()


async def _invalidate_l1_keys(keys: list[str]):
    """按 key 精确失效 L1 缓存（不会影响其它条目）。"""
    if not keys:
        return
    cache = _get_lru_cache()
    lock = _get_lru_lock()
    async with lock:
        for key in keys:
            cache.pop(key, None)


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


# --------------------------------------------------------------------------- #
# L2（Redis）
# --------------------------------------------------------------------------- #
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
    """按模式失效 L2（Redis）缓存。

    重要：**绝不**调用 ``flushdb()``——那会清空整个 Redis 数据库，
    连限流计数器等其它业务数据一起删掉。没有 pattern 时什么也不做。
    """
    if not pattern:
        logger.warning(
            "invalidate_l2() called without a pattern; refusing to flush the "
            "whole Redis database",
        )
        return
    try:
        redis = await get_redis()
        keys = []
        async for key in redis.scan_iter(match=pattern):
            keys.append(key)
        if keys:
            await redis.delete(*keys)
    except Exception as e:
        logger.warning("L2 Redis cache invalidation failed: %s", e)


async def _delete_l2_keys(keys: list[str]):
    """按精确 key 删除 L2（Redis）缓存条目（不会影响其它 key）。"""
    if not keys:
        return
    try:
        redis = await get_redis()
        await redis.delete(*keys)
    except Exception as e:
        logger.warning("L2 Redis cache invalidation failed for %s: %s", keys, e)


# --------------------------------------------------------------------------- #
# 检索缓存
# --------------------------------------------------------------------------- #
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
        await _register_cache_key(key, {m.skill_id for m in matches if m.skill_id})
        return matches

    return None


async def cache_retrieve_result(
    query: str, top_k: int, filters: dict | None, matches: list[SkillMatch],
):
    key = _cache_key(query, top_k, filters)
    await set_to_l1(key, matches)
    await set_to_l2(key, [m.model_dump() for m in matches])
    # 记录 key 与 skill 的对应关系，便于按技能精确失效
    await _register_cache_key(key, {m.skill_id for m in matches if m.skill_id})


async def get_cached_embedding(query: str) -> list[float] | None:
    key = f"embedding:{hashlib.sha256(query.encode()).hexdigest()}"
    data = await get_from_l2(key)
    if data is not None:
        return data
    return None


async def cache_embedding(query: str, embedding: list[float]):
    key = f"embedding:{hashlib.sha256(query.encode()).hexdigest()}"
    await set_to_l2(key, embedding, ttl=3600)


# --------------------------------------------------------------------------- #
# 失效
# --------------------------------------------------------------------------- #
async def invalidate_skill_cache(skill_id: str):
    """失效**单个技能**相关的缓存（L1 + L2）。

    只会删除：
    - 该技能的 manifest 缓存
    - 命中了该技能的检索缓存（由 :func:`cache_retrieve_result` 登记）

    其它技能的缓存保持不变（之前的实现会清空整个 L1 缓存）。
    """
    manifest_key = _skill_cache_key(skill_id)
    await invalidate_l1(manifest_key)
    await _delete_l2_keys([manifest_key])

    cache_keys = await _pop_skill_cache_keys(skill_id)
    if cache_keys:
        await _invalidate_l1_keys(cache_keys)
        await _delete_l2_keys(cache_keys)


async def invalidate_all_tracked_caches():
    """失效所有已登记的检索缓存（L1 + L2）。

    同样不会 flush 整个 Redis 库，只删除本服务登记过的 key。
    """
    keys = await _tracked_cache_keys()
    await invalidate_l1()
    await _delete_l2_keys(keys)

    lock = _get_lru_lock()
    async with lock:
        _key_to_skill_ids.clear()
        _skill_to_cache_keys.clear()


async def on_skill_changed_async(data: dict):
    """pg_notify 回调（异步版本）：同时失效 L1 与 L2 缓存。

    这是 pg_notify 监听器应该注册的回调（``skillhub.main`` 中注册的就是它）。

    Args:
        data: 通知负载，通常包含 ``{"skill_id": ..., "operation": ...}``
    """
    payload = data or {}
    logger.info("Cache invalidation triggered by pg_notify (async): %s", payload)

    skill_id = payload.get("skill_id")
    if skill_id:
        await invalidate_skill_cache(skill_id)
        return

    # 拿不到 skill_id 时，退化为清理所有已登记的检索缓存
    await invalidate_all_tracked_caches()


def on_skill_changed(data: dict):
    """pg_notify 回调（同步），使用同步版本失效缓存

    保留是为了兼容旧的同步监听器；推荐使用 :func:`on_skill_changed_async`，
    它会同时失效 L1 与 L2。
    """
    logger.info("Cache invalidation triggered by pg_notify: %s", data)
    invalidate_l1_sync()
