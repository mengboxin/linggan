"""持有者死亡判定 tests/test_holder_dead.py（P1-3）。

旧实现：持有者在消费者列表里、但心跳 key 不存在时只 pass，holder_dead
恒为 False，卡死的 worker 永远判不死，任务最坏卡到执行锁过期。
新规则：心跳缺失或上次心跳超过 120 秒即判死亡。
"""

import time

import pytest

from core.queue import HEARTBEAT_DEAD_SECONDS, _is_holder_dead


class FakeRedis:
    def __init__(self, hb=None, fail=False):
        self.hb = hb
        self.fail = fail

    async def get(self, key):
        if self.fail:
            raise ConnectionError("redis down")
        return self.hb


async def test_no_holder_not_dead():
    assert await _is_holder_dead(FakeRedis(), "", {"w-consumer"}) is False


async def test_holder_not_in_consumer_list_dead():
    assert await _is_holder_dead(FakeRedis(), "gone-consumer", {"w-consumer"}) is True


async def test_missing_heartbeat_dead():
    assert (
        await _is_holder_dead(FakeRedis(hb=None), "w-consumer", {"w-consumer"})
        is True
    )


async def test_fresh_heartbeat_alive():
    hb = str(time.time())
    assert (
        await _is_holder_dead(FakeRedis(hb=hb), "w-consumer", {"w-consumer"})
        is False
    )


async def test_stale_heartbeat_dead():
    hb = str(time.time() - HEARTBEAT_DEAD_SECONDS - 1)
    assert (
        await _is_holder_dead(FakeRedis(hb=hb), "w-consumer", {"w-consumer"})
        is True
    )


async def test_heartbeat_just_inside_window_alive():
    hb = str(time.time() - HEARTBEAT_DEAD_SECONDS + 5)
    assert (
        await _is_holder_dead(FakeRedis(hb=hb), "w-consumer", {"w-consumer"})
        is False
    )


async def test_garbage_heartbeat_dead():
    assert (
        await _is_holder_dead(FakeRedis(hb="not-a-timestamp"), "w-consumer", {"w-consumer"})
        is True
    )


async def test_redis_error_conservative_alive():
    assert (
        await _is_holder_dead(FakeRedis(fail=True), "w-consumer", {"w-consumer"})
        is False
    )
