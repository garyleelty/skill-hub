from __future__ import annotations

import warnings

import pytest

from skillhub.notify import (
    _listeners,
    _on_notify,
    register_listener,
)


@pytest.fixture(autouse=True)
def clear_listeners():
    """每个测试前后清理监听器列表"""
    _listeners.clear()
    yield
    _listeners.clear()


class TestOnNotify:
    """测试 _on_notify 回调处理"""

    def test_on_notify_parses_valid_json_payload(self):
        """当收到有效 JSON payload 时，应正确解析"""
        callback_results = []

        def sync_callback(data):
            callback_results.append(data)

        register_listener(sync_callback)

        _on_notify(
            connection=None,
            pid=12345,
            channel="skills_changes",
            payload='{"skill_id": "test-skill", "operation": "update"}',
        )

        assert len(callback_results) == 1
        assert callback_results[0]["skill_id"] == "test-skill"
        assert callback_results[0]["operation"] == "update"

    def test_on_notify_handles_empty_payload(self):
        """当收到空 payload 时，应处理为默认字典"""
        callback_results = []

        def sync_callback(data):
            callback_results.append(data)

        register_listener(sync_callback)

        _on_notify(
            connection=None,
            pid=12345,
            channel="skills_changes",
            payload="",
        )

        assert len(callback_results) == 1
        assert callback_results[0] == {}

    def test_on_notify_handles_invalid_json(self):
        """当收到无效 JSON 时，应捕获并记录"""
        callback_results = []

        def sync_callback(data):
            callback_results.append(data)

        register_listener(sync_callback)

        _on_notify(
            connection=None,
            pid=12345,
            channel="skills_changes",
            payload="not valid json",
        )

        assert len(callback_results) == 1
        assert callback_results[0]["raw"] == "not valid json"

    @pytest.mark.asyncio
    async def test_on_notify_properly_handles_async_callback(self):
        """当注册异步回调时，应正确执行（不产生警告）"""
        callback_results = []

        async def async_callback(data):
            callback_results.append(data)

        register_listener(async_callback)

        # 使用 warnings 模块捕获运行时警告
        with warnings.catch_warnings(record=True) as caught_warnings:
            warnings.simplefilter("always")
            _on_notify(
                connection=None,
                pid=12345,
                channel="skills_changes",
                payload='{"skill_id": "test-skill"}',
            )

        # 验证没有 RuntimeWarning 关于未等待的协程
        runtime_warnings = [
            w for w in caught_warnings
            if issubclass(w.category, RuntimeWarning)
            and "was never awaited" in str(w.message)
        ]
        assert len(runtime_warnings) == 0, \
            f"Async callback was not properly awaited: {runtime_warnings}"

    def test_on_notify_calls_multiple_listeners(self):
        """当有多个监听器时，应全部调用"""
        results1 = []
        results2 = []

        def callback1(data):
            results1.append(data)

        def callback2(data):
            results2.append(data)

        register_listener(callback1)
        register_listener(callback2)

        _on_notify(
            connection=None,
            pid=12345,
            channel="skills_changes",
            payload='{"skill_id": "test"}',
        )

        assert len(results1) == 1
        assert len(results2) == 1
        assert results1[0] == results2[0]

    def test_on_notify_continues_on_callback_error(self):
        """当某个回调出错时，应继续调用其他回调"""
        results = []

        def error_callback(data):
            raise RuntimeError("Callback error")

        def success_callback(data):
            results.append(data)

        register_listener(error_callback)
        register_listener(success_callback)

        # 不应该抛出异常
        _on_notify(
            connection=None,
            pid=12345,
            channel="skills_changes",
            payload='{"skill_id": "test"}',
        )

        assert len(results) == 1
