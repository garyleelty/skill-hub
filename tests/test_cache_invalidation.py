"""缓存失效回归测试。

覆盖以下真实缺陷：

- ``invalidate_l2()`` 在没有 pattern 时会调用 ``flushdb()``，把整个 Redis 库
  （限流计数器、其它服务的数据）全部清空。
- ``invalidate_skill_cache()`` 会清空整个 L1 缓存，而不是只失效该技能相关的条目。
- 缺少同时失效 L1 / L2 的异步回调 :func:`on_skill_changed_async`。

另外还包含分布式锁的回归测试（``TestDistributedLock``）：旧实现只 ``SET NX EX``
却从不释放锁，一次技能更新会把该技能锁住整个 TTL。
"""

from __future__ import annotations

import time

import pytest

from skillhub import cache as cache_module
from skillhub import redis as redis_module
from skillhub.cache import (
    _cache_key,
    _skill_cache_key,
    cache_retrieve_result,
    get_from_l1,
    get_from_l1_sync,
    get_from_l2,
    invalidate_l2,
    invalidate_skill_cache,
    on_skill_changed,
    on_skill_changed_async,
    set_to_l1,
    set_to_l1_sync,
)
from skillhub.redis import LockAcquisitionError, close_redis, distributed_lock
from skillhub.schemas import InvocationConfig, SkillMatch
from tests.fakes import FakeRedis


class TrackingRedis(FakeRedis):
    """记录 ``flushdb`` 调用次数的 Redis 替身。"""

    def __init__(self):
        super().__init__()
        self.flushdb_calls = 0

    async def flushdb(self) -> bool:
        self.flushdb_calls += 1
        return await super().flushdb()


@pytest.fixture(autouse=True)
def _clean_cache():
    """每个用例前后都清空 L1 缓存与 key<->skill 映射。"""
    cache_module.invalidate_l1_sync()
    cache_module._key_to_skill_ids.clear()
    cache_module._skill_to_cache_keys.clear()
    yield
    cache_module.invalidate_l1_sync()
    cache_module._key_to_skill_ids.clear()
    cache_module._skill_to_cache_keys.clear()


@pytest.fixture
def fake_redis_client(monkeypatch: pytest.MonkeyPatch) -> TrackingRedis:
    fake = TrackingRedis()

    async def _get_redis():
        return fake

    monkeypatch.setattr(cache_module, "get_redis", _get_redis)
    return fake


def _match(skill_id: str) -> SkillMatch:
    return SkillMatch(
        skill_id=skill_id,
        name=f"Skill {skill_id}",
        description="测试用技能",
        similarity_score=0.9,
        invocation=InvocationConfig(type="http", url="https://api.example.com/x"),
        input_schema={"type": "object", "properties": {}},
    )


class TestInvalidateL2:
    """L2（Redis）失效必须精确，绝不能 flushdb。"""

    @pytest.mark.asyncio
    async def test_without_pattern_never_flushes_the_database(
        self, fake_redis_client: TrackingRedis,
    ):
        await fake_redis_client.set("rate_limit:abc", "1")
        await fake_redis_client.set("retrieve:xyz", "2")
        await fake_redis_client.set("other-service:key", "3")

        await invalidate_l2()

        assert fake_redis_client.flushdb_calls == 0, "绝不允许 flushdb"
        assert "rate_limit:abc" in fake_redis_client.data
        assert "retrieve:xyz" in fake_redis_client.data
        assert "other-service:key" in fake_redis_client.data

    @pytest.mark.asyncio
    async def test_with_pattern_deletes_only_matching_keys(
        self, fake_redis_client: TrackingRedis,
    ):
        await fake_redis_client.set("retrieve:a", "1")
        await fake_redis_client.set("retrieve:b", "2")
        await fake_redis_client.set("rate_limit:abc", "3")

        await invalidate_l2("retrieve:*")

        assert "retrieve:a" not in fake_redis_client.data
        assert "retrieve:b" not in fake_redis_client.data
        assert "rate_limit:abc" in fake_redis_client.data
        assert fake_redis_client.flushdb_calls == 0


