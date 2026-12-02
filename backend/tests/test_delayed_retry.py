"""延迟重试 + 指数退避 tests/test_delayed_retry.py（P1-7）。

真 Redis 验 Lua 脚本的原子语义（nack 写入延迟集合、扫回到期重试）。
延迟集合与死信流在测试里用随机后缀隔离，绝不碰生产 key。
"""

import json
import time
import uuid

import pytest

from core import queue as q
from core.queue import (
    nack_message,
    retry_delay_seconds,
    sweep_due_retries,
)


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
        pytest.skip("Redis 不可用，跳过延迟重试测试")
    return r


@pytest.fixture
async def isolated(redis_ok, monkeypatch):
    """把延迟集合 / 死信流 / 目标流换成随机名，跑完清掉。"""
    suffix = uuid.uuid4().hex[:8]
    retry_set = f"test:queue:retry:{suffix}"
    dlq = f"test:queue:dlq:{suffix}"
    dest = f"test:queue:dest:{suffix}"
    src = f"test:queue:src:{suffix}"
    monkeypatch.setattr(q, "RETRY_DELAYED_SET", retry_set)
    monkeypatch.setattr(q, "STREAM_DLQ", dlq)
    await redis_ok.xgroup_create(src, q.CONSUMER_GROUP, id="0", mkstream=True)
    yield {"r": redis_ok, "src": src, "dest": dest, "retry_set": retry_set, "dlq": dlq}
    for key in (src, dest, dlq, retry_set):
        try:
            await redis_ok.delete(key)
        except Exception:
            pass


async def _claim_one(r, src, fields):
    """往源流里放一条消息并认领进 PEL，返回 (msg_id, fields)。"""
    msg_id = await r.xadd(src, fields)
    resp = await r.xreadgroup(
        q.CONSUMER_GROUP, "test-consumer", {src: ">"}, count=1, block=1000
    )
    assert resp, "认领不到消息"
    _, entries = resp[0]
    claimed_id, claimed_fields = entries[0]
    assert claimed_id == msg_id
    return claimed_id, {k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else v for k, v in claimed_fields.items()}


def test_retry_delay_values():
    assert retry_delay_seconds(1) == 30
    assert retry_delay_seconds(2) == 60
    assert retry_delay_seconds(3) == 120
    assert retry_delay_seconds(4) == 240
    assert retry_delay_seconds(5) == 300
    assert retry_delay_seconds(10) == 300


async def test_nack_schedules_delayed_retry(isolated):
    r, src, retry_set = isolated["r"], isolated["src"], isolated["retry_set"]
    fields = {"task_id": "11111111-1111-1111-1111-111111111111", "task_type": "poster", "retries": "0"}
    msg_id, claimed = await _claim_one(r, src, fields)
    before = time.time()
    assert await nack_message(src, msg_id, claimed, "upstream 503") is True
    after = time.time()

    # 在延迟集合里（而非立刻回到低优先级流）
    assert await r.zcard(retry_set) == 1
    member = (await r.zrange(retry_set, 0, 0))[0]
    score = (await r.zrange(retry_set, 0, 0, withscores=True))[0][1]
    assert before + 30 - 1 <= score <= after + 30 + 1
    entry = json.loads(member)
    assert entry["fields"]["retries"] == "1"
    assert entry["fields"]["last_error"] == "upstream 503"
    assert before + 30 - 1 <= float(entry["fields"]["retry_at"]) <= after + 30 + 1
    # 原消息已从源流删掉
    assert await r.xlen(src) == 0


async def test_sweep_reschedules_only_when_due(isolated, monkeypatch):
    r, src, dest, retry_set = isolated["r"], isolated["src"], isolated["dest"], isolated["retry_set"]
    async def fake_get(task_id):
        return {"status": "running"}

    monkeypatch.setattr("repositories.task_repo.get_from_db", fake_get)
    fields = {"task_id": "22222222-2222-2222-2222-222222222222", "task_type": "poster", "retries": "0"}
    msg_id, claimed = await _claim_one(r, src, fields)
    assert await nack_message(src, msg_id, claimed, "boom") is True

    # 未到期：扫回 0 条
    assert await sweep_due_retries(dest_stream=dest) == 0
    assert await r.zcard(retry_set) == 1

    # 把 score 改成过去：扫回 1 条进目标流
    member = (await r.zrange(retry_set, 0, 0))[0]
    await r.zadd(retry_set, {member: time.time() - 1})
    assert await sweep_due_retries(dest_stream=dest) == 1
    assert await r.zcard(retry_set) == 0
    assert await r.xlen(dest) == 1
    entries = await r.xrange(dest, "-", "+")
    got = entries[0][1]
    got = {k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else v for k, v in got.items()}
    assert got["retries"] == "1"
    assert got["task_id"] == "22222222-2222-2222-2222-222222222222"


async def test_sweep_drops_terminal_task(isolated, monkeypatch):
    r, src, dest, retry_set = isolated["r"], isolated["src"], isolated["dest"], isolated["retry_set"]
    async def fake_get(task_id):
        return {"status": "cancelled"}

    monkeypatch.setattr("repositories.task_repo.get_from_db", fake_get)
    fields = {"task_id": "33333333-3333-3333-3333-333333333333", "task_type": "poster", "retries": "1"}
    msg_id, claimed = await _claim_one(r, src, fields)
    assert await nack_message(src, msg_id, claimed, "boom") is True
    member = (await r.zrange(retry_set, 0, 0))[0]
    await r.zadd(retry_set, {member: time.time() - 1})
    assert await sweep_due_retries(dest_stream=dest) == 0
    assert await r.zcard(retry_set) == 0
    assert await r.xlen(dest) == 0


async def test_nack_dlq_after_max_retries(isolated, monkeypatch):
    r, src, dlq, retry_set = isolated["r"], isolated["src"], isolated["dlq"], isolated["retry_set"]
    monkeypatch.setattr("services.error_alert.record_error", lambda *a, **k: None)
    fields = {"task_type": "poster", "retries": "3"}
    msg_id, claimed = await _claim_one(r, src, fields)
    assert await nack_message(src, msg_id, claimed, "still failing") is True
    assert await r.zcard(retry_set) == 0
    assert await r.xlen(dlq) == 1
    entries = await r.xrange(dlq, "-", "+")
    got = entries[0][1]
    got = {k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else v for k, v in got.items()}
    assert got["retries"] == "4"
    assert got["final_error"] == "still failing"
