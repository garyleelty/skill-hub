from __future__ import annotations

from functools import lru_cache

from pydantic import ConfigDict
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

    openai_api_key: str = ""
    openai_embedding_model: str = "text-embedding-ada-002"
    openai_base_url: str | None = None

    cache_ttl_seconds: int = 60
    lru_cache_max_size: int = 1024
    distributed_lock_timeout: int = 10

    retrieve_default_top_k: int = 3
    retrieve_max_top_k: int = 20

    circuit_breaker_threshold: int = 5
    circuit_breaker_timeout: int = 30

    # 限流配置
    rate_limit_per_minute: int = 100
    rate_limit_burst: int = 20


@lru_cache
def get_settings() -> Settings:
    return Settings()