class TestInvalidateSkillCache:
    """按技能失效必须是精确的。"""

    @pytest.mark.asyncio
    async def test_only_invalidates_the_given_skill(
        self, fake_redis_client: TrackingRedis,
    ):
        await cache_retrieve_result("query-a", 3, None, [_match("skill-a")])
        await cache_retrieve_result("query-b", 3, None, [_match("skill-b")])
        key_a = _cache_key("query-a", 3, None)
        key_b = _cache_key("query-b", 3, None)

        assert await get_from_l1(key_a) is not None
        assert await get_from_l2(key_a) is not None

        await invalidate_skill_cache("skill-a")

        assert await get_from_l1(key_a) is None
        assert await get_from_l2(key_a) is None
        # 其它技能的缓存必须保持不变
        assert await get_from_l1(key_b) is not None
        assert await get_from_l2(key_b) is not None
        assert fake_redis_client.flushdb_calls == 0

    @pytest.mark.asyncio
    async def test_does_not_clear_the_whole_l1_cache(
        self, fake_redis_client: TrackingRedis,
    ):
        await set_to_l1("unrelated-key", {"data": 1})
        await cache_retrieve_result("query-a", 3, None, [_match("skill-a")])
        key_a = _cache_key("query-a", 3, None)

        await invalidate_skill_cache("skill-a")

        assert await get_from_l1("unrelated-key") == {"data": 1}
        assert await get_from_l1(key_a) is None

    @pytest.mark.asyncio
    async def test_invalidates_manifest_key(
        self, fake_redis_client: TrackingRedis,
    ):
        manifest_key = _skill_cache_key("skill-a")
        await set_to_l1(manifest_key, {"name": "A"})
        await fake_redis_client.set(manifest_key, '{"name": "A"}')

        await invalidate_skill_cache("skill-a")

        assert await get_from_l1(manifest_key) is None
        assert await fake_redis_client.get(manifest_key) is None

    @pytest.mark.asyncio
    async def test_unknown_skill_is_a_noop(
        self, fake_redis_client: TrackingRedis,
    ):
        await cache_retrieve_result("query-a", 3, None, [_match("skill-a")])
        key_a = _cache_key("query-a", 3, None)

        await invalidate_skill_cache("skill-unknown")

        assert await get_from_l1(key_a) is not None
        assert await get_from_l2(key_a) is not None

    @pytest.mark.asyncio
    async def test_cache_retrieve_result_registers_skill_mapping(
        self, fake_redis_client: TrackingRedis,
    ):
        await cache_retrieve_result("query-a", 3, None, [_match("skill-a"), _match("skill-b")])
        key = _cache_key("query-a", 3, None)

        assert key in cache_module._skill_to_cache_keys["skill-a"]
        assert key in cache_module._skill_to_cache_keys["skill-b"]


class TestOnSkillChangedAsync:
    """pg_notify 的异步回调必须同时失效 L1 与 L2。"""

    @pytest.mark.asyncio
    async def test_invalidates_l1_and_l2(
        self, fake_redis_client: TrackingRedis,
    ):
        await cache_retrieve_result("query-a", 3, None, [_match("skill-a")])
        key_a = _cache_key("query-a", 3, None)

        await on_skill_changed_async({"skill_id": "skill-a", "operation": "update"})

        assert await get_from_l1(key_a) is None
        assert await get_from_l2(key_a) is None
        assert fake_redis_client.flushdb_calls == 0

    @pytest.mark.asyncio
    async def test_keeps_other_skills_cached(
        self, fake_redis_client: TrackingRedis,
    ):
        await cache_retrieve_result("query-a", 3, None, [_match("skill-a")])
        await cache_retrieve_result("query-b", 3, None, [_match("skill-b")])
        key_b = _cache_key("query-b", 3, None)

        await on_skill_changed_async({"skill_id": "skill-a"})

        assert await get_from_l1(key_b) is not None
        assert await get_from_l2(key_b) is not None

    @pytest.mark.asyncio
    async def test_without_skill_id_clears_tracked_caches_only(
        self, fake_redis_client: TrackingRedis,
    ):
        await cache_retrieve_result("query-a", 3, None, [_match("skill-a")])
        key_a = _cache_key("query-a", 3, None)
        await fake_redis_client.set("rate_limit:abc", "1")

        await on_skill_changed_async({})

        assert await get_from_l1(key_a) is None
        assert await get_from_l2(key_a) is None
        # Redis 中其它业务的数据不受影响
        assert "rate_limit:abc" in fake_redis_client.data
        assert fake_redis_client.flushdb_calls == 0

    @pytest.mark.asyncio
    async def test_tolerates_empty_payload(
        self, fake_redis_client: TrackingRedis,
    ):
        await on_skill_changed_async({})
        await on_skill_changed_async(None)


