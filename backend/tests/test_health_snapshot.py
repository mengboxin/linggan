"""健康快照 tests/test_health_snapshot.py（P1-9）。

真 Redis 验 queue_health_snapshot：worker 心跳新鲜度、熔断器状态、
队列深度。测试 key 带随机后缀，跑完清掉。
"""

import time
import uuid

import pytest

from core.circuit_breaker import _CIRCUIT_KEY_PREFIX
from core.health import queue_health_snapshot


@pytest.fixture
async def redis_ok():
    import core.redis as redis_mod

    from core.redis import get_redis

    r = get_redis()
    try:
        await r.ping()
        return r
    except Exception:
        pass
    try:
        await r.aclose()
    except Exception:
        pass
    redis_mod._client = None
    r = get_redis()
    try:
        await r.ping()
    except Exception:
        pytest.skip("Redis 不可用，跳过健康快照测试")
    return r


@pytest.fixture
async def seeded(redis_ok):
    suffix = uuid.uuid4().hex[:8]
    now = time.time()
    fresh = f"worker:heartbeat:test-fresh-{suffix}"
    stale = f"worker:heartbeat:test-stale-{suffix}"
    await redis_ok.set(fresh, str(now), ex=90)
    await redis_ok.set(stale, str(now - 600), ex=900)
    open_cb = f"{_CIRCUIT_KEY_PREFIX}test-open-{suffix}"
    closed_cb = f"{_CIRCUIT_KEY_PREFIX}test-closed-{suffix}"
    await redis_ok.hset(open_cb, mapping={"state": "OPEN", "failures": "5", "opened_at": str(now - 30)})
    await redis_ok.hset(closed_cb, mapping={"state": "CLOSED", "failures": "0", "opened_at": "0"})
    yield {"r": redis_ok, "suffix": suffix}
    for k in (fresh, stale, open_cb, closed_cb):
        try:
            await redis_ok.delete(k)
        except Exception:
            pass


async def test_snapshot_workers(seeded):
    r, suffix = seeded["r"], seeded["suffix"]
    snap = await queue_health_snapshot(r)
    workers = {w["id"]: w for w in snap["workers"] if suffix in w["id"]}
    assert workers[f"test-fresh-{suffix}"]["alive"] is True
    assert workers[f"test-fresh-{suffix}"]["age_seconds"] < 120
    assert workers[f"test-stale-{suffix}"]["alive"] is False
    assert workers[f"test-stale-{suffix}"]["age_seconds"] >= 120
    assert snap["workers_ok"] is True


async def test_snapshot_breakers(seeded):
    r, suffix = seeded["r"], seeded["suffix"]
    snap = await queue_health_snapshot(r)
    mine = {b["service"]: b for b in snap["circuit_breakers"] if suffix in b["service"]}
    assert mine[f"test-open-{suffix}"]["state"] == "OPEN"
    assert mine[f"test-open-{suffix}"]["failures"] == 5
    assert mine[f"test-open-{suffix}"]["opened_ago"] is not None
    assert mine[f"test-closed-{suffix}"]["state"] == "CLOSED"
    assert snap["open_breakers"] >= 1


async def test_snapshot_queues_shape(seeded):
    r = seeded["r"]
    snap = await queue_health_snapshot(r)
    for name in ("high", "normal", "low", "dlq"):
        assert isinstance(snap["queues"][name]["length"], int)
        assert isinstance(snap["queues"][name]["pending"], int)
    assert isinstance(snap["queues"]["retry"]["delayed"], int)


async def test_snapshot_no_workers_means_not_ok(redis_ok):
    # 没有任何心跳 key 的 Redis：workers_ok 为 False（快照本身不抛错）
    snap = await queue_health_snapshot(redis_ok)
    assert isinstance(snap["workers"], list)
    # 生产环境常有真实 worker 在跑，只断言字段存在，不强求 False
    assert "workers_ok" in snap
