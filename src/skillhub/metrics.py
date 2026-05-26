from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

RETRIEVE_QPS = Counter(
    "skillhub_retrieve_qps",
    "Total number of retrieve requests",
)

RETRIEVE_LATENCY = Histogram(
    "skillhub_retrieve_latency_seconds",
    "Retrieve request latency in seconds",
    buckets=[0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0],
)

EMBEDDING_LATENCY = Histogram(
    "skillhub_embedding_latency_seconds",
    "Embedding request latency in seconds",
    buckets=[0.05, 0.1, 0.25, 0.5, 1.0, 2.5],
)

UPDATE_TOTAL = Counter(
    "skillhub_update_total",
    "Total number of skill update operations",
    ["status"],
)

CACHE_HIT_RATE = Gauge(
    "skillhub_cache_hit_rate",
    "Cache hit rate",
    ["level"],
)

CIRCUIT_BREAKER_STATE = Gauge(
    "skillhub_circuit_breaker_state",
    "Circuit breaker state (0=closed, 0.5=half_open, 1=open)",
    ["service"],
)
