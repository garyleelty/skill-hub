from __future__ import annotations

from functools import lru_cache

from pydantic import ConfigDict, Field
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    model_config = ConfigDict(env_prefix="SKILLHUB_", env_file=".env")

    app_name: str = "SkillHub"
    debug: bool = False
    environment: str = "development"

    database_url: str = "postgresql+asyncpg://skillhub:skillhub@localhost:5432/skillhub"
    redis_url: str = "redis://localhost:6379/0"
    qdrant_url: str = "http://localhost:6333"
    qdrant_collection: str = "skills"
    qdrant_vector_dimension: int = 1536
    qdrant_api_key: str = ""
    qdrant_timeout_seconds: float = 10.0

    openai_api_key: str = ""
    openai_embedding_model: str = "text-embedding-ada-002"
    openai_base_url: str | None = None
    embedding_timeout_seconds: float = 30.0

    cache_ttl_seconds: int = 60
    lru_cache_max_size: int = 1024
    distributed_lock_timeout: int = 10
    distributed_lock_retry_times: int = 3
    distributed_lock_retry_delay: float = 0.1

    retrieve_default_top_k: int = 3
    retrieve_max_top_k: int = 20

    circuit_breaker_threshold: int = 5
    circuit_breaker_timeout: int = 30

    # 限流配置
    rate_limit_per_minute: int = 100
    rate_limit_burst: int = 20

    # 跨域配置：环境变量使用 JSON 数组格式，例如 ["https://example.com"]
    cors_origins: list[str] = Field(default_factory=lambda: ["*"])
    cors_allow_credentials: bool = False

    # 可选的写入鉴权：设置后 PUT/POST/DELETE 接口需要 X-API-Key 头
    admin_api_key: str = ""

    # 反馈闭环：正向反馈对相似度分数的最大加成
    feedback_boost: float = 0.05

    # 补偿任务：向量同步失败重试间隔（秒）与最大重试次数
    compensation_interval_seconds: int = 30
    compensation_max_retries: int = 3

    # 是否在启动时自动创建 Qdrant collection
    auto_create_collection: bool = True


@lru_cache
def get_settings() -> Settings:
    return Settings()
