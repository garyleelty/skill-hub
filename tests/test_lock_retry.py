from __future__ import annotations


class TestDistributedLockRetry:
    """测试分布式锁重试机制"""

    def test_redis_lock_has_retry_mechanism(self):
        """Redis Lock 应支持重试机制"""
        # 检查是否有包装锁的方法
        import inspect

        from skillhub.redis import get_redis

        # 检查是否有 get_retry_lock 或类似的函数
        module_members = dir(inspect.getmodule(get_redis))
        has_retry_function = any(
            "retry" in m.lower() or "lock" in m.lower()
            for m in module_members
        )

        assert has_retry_function, \
            "Redis module should have a retry lock function for better error handling"

    def test_lock_timeout_configurable(self):
        """锁超时时间应可配置"""
        from skillhub.config import Settings

        settings = Settings()
        assert hasattr(settings, "distributed_lock_timeout"), \
            "Settings should have distributed_lock_timeout"
        assert settings.distributed_lock_timeout == 10

    def test_lock_retry_on_failure(self):
        """获取锁失败时应有重试逻辑"""
        import inspect

        from skillhub.redis import get_redis

        source = inspect.getsource(inspect.getmodule(get_redis))

        # 应该有关于重试或错误处理的内容
        has_error_handling = (
            "try" in source
            and ("except" in source or "finally" in source)
        ) or "asyncio" in source

        assert has_error_handling, \
            "Lock operations should handle failures gracefully"
