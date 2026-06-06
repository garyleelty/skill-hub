from __future__ import annotations

import logging

from prometheus_client import Counter, Gauge, Histogram

logger = logging.getLogger(__name__)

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

DEAD_LETTER_TOTAL = Counter(
    "skillhub_dead_letter_total",
    "Total number of dead letter queue entries",
    ["skill_id"],
)

DEAD_LETTER_ALERT_THRESHOLD = Gauge(
    "skillhub_dead_letter_alert_threshold",
    "Dead letter alert threshold",
)


def send_dead_letter_alert(
    skill_id: str,
    audit_id: str,
    retry_count: int,
    error: str | None = None,
):
    """发送死信队列告警

    Args:
        skill_id: Skill ID
        audit_id: Audit record ID
        retry_count: 重试次数
        error: 最后的错误信息
    """
    DEAD_LETTER_TOTAL.labels(skill_id=skill_id).inc()

    alert_message = (
        f"[SkillHub 告警] 死信队列告警\n"
        f"Skill ID: {skill_id}\n"
        f"Audit ID: {audit_id}\n"
        f"重试次数: {retry_count}\n"
        f"错误: {error or 'N/A'}"
    )

    logger.error(alert_message)

    # TODO: 集成外部告警系统 (如 Slack, PagerDuty, 邮件等)
    # 示例:
    # await send_slack_alert(alert_message)
    # await send_pagerduty_alert(alert_message)
