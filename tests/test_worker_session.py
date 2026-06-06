from __future__ import annotations


class TestWorkerSession:
    """测试 Worker 中的 session 管理"""

    def test_sync_audit_creates_own_session(self):
        """_sync_audit 应创建自己的 session，而不是使用外部传入的"""
        import inspect

        from skillhub.worker import SkillLoader

        source = inspect.getsource(SkillLoader._sync_audit)

        # 检查是否在内部调用 get_session_factory
        assert "get_session_factory" in source, \
            "_sync_audit should create its own session using get_session_factory"
