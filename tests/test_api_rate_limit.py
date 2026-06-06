from __future__ import annotations


class TestAPIRateLimit:
    """测试 API 内部限流保护"""

    def test_middleware_exists(self):
        """应有速率限制中间件"""
        import inspect

        from skillhub import main

        source = inspect.getsource(main)

        # 应该有速率限制相关的代码
        has_rate_limit = (
            "rate_limit" in source.lower()
            or "RateLimit" in source
            or "limiter" in source.lower()
        )

        assert has_rate_limit, \
            "API should have rate limiting middleware"

    def test_rate_limit_configurable(self):
        """限流参数应可配置"""
        from skillhub.config import Settings

        settings = Settings()

        # 应该有限流相关的配置
        has_rate_limit_config = (
            hasattr(settings, "rate_limit_per_minute")
            or hasattr(settings, "rate_limit_per_second")
            or hasattr(settings, "rate_limit_requests")
        )

        assert has_rate_limit_config, \
            "Settings should have rate limit configuration options"
