from __future__ import annotations


class TestCacheThreadSafety:
    """测试缓存线程安全"""

    def test_cache_has_async_lock(self):
        """缓存操作应有异步锁保护"""
        import inspect

        from skillhub.cache import _get_lru_cache

        # 检查缓存模块是否有锁相关的代码
        module_source = inspect.getsource(inspect.getmodule(_get_lru_cache))

        # 应该有 asyncio.Lock 或类似的同步机制
        has_lock = (
            "asyncio.Lock" in module_source
            or "Lock()" in module_source
            or "async with" in module_source
        )

        assert has_lock, \
            "Cache operations should be protected with asyncio.Lock for thread safety"
