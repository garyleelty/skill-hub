from __future__ import annotations

from skillhub.config import Settings, get_settings


class TestQdrantVectorDimension:
    """测试 Qdrant 向量维度配置"""

    def test_vector_dimension_in_settings(self):
        """Settings 应包含向量维度配置"""
        settings = Settings()
        assert hasattr(settings, "qdrant_vector_dimension"), \
            "Settings should have qdrant_vector_dimension"

    def test_vector_dimension_default_value(self):
        """向量维度应有合理的默认值 (1536 for ada-002)"""
        settings = Settings()
        assert settings.qdrant_vector_dimension == 1536

    def test_vector_dimension_from_env(self, monkeypatch):
        """向量维度应能从环境变量覆盖"""
        # 直接使用环境变量
        monkeypatch.setenv("SKILLHUB_QDRANT_VECTOR_DIMENSION", "2048")

        # 清除缓存以重新加载设置
        get_settings.cache_clear()

        settings = get_settings()
        assert settings.qdrant_vector_dimension == 2048


class TestEnsureCollection:
    """测试 ensure_collection 使用配置的维度"""

    def test_ensure_collection_uses_config_dimension(self):
        """ensure_collection 应使用配置中的向量维度"""
        import inspect

        from skillhub.qdrant import ensure_collection

        # 检查 ensure_collection 是否使用配置
        source = inspect.getsource(ensure_collection)

        # 应该引用配置中的维度，而不是硬编码 1536
        assert "qdrant_vector_dimension" in source, \
            "ensure_collection should use config's qdrant_vector_dimension, not hardcoded value"
