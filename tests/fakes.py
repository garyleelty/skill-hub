"""测试用轻量替身（fakes）。

本模块提供不依赖外部服务（PostgreSQL / Redis / Qdrant）的测试替身，
使单元测试与 API 冒烟测试可以在纯进程内运行。

- :class:`FakeSession`   —— 模拟 SQLAlchemy ``AsyncSession``（按顺序返回预置结果）
- :class:`FakeRedis`     —— 模拟 ``redis.asyncio.Redis`` 的常用命令与流水线
- :class:`FakeQdrant`    —— 模拟 ``qdrant_client.AsyncQdrantClient``
- :func:`make_skill` / :func:`make_manifest` —— 构造测试数据
"""

from __future__ import annotations

import time
import uuid
from typing import Any


# --------------------------------------------------------------------------- #
# SQLAlchemy AsyncSession
# --------------------------------------------------------------------------- #
class FakeResult:
    """模拟 SQLAlchemy ``Result``。"""

    def __init__(self, rows: list[Any] | None = None):
        self._rows = list(rows or [])

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None

    def scalar_one(self):
        if not self._rows:
            raise AssertionError("scalar_one() called on empty result")
        return self._rows[0]

    def scalars(self):
        return self

    def all(self) -> list[Any]:
        return list(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None

    def one_or_none(self):
        return self._rows[0] if self._rows else None


class FakeSession:
    """模拟 ``AsyncSession``。

    ``execute()`` 按调用顺序依次弹出 ``results`` 中预置的结果；预置结果可以是
    对象列表（``FakeResult`` 会包装它），也可以直接是 ``FakeResult`` 实例。
    """

    def __init__(self, results: list[Any] | None = None):
        self.results = list(results or [])
        self.executed: list[Any] = []
        self.added: list[Any] = []
        self.flushed = 0
        self.committed = 0
        self.rolled_back = 0
        self.closed = False

    async def execute(self, statement: Any) -> FakeResult:
        self.executed.append(statement)
        if not self.results:
            return FakeResult([])
        nxt = self.results.pop(0)
        if isinstance(nxt, FakeResult):
            return nxt
        return FakeResult(nxt)

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        self.flushed += 1

    async def commit(self) -> None:
        self.committed += 1

    async def rollback(self) -> None:
        self.rolled_back += 1

    async def close(self) -> None:
        self.closed = True

    async def __aenter__(self) -> "FakeSession":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()


# --------------------------------------------------------------------------- #
# Redis
# --------------------------------------------------------------------------- #
class FakePipeline:
    """模拟 ``redis.asyncio.client.Pipeline``（事务式命令队列）。"""

    def __init__(self, client: "FakeRedis"):
        self._client = client
        self._commands: list[tuple[str, tuple, dict]] = []

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)

        def _queue(*args: Any, **kwargs: Any) -> "FakePipeline":
            self._commands.append((name, args, kwargs))
            return self

        return _queue

    async def execute(self) -> list[Any]:
        results = []
        for name, args, kwargs in self._commands:
            results.append(await self._client._dispatch(name, *args, **kwargs))
        self._commands.clear()
        return results

    async def __aenter__(self) -> "FakePipeline":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None


class FakeLock:
    """模拟 ``redis.asyncio.Redis.lock()`` 返回的锁对象。"""

    def __init__(self, client: "FakeRedis", name: str, timeout: int | None = None):
        self._client = client
        self.name = name
        self.timeout = timeout
        self.released = False

    async def acquire(self, blocking: bool = True, blocking_timeout: float | None = None) -> bool:
        acquired = await self._client.set(self.name, "locked", nx=True, ex=self.timeout)
        return bool(acquired)

    async def release(self) -> None:
        self.released = True
        self._client.data.pop(self.name, None)

    async def __aenter__(self) -> "FakeLock":
        await self.acquire()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.release()