class TestOnSkillChangedSync:
    """同步回调必须保持向后兼容。"""

    def test_sync_helpers_still_exist(self):
        assert callable(get_from_l1_sync)
        assert callable(set_to_l1_sync)
        assert callable(cache_module.invalidate_l1_sync)

    def test_clears_l1_cache(self):
        set_to_l1_sync("key-a", {"data": 1})
        set_to_l1_sync("key-b", {"data": 2})

        on_skill_changed({"skill_id": "skill-a", "operation": "update"})

        assert get_from_l1_sync("key-a") is None
        assert get_from_l1_sync("key-b") is None


# --------------------------------------------------------------------------- #
# 分布式锁
# --------------------------------------------------------------------------- #
class CountingRedis(FakeRedis):
    """统计 ``lock()`` 调用次数的 Redis 替身。"""

    def __init__(self):
        super().__init__()
        self.lock_calls = 0

    def lock(self, name, timeout=None, **kwargs):
        self.lock_calls += 1
        return super().lock(name, timeout=timeout, **kwargs)


class ClosableRedis(FakeRedis):
    """同时提供 aclose / close 的 Redis 替身。"""

    def __init__(self):
        super().__init__()
        self.aclose_calls = 0
        self.close_calls = 0

    async def aclose(self) -> None:
        self.aclose_calls += 1
        await super().aclose()

    async def close(self) -> None:
        self.close_calls += 1


class LegacyClosableRedis:
    """只有 close() 的旧版 Redis 替身。"""

    def __init__(self):
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1


@pytest.fixture
def counting_redis(monkeypatch: pytest.MonkeyPatch) -> CountingRedis:
    fake = CountingRedis()

    async def _get_redis():
        return fake

    monkeypatch.setattr(redis_module, "get_redis", _get_redis)
    return fake


class TestDistributedLock:
    """分布式锁必须在退出临界区时释放。"""

    @pytest.mark.asyncio
    async def test_lock_key_is_released(self, counting_redis: CountingRedis):
        async with distributed_lock("skill_update_lock:skill-a"):
            assert "lock:skill_update_lock:skill-a" in counting_redis.data

        assert "lock:skill_update_lock:skill-a" not in counting_redis.data

    @pytest.mark.asyncio
    async def test_lock_is_released_when_body_raises(self, counting_redis: CountingRedis):
        with pytest.raises(RuntimeError):
            async with distributed_lock("skill_update_lock:skill-a"):
                raise RuntimeError("boom")

        assert "lock:skill_update_lock:skill-a" not in counting_redis.data

    @pytest.mark.asyncio
    async def test_consecutive_updates_are_not_blocked(self, counting_redis: CountingRedis):
        """一次更新之后，同一个技能必须还能再次拿到锁。"""
        for _ in range(3):
            async with distributed_lock("skill_update_lock:skill-a"):
                pass

        assert "lock:skill_update_lock:skill-a" not in counting_redis.data

    @pytest.mark.asyncio
    async def test_raises_when_lock_cannot_be_acquired(self, counting_redis: CountingRedis):
        """锁被其它实例持有时，重试耗尽后必须抛出 LockAcquisitionError。"""
        await counting_redis.set("lock:skill_update_lock:skill-a", "held")

        with pytest.raises(LockAcquisitionError):
            async with distributed_lock(
                "skill_update_lock:skill-a",
                retry_times=2,
                retry_delay=0.01,
            ):
                pass

    @pytest.mark.asyncio
    async def test_retries_with_exponential_backoff(self, counting_redis: CountingRedis):
        """失败时按重试次数重试，并且退避时间递增。"""
        await counting_redis.set("lock:skill_update_lock:skill-a", "held")

        started = time.monotonic()
        with pytest.raises(LockAcquisitionError):
            async with distributed_lock(
                "skill_update_lock:skill-a",
                retry_times=3,
                retry_delay=0.01,
            ):
                pass
        elapsed = time.monotonic() - started

        assert counting_redis.lock_calls == 3
        # 退避：0.01 + 0.02
        assert elapsed >= 0.03


class TestCloseRedis:
    """关闭连接时优先使用 aclose()。"""

    @pytest.mark.asyncio
    async def test_prefers_aclose(self, monkeypatch: pytest.MonkeyPatch):
        fake = ClosableRedis()
        monkeypatch.setattr(redis_module, "_redis", fake)

        await close_redis()

        assert fake.aclose_calls == 1
        assert fake.close_calls == 0
        assert redis_module._redis is None

    @pytest.mark.asyncio
    async def test_falls_back_to_close(self, monkeypatch: pytest.MonkeyPatch):
        fake = LegacyClosableRedis()
        monkeypatch.setattr(redis_module, "_redis", fake)

        await close_redis()

        assert fake.close_calls == 1
        assert redis_module._redis is None
