"""lifespan fail-fast tests/test_lifespan_fail_fast.py（P1-10）。

关键初始化（DB 连接池 / Redis）失败时，启动必须抛错退出，绝不带病
上线。TestClient 触发真实 lifespan；失败点在启动早期（调度器启动
之前），不影响生产后台作业。
"""

import pytest
from fastapi.testclient import TestClient


async def _boom(*args, **kwargs):
    raise RuntimeError("boom")


async def _noop(*args, **kwargs):
    return None


class _DeadRedis:
    async def ping(self):
        raise RuntimeError("redis down")


def test_db_pool_failure_fails_startup(monkeypatch):
    import main

    monkeypatch.setattr("core.pool.init_pool", _boom)
    with pytest.raises(RuntimeError, match="database pool init failed"):
        with TestClient(main.app):
            pass


def test_redis_failure_fails_startup(monkeypatch):
    import main

    monkeypatch.setattr("core.pool.init_pool", _noop)
    monkeypatch.setattr(main, "get_redis", lambda: _DeadRedis())
    with pytest.raises(RuntimeError, match="redis ping failed"):
        with TestClient(main.app):
            pass
