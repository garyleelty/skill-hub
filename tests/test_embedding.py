from __future__ import annotations

from skillhub.embedding import EmbeddingCircuitBreaker


def test_circuit_breaker_closed():
    cb = EmbeddingCircuitBreaker(threshold=3, timeout=10)
    assert cb.state == "closed"
    assert cb.allow_request() is True


def test_circuit_breaker_opens_after_threshold():
    cb = EmbeddingCircuitBreaker(threshold=3, timeout=10)
    cb.record_failure()
    cb.record_failure()
    assert cb.state == "closed"
    cb.record_failure()
    assert cb.state == "open"
    assert cb.allow_request() is False


def test_circuit_breaker_resets_on_success():
    cb = EmbeddingCircuitBreaker(threshold=3, timeout=10)
    cb.record_failure()
    cb.record_failure()
    cb.record_success()
    assert cb.state == "closed"
    assert cb.failure_count == 0