class FakeRedis:
    """内存版 Redis 替身，覆盖本项目使用到的命令。"""

    def __init__(self):
        self.data: dict[str, str] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        self.published: list[tuple[str, str]] = []
        self.closed = False

    # -- 基础命令 ---------------------------------------------------------- #
    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def set(self, key: str, value: Any, nx: bool = False, ex: int | None = None):
        if nx and key in self.data:
            return None
        self.data[key] = str(value)
        return True

    async def setex(self, key: str, ttl: int, value: Any) -> bool:
        self.data[key] = str(value)
        return True

    async def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            if key in self.data:
                del self.data[key]
                removed += 1
            self.zsets.pop(key, None)
        return removed

    async def flushdb(self) -> bool:
        self.data.clear()
        self.zsets.clear()
        return True

    async def exists(self, *keys: str) -> int:
        return sum(1 for key in keys if key in self.data)

    async def ping(self) -> bool:
        return True

    async def publish(self, channel: str, message: str) -> int:
        self.published.append((channel, message))
        return 1

    async def scan_iter(self, match: str | None = None, count: int | None = None):
        import fnmatch

        for key in list(self.data):
            if match is None or fnmatch.fnmatch(key, match):
                yield key

    async def aclose(self) -> None:
        self.closed = True

    async def close(self) -> None:
        await self.aclose()

    # -- 有序集合 ---------------------------------------------------------- #
    async def zadd(self, key: str, mapping: dict[str, float]) -> int:
        bucket = self.zsets.setdefault(key, {})
        added = 0
        for member, score in mapping.items():
            if member not in bucket:
                added += 1
            bucket[member] = score
        return added

    async def zcard(self, key: str) -> int:
        return len(self.zsets.get(key, {}))

    async def zremrangebyscore(self, key: str, min_: float, max_: float) -> int:
        bucket = self.zsets.get(key, {})
        removed = [m for m, s in bucket.items() if min_ <= s <= max_]
        for member in removed:
            del bucket[member]
        return len(removed)

    async def zremrangebyrank(self, key: str, start: int, end: int) -> int:
        bucket = self.zsets.get(key, {})
        members = sorted(bucket, key=lambda m: bucket[m])[start:end]
        for member in members:
            del bucket[member]
        return len(members)

    async def expire(self, key: str, ttl: int) -> bool:
        return True

    # -- 其它 -------------------------------------------------------------- #
    def pipeline(self, transaction: bool = True) -> FakePipeline:
        return FakePipeline(self)

    def lock(self, name: str, timeout: int | None = None, **kwargs) -> FakeLock:
        return FakeLock(self, name, timeout)

    async def _dispatch(self, name: str, *args: Any, **kwargs: Any):
        return await getattr(self, name)(*args, **kwargs)


# --------------------------------------------------------------------------- #
# Qdrant
# --------------------------------------------------------------------------- #
class FakePoint:
    def __init__(self, point_id: Any, score: float, payload: dict):
        self.id = point_id
        self.score = score
        self.payload = payload


class FakeQueryResponse:
    def __init__(self, points: list[FakePoint]):
        self.points = points


class FakeCollection:
    def __init__(self, name: str):
        self.name = name


class FakeCollections:
    def __init__(self, collections: list[FakeCollection]):
        self.collections = collections


class FakeQdrant:
    """内存版 Qdrant 替身，实现本项目使用到的方法。"""

    def __init__(self, points: list[FakePoint] | None = None):
        self.points: list[FakePoint] = list(points or [])
        self.collections: list[FakeCollection] = []
        self.upserts: list[tuple[str, Any]] = []
        self.deletes: list[tuple[str, Any]] = []
        self.searches: list[dict] = []
        self.closed = False

    async def get_collections(self) -> FakeCollections:
        return FakeCollections(self.collections)

    async def create_collection(self, collection_name: str, **kwargs) -> None:
        self.collections.append(FakeCollection(collection_name))

    async def upsert(self, collection_name: str, points: list[Any]) -> None:
        self.upserts.append((collection_name, points))
        for point in points:
            payload = getattr(point, "payload", None) or {}
            score = 1.0
            for existing in self.points:
                if existing.id == point.id:
                    self.points.remove(existing)
            self.points.append(FakePoint(point.id, score, payload))

    async def delete(self, collection_name: str, points_selector: Any) -> None:
        self.deletes.append((collection_name, points_selector))
        ids = set(getattr(points_selector, "points", []) or [])
        self.points = [p for p in self.points if p.id not in ids]

    async def query_points(self, **kwargs) -> FakeQueryResponse:
        self.searches.append(kwargs)
        limit = kwargs.get("limit", 10)
        return FakeQueryResponse(self.points[:limit])

    async def close(self) -> None:
        self.closed = True


