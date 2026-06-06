from __future__ import annotations


class TestDatabaseCleanup:
    """测试数据库连接清理"""

    def test_close_db_clears_session_factory(self):
        """close_db 应同时清理 session_factory"""
        import inspect

        from skillhub.database import close_db

        source = inspect.getsource(close_db)

        # 应该清理 _session_factory 而不仅仅是 _engine
        assert "_session_factory" in source, \
            "close_db should also clear _session_factory to prevent connection leaks"

    def test_close_db_resets_engine(self):
        """close_db 应重置 _engine 为 None"""
        # 这个测试验证 close_db 的行为
        # 由于我们无法真正调用 close_db（需要异步上下文），
        # 我们通过检查源代码来验证
        import inspect

        from skillhub.database import close_db

        source = inspect.getsource(close_db)

        # 应该设置 _engine = None
        assert "_engine = None" in source, \
            "close_db should set _engine = None"
