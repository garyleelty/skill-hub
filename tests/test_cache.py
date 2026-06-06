from __future__ import annotations

import pytest

from skillhub.cache import (
    _cache_key,
    get_from_l1,
    get_from_l1_sync,
    invalidate_l1,
    invalidate_l1_sync,
    set_to_l1,
    set_to_l1_sync,
)


def test_cache_key_deterministic():
    k1 = _cache_key("hello", 3, None)
    k2 = _cache_key("hello", 3, None)
    assert k1 == k2


def test_cache_key_differs_for_different_inputs():
    k1 = _cache_key("hello", 3, None)
    k2 = _cache_key("world", 3, None)
    assert k1 != k2


@pytest.mark.asyncio
async def test_l1_cache_set_get():
    """测试异步版本的 L1 缓存"""
    await invalidate_l1()
    assert await get_from_l1("test_key") is None
    await set_to_l1("test_key", {"data": 42})
    assert await get_from_l1("test_key") == {"data": 42}


@pytest.mark.asyncio
async def test_l1_cache_invalidate():
    """测试异步版本的缓存失效"""
    await set_to_l1("test_key", {"data": 42})
    await invalidate_l1("test_key")
    assert await get_from_l1("test_key") is None


@pytest.mark.asyncio
async def test_l1_cache_clear_all():
    """测试异步版本的缓存清空"""
    await set_to_l1("key1", "val1")
    await set_to_l1("key2", "val2")
    await invalidate_l1()
    assert await get_from_l1("key1") is None
    assert await get_from_l1("key2") is None


def test_l1_cache_sync_set_get():
    """测试同步版本的 L1 缓存（向后兼容）"""
    invalidate_l1_sync()
    assert get_from_l1_sync("test_key") is None
    set_to_l1_sync("test_key", {"data": 42})
    assert get_from_l1_sync("test_key") == {"data": 42}
