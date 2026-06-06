from __future__ import annotations


class TestCircuitBreakerRedis:
    """测试熔断器 Redis 状态共享"""

    def test_circuit_breaker_has_redis_integration(self):
        """熔断器应支持 Redis 状态存储"""

        from skillhub.embedding import EmbeddingCircuitBreaker

        # 检查是否有 Redis 相关的方法或属性
        breaker = EmbeddingCircuitBreaker()
        members = [m for m in dir(breaker) if not m.startswith("_")]

        # 应该有保存/加载状态的方法
        has_state_methods = (
            "save_state" in members
            or "load_state" in members
            or "get_state" in members
            or "set_state" in members
        )

        assert has_state_methods, \
            "Circuit breaker should have methods for Redis state storage"

    def test_circuit_breaker_state_serialization(self):
        """熔断器状态应能序列化为字典"""
        from skillhub.embedding import EmbeddingCircuitBreaker

        breaker = EmbeddingCircuitBreaker(threshold=5, timeout=30)
        breaker.record_failure()
        breaker.record_failure()

        # 应该有获取状态的方法
        assert hasattr(breaker, "get_state"), \
            "Circuit breaker should have get_state method"

        state = breaker.get_state()
        assert isinstance(state, dict), \
            "get_state should return a dictionary"
        assert "state" in state, \
            "State should contain 'state' field"
        assert "failure_count" in state, \
            "State should contain 'failure_count' field"

    def test_circuit_breaker_state_restore(self):
        """熔断器应能从字典恢复状态"""
        from skillhub.embedding import EmbeddingCircuitBreaker

        breaker1 = EmbeddingCircuitBreaker(threshold=5, timeout=30)
        breaker1.record_failure()
        breaker1.record_failure()
        state = breaker1.get_state()

        # 创建新的熔断器实例并恢复状态
        breaker2 = EmbeddingCircuitBreaker(threshold=5, timeout=30)
        assert hasattr(breaker2, "set_state"), \
            "Circuit breaker should have set_state method"

        breaker2.set_state(state)

        # 验证状态已恢复
        assert breaker2.failure_count == breaker1.failure_count, \
            "Failure count should be restored"
        assert breaker2.state == breaker1.state, \
            "State should be restored"
