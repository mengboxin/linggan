from unittest.mock import AsyncMock

import pytest


class _ConnectionContext:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, exc_type, exc, traceback):
        return None


class _Redis:
    def __init__(self):
        self.ping = AsyncMock()
        # queue_health_snapshot / get_queue_stats 需要的方法（P1-9 后
        # /api/health 不再只返回 redis/database，假 Redis 必须能走完
        # 整个快照流程，否则快照段会退化成固定错误文案）。
        self.xinfo_stream = AsyncMock(return_value={"length": 0})
        self.xpending = AsyncMock(return_value={"pending": 0})
        self.zcard = AsyncMock(return_value=0)
        self.keys = AsyncMock(return_value=[])
        self.get = AsyncMock(return_value=None)
        self.hgetall = AsyncMock(return_value={})


def _expected_queue():
    return {
        "high": {"length": 0, "pending": 0},
        "normal": {"length": 0, "pending": 0},
        "low": {"length": 0, "pending": 0},
        "dlq": {"length": 0, "pending": 0},
        "retry": {"delayed": 0},
    }


@pytest.mark.asyncio
async def test_health_reports_all_dependencies_ready(monkeypatch):
    import main
    from core import queue as queue_mod

    connection = type("Connection", (), {"fetchval": AsyncMock(return_value=1)})()
    fake_redis = _Redis()
    monkeypatch.setattr(main, "get_redis", lambda: fake_redis)
    # get_queue_stats() 用 core.queue 自己的 get_redis 绑定，也要指向假 Redis。
    monkeypatch.setattr(queue_mod, "get_redis", lambda: fake_redis)
    monkeypatch.setattr(main, "acquire", lambda: _ConnectionContext(connection))

    monkeypatch.setattr(
        main,
        "pool_stats",
        lambda: {"ready": True, "size": 2, "idle": 1, "used": 1, "max": 8},
    )

    result = await main.health()

    # P1-9 后 ok 折入 workers_ok：假 Redis 上没有任何 worker 心跳，
    # workers_ok 为 False，所以 ok 也是 False（不是 redis/database 的问题）。
    assert result == {
        "ok": False,
        "redis": True,
        "database": True,
        "db_pool": {"ready": True, "size": 2, "idle": 1, "used": 1, "max": 8},
        "workers_ok": False,
        "queue": _expected_queue(),
        "workers": [],
        "circuit_breakers": [],
        "open_breakers": 0,
    }


@pytest.mark.asyncio
async def test_health_reports_database_outage(monkeypatch):
    import main
    from core import queue as queue_mod

    connection = type("Connection", (), {"fetchval": AsyncMock(side_effect=RuntimeError("database down"))})()
    fake_redis = _Redis()
    monkeypatch.setattr(main, "get_redis", lambda: fake_redis)
    # get_queue_stats() 用 core.queue 自己的 get_redis 绑定，也要指向假 Redis。
    monkeypatch.setattr(queue_mod, "get_redis", lambda: fake_redis)
    monkeypatch.setattr(main, "acquire", lambda: _ConnectionContext(connection))

    monkeypatch.setattr(
        main,
        "pool_stats",
        lambda: {"ready": True, "size": 1, "idle": 0, "used": 1, "max": 8},
    )

    result = await main.health()

    assert result == {
        "ok": False,
        "redis": True,
        "database": False,
        "db_pool": {"ready": True, "size": 1, "idle": 0, "used": 1, "max": 8},
        "workers_ok": False,
        "queue": _expected_queue(),
        "workers": [],
        "circuit_breakers": [],
        "open_breakers": 0,
    }
