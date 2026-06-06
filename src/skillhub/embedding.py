from __future__ import annotations

import logging
import time
from typing import Any

from openai import AsyncOpenAI
from tenacity import retry, stop_after_attempt, wait_exponential

from skillhub.config import get_settings
from skillhub.metrics import CIRCUIT_BREAKER_STATE, EMBEDDING_LATENCY

logger = logging.getLogger(__name__)

_embedding_client: AsyncOpenAI | None = None


def _get_embedding_client() -> AsyncOpenAI:
    global _embedding_client
    if _embedding_client is None:
        settings = get_settings()
        kwargs: dict[str, Any] = {"api_key": settings.openai_api_key}
        if settings.openai_base_url:
            kwargs["base_url"] = settings.openai_base_url
        _embedding_client = AsyncOpenAI(**kwargs)
    return _embedding_client


class EmbeddingCircuitBreaker:
    def __init__(self, threshold: int = 5, timeout: int = 30):
        self.threshold = threshold
        self.timeout = timeout
        self.failure_count = 0
        self.last_failure_time: float = 0
        self.state = "closed"

    def record_success(self):
        self.failure_count = 0
        self.state = "closed"
        CIRCUIT_BREAKER_STATE.labels(service="embedding").set(0)

    def record_failure(self):
        self.failure_count += 1
        self.last_failure_time = time.time()
        if self.failure_count >= self.threshold:
            self.state = "open"
            CIRCUIT_BREAKER_STATE.labels(service="embedding").set(1)
            logger.warning("Embedding circuit breaker OPENED")

    def allow_request(self) -> bool:
        if self.state == "closed":
            return True
        if self.state == "open":
            if time.time() - self.last_failure_time > self.timeout:
                self.state = "half_open"
                CIRCUIT_BREAKER_STATE.labels(service="embedding").set(0.5)
                logger.info("Embedding circuit breaker entering HALF_OPEN")
                return True
            return False
        return True

    def get_state(self) -> dict[str, Any]:
        """获取熔断器状态，用于 Redis 持久化"""
        return {
            "state": self.state,
            "failure_count": self.failure_count,
            "last_failure_time": self.last_failure_time,
        }

    def set_state(self, state: dict[str, Any]) -> None:
        """从字典恢复熔断器状态"""
        self.state = state.get("state", "closed")
        self.failure_count = state.get("failure_count", 0)
        self.last_failure_time = state.get("last_failure_time", 0)
        CIRCUIT_BREAKER_STATE.labels(service="embedding").set(
            {"closed": 0, "half_open": 0.5, "open": 1}.get(self.state, 0)
        )


circuit_breaker = EmbeddingCircuitBreaker()


@retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
async def get_embedding(text: str) -> list[float]:
    if not circuit_breaker.allow_request():
        raise RuntimeError("Embedding service circuit breaker is OPEN")

    start = time.time()
    try:
        client = _get_embedding_client()
        settings = get_settings()
        response = await client.embeddings.create(
            input=[text],
            model=settings.openai_embedding_model,
        )
        embedding = response.data[0].embedding
        circuit_breaker.record_success()
        EMBEDDING_LATENCY.observe(time.time() - start)
        return embedding
    except Exception as e:
        circuit_breaker.record_failure()
        logger.error("Embedding failed: %s", e)
        raise


async def get_embeddings_batch(texts: list[str]) -> list[list[float]]:
    if not circuit_breaker.allow_request():
        raise RuntimeError("Embedding service circuit breaker is OPEN")

    start = time.time()
    try:
        client = _get_embedding_client()
        settings = get_settings()
        response = await client.embeddings.create(
            input=texts,
            model=settings.openai_embedding_model,
        )
        embeddings = [item.embedding for item in response.data]
        circuit_breaker.record_success()
        EMBEDDING_LATENCY.observe(time.time() - start)
        return embeddings
    except Exception as e:
        circuit_breaker.record_failure()
        logger.error("Batch embedding failed: %s", e)
        raise
