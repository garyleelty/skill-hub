from __future__ import annotations


class TestDeadLetterAlert:
    """测试死信队列告警机制"""

    def test_worker_has_alert_mechanism(self):
        """Worker 应有死信队列告警机制"""
        import inspect

        from skillhub.worker import SkillLoader

        source = inspect.getsource(SkillLoader)

        # 应该有关于告警的代码
        has_alert = (
            "alert" in source.lower()
            or "notify" in source.lower()
            or "dead_letter" in source
        )

        assert has_alert, \
            "Worker should have dead letter alert mechanism"

    def test_worker_alerts_on_dead_letter(self):
        """Worker 应在产生死信时发送告警"""
        import inspect

        from skillhub.worker import SkillLoader

        source = inspect.getsource(SkillLoader._process_pending_audits)

        # 应该在死信时发送告警
        has_dead_letter_alert = (
            "dead_letter" in source
            and ("alert" in source.lower() or "notify" in source.lower())
        )

        assert has_dead_letter_alert, \
            "Worker should alert when audit moves to dead letter queue"

    def test_alert_metrics_exists(self):
        """应有死信队列相关的指标"""
        import inspect

        from skillhub import metrics

        source = inspect.getsource(metrics)

        # 应该有死信相关的指标
        has_dead_letter_metric = (
            "dead_letter" in source.lower()
            or "deadletter" in source.lower()
        )

        assert has_dead_letter_metric, \
            "Metrics module should have dead letter related metrics"
