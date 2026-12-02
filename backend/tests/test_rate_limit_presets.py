"""限流档位与滑动窗口 tests/test_rate_limit_presets.py（P1-6）。

新增档位：history / history-delete / asset-download / asset-upload /
task-download。窗口行为用 FakeRedis 验滑动窗口语义。
"""

import pytest

from core import rate_limit as rl
from core.rate_limit import RATE_LIMITS, RateLimitExceeded, rate_limit


class FakePipeline:
    def __init__(self, redis):
        self.redis = redis
        self.ops = []

    def zremrangebyscore(self, key, lo, hi):
        self.ops.append(("zrem", key, lo, hi))
        return self

    def zadd(self, key, mapping):
        self.ops.append(("zadd", key, mapping))
        return self

    def zcard(self, key):
        self.ops.append(("zcard", key))
        return self

    def expire(self, key, seconds):
        self.ops.append(("expire", key, seconds))
        return self

    async def execute(self):
        results = []
        for op in self.ops:
            if op[0] == "zrem":
                _, key, lo, hi = op
                s = self.redis.zsets.setdefault(key, {})
                lo_v = float("-inf") if lo == "-inf" else float(lo)
                hi_v = float("inf") if hi == "+inf" else float(hi)
                for m in [m for m, sc in s.items() if lo_v <= sc <= hi_v]:
                    del s[m]
                results.append(0)
            elif op[0] == "zadd":
                _, key, mapping = op
                s = self.redis.zsets.setdefault(key, {})
                s.update(mapping)
                results.append(len(mapping))
            elif op[0] == "zcard":
                results.append(len(self.redis.zsets.get(op[1], {})))
            elif op[0] == "expire":
                results.append(True)
        self.ops = []
        return results


class FakeRedis:
    def __init__(self):
        self.zsets = {}

    def pipeline(self):
        return FakePipeline(self)

    async def zrange(self, key, start, stop, withscores=False):
        items = sorted(self.zsets.get(key, {}).items(), key=lambda kv: kv[1])
        sel = items[start : stop + 1] if stop >= 0 else items[start:]
        if withscores:
            return [(m, sc) for m, sc in sel]
        return [m for m, _ in sel]

    async def zremrangebyscore(self, key, lo, hi):
        s = self.zsets.setdefault(key, {})
        lo_v = float("-inf") if lo == "-inf" else float(lo)
        hi_v = float("inf") if hi == "+inf" else float(hi)
        for m in [m for m, sc in s.items() if lo_v <= sc <= hi_v]:
            del s[m]

    async def zcard(self, key):
        return len(self.zsets.get(key, {}))


@pytest.fixture
def fake_redis(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr(rl, "get_redis", lambda: r)
    return r


def test_new_presets_exist():
    assert RATE_LIMITS["history"] == (60, 60)
    assert RATE_LIMITS["history-delete"] == (10, 60)
    assert RATE_LIMITS["asset-download"] == (30, 60)
    assert RATE_LIMITS["asset-upload"] == (10, 60)
    assert RATE_LIMITS["task-download"] == (10, 60)


async def test_under_limit_passes(fake_redis):
    for _ in range(5):
        assert await rate_limit("u1", "history-delete") >= 1


async def test_over_limit_raises_with_retry_after(fake_redis):
    for _ in range(10):
        await rate_limit("u1", "history-delete")
    with pytest.raises(RateLimitExceeded) as exc:
        await rate_limit("u1", "history-delete")
    assert exc.value.retry_after >= 1
    assert exc.value.limit == 10


async def test_window_slides(fake_redis, monkeypatch):
    import time as time_mod

    now = [1_000_000.0]
    calls = {"n": 0}

    def fake_time():
        # 每次调用推进 1ms：rate_limit 用时间戳字符串做 member，同一
        # member 会被 zadd 覆盖，必须保证每次不同（真实 time.time 天然满足）
        calls["n"] += 1
        return now[0] + calls["n"] * 0.001

    monkeypatch.setattr(time_mod, "time", fake_time)
    for _ in range(10):
        await rate_limit("u1", "history-delete")
    with pytest.raises(RateLimitExceeded):
        await rate_limit("u1", "history-delete")
    # 窗口滑过后恢复
    now[0] += 61
    assert await rate_limit("u1", "history-delete") == 1


async def test_users_are_isolated(fake_redis):
    for _ in range(10):
        await rate_limit("u1", "history-delete")
    assert await rate_limit("u2", "history-delete") == 1