# --------------------------------------------------------------------------- #
# 数据构造
# --------------------------------------------------------------------------- #
def make_manifest(
    name: str = "Weather Query",
    description: str = "查询天气信息",
    trigger_phrases: list[str] | None = None,
    tags: list[str] | None = None,
    url: str = "https://api.example.com/weather",
):
    """构造一个 ``SkillManifest``。"""
    from skillhub.schemas import InvocationConfig, SkillManifest

    return SkillManifest(
        name=name,
        description=description,
        trigger_phrases=trigger_phrases if trigger_phrases is not None else ["今天天气"],
        tags=tags if tags is not None else ["weather"],
        invocation=InvocationConfig(url=url),
        input_schema={"type": "object", "properties": {}},
    )


def make_skill(
    skill_id: str = "weather-query",
    name: str = "Weather Query",
    description: str = "查询天气信息",
    current_version: str = "1.0.0",
    status: str = "active",
    tags: list[str] | None = None,
    trigger_phrases: list[str] | None = None,
):
    """构造一个 ``Skill`` ORM 实例（未落库）。"""
    from skillhub.models import Skill

    return Skill(
        id=uuid.uuid4(),
        skill_id=skill_id,
        name=name,
        description=description,
        trigger_phrases=trigger_phrases if trigger_phrases is not None else ["今天天气"],
        tags=tags if tags is not None else ["weather"],
        invocation_config={"type": "http", "url": "https://api.example.com/weather"},
        input_schema={"type": "object", "properties": {}},
        current_version=current_version,
        description_hash="a" * 64,
        status=status,
    )


def make_version(
    skill_id: str = "weather-query",
    version: str = "1.0.0",
    manifest: dict | None = None,
    status: str = "active",
):
    """构造一个 ``SkillVersion`` ORM 实例（未落库）。"""
    from skillhub.models import SkillVersion

    return SkillVersion(
        id=uuid.uuid4(),
        skill_id=skill_id,
        version=version,
        manifest=manifest
        if manifest is not None
        else {
            "name": "Weather Query",
            "description": "查询天气信息",
            "trigger_phrases": ["今天天气"],
            "tags": ["weather"],
            "invocation": {"type": "http", "url": "https://api.example.com/weather"},
            "input_schema": {"type": "object", "properties": {}},
        },
        status=status,
    )


def make_audit(
    skill_id: str = "weather-query",
    operation_type: str = "create",
    from_version: str | None = None,
    to_version: str = "1.0.0",
    vector_sync_status: str = "synced",
    retry_count: int = 0,
):
    """构造一个 ``SkillUpdateAudit`` ORM 实例（未落库）。"""
    from skillhub.models import SkillUpdateAudit

    return SkillUpdateAudit(
        id=uuid.uuid4(),
        skill_id=skill_id,
        operation_type=operation_type,
        from_version=from_version,
        to_version=to_version,
        operator=None,
        change_reason=None,
        vector_sync_status=vector_sync_status,
        retry_count=retry_count,
    )


def make_feedback(
    skill_id: str = "weather-query",
    request_id: str = "req-1",
    chosen_skill_id: str | None = None,
    execution_success: bool = True,
):
    """构造一个 ``SkillFeedback`` ORM 实例（未落库）。"""
    from skillhub.models import SkillFeedback

    return SkillFeedback(
        id=uuid.uuid4(),
        skill_id=skill_id,
        request_id=request_id,
        chosen_skill_id=chosen_skill_id,
        execution_success=execution_success,
        created_at=time.time(),
    )
