"""熔断器原子化 tests/test_circuit_breaker.py（P1-2）。

原子性（半开单探针、失败计数不丢）只有真 Redis 能验，所以这组测试
直接连 settings.REDIS_URL。连不上时自动跳过。测试用服务名带随机后缀，
跑完清理自己的 key，绝不碰生产熔断器的 key。
"""

import asyncio
import time
import uuid

import pytest

from core import circuit_breaker
from core.circuit_breaker import (
    OPEN_TIMEOUT,
    _CIRCUIT_KEY_PREFIX,
    _get_state,
    can_execute,
    record_failure,
    record_success,
)
from core.redis import get_redis


def _svc():
    return f"test-cb-{uuid.uuid4().hex[:8]}"


@pytest.fixture
async def redis_ok():
    """连通性探针。

    注意：core.redis 的客户端是进程级单例，pytest-asyncio 每个测试换
    一个事件循环时，连接池里可能留有上一个循环断掉的连接，ping 会
    偶发失败。失败时重建客户端再试一次，还不通才跳过。
    """
    import core.redis as redis_mod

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
        pytest.skip("Redis 不可用，跳过熔断器测试")
    return r


@pytest.fixture
async def cleanup(redis_ok):
    keys = []

    def track(service):
        keys.append(f"{_CIRCUIT_KEY_PREFIX}{service}")
        return service

    yield track
    if keys:
        await redis_ok.delete(*keys)


async def _force_open(service, age_seconds=OPEN_TIMEOUT + 5):
    r = get_redis()
    key = f"{_CIRCUIT_KEY_PREFIX}{service}"
    await r.hset(
        key,
        mapping={
            "state": "OPEN",
            "failures": 5,
            "opened_at": time.time() - age_seconds,
        },
    )


async def test_closed_allows(redis_ok):
    # 必须带 redis_ok：core.redis 是进程级单例，pytest-asyncio 每个
    # 测试换事件循环时连接池可能留有上一个循环断掉的连接；redis_ok 会
    # 在 ping 失败时重建客户端再试。不带它时顺序跑到这里可能偶发失败。
    service = _svc()
    assert await can_execute(service) is True
    assert (await _get_state(service))["state"] == "CLOSED"


async def test_five_failures_open_breaker(cleanup):
    service = cleanup(_svc())
    for _ in range(5):
        await record_failure(service)
    assert (await _get_state(service))["state"] == "OPEN"
    assert await can_execute(service) is False


async def test_concurrent_failures_not_lost(cleanup):
    service = cleanup(_svc())
    await asyncio.gather(*[record_failure(service) for _ in range(20)])
    state = await _get_state(service)
    assert state["failures"] == 20
    assert state["state"] == "OPEN"


async def test_half_open_single_probe(cleanup):
    service = cleanup(_svc())
    await _force_open(service)
    results = await asyncio.gather(*[can_execute(service) for _ in range(20)])
    assert sum(1 for ok in results if ok) == 1
    assert (await _get_state(service))["state"] == "HALF_OPEN"
    # 租约期内再来一波，谁也别想探
    results = await asyncio.gather(*[can_execute(service) for _ in range(5)])
    assert not any(results)


async def test_probe_success_closes(cleanup):
    service = cleanup(_svc())
    await _force_open(service)
    assert await can_execute(service) is True
    await record_success(service)
    assert (await _get_state(service))["state"] == "CLOSED"
    assert await can_execute(service) is True


async def test_probe_failure_reopens(cleanup):
    service = cleanup(_svc())
    await _force_open(service)
    assert await can_execute(service) is True
    await record_failure(service)
    state = await _get_state(service)
    assert state["state"] == "OPEN"
    assert await can_execute(service) is False


async def test_open_not_yet_expired(cleanup):
    service = cleanup(_svc())
    await _force_open(service, age_seconds=10)
    assert await can_execute(service) is False
    assert (await _get_state(service))["state"] == "OPEN"


async def test_success_in_open_does_not_close(cleanup):
    service = cleanup(_svc())
    await _force_open(service, age_seconds=10)
    await record_success(service)
    assert (await _get_state(service))["state"] == "OPEN"


async def test_success_resets_failure_count(cleanup):
    service = cleanup(_svc())
    for _ in range(3):
        await record_failure(service)
    assert (await _get_state(service))["failures"] == 3
    await record_success(service)
    assert (await _get_state(service))["failures"] == 0
    assert (await _get_state(service))["state"] == "CLOSED"
