"""入队失败标 failed + 悬空 pending 清理 tests/test_orphaned_pending.py（P1-11）。

Part A 用 Fake set_failed 验 enqueue 失败路径；Part B 用真 PG + 真
Redis：往生产库插一行 11 分钟前的 pending 测试任务，扫完即删。
"""

import uuid

import pytest

from core import queue as q
from core.queue import (
    QueueCapacityExceeded,
    enqueue,
    sweep_orphaned_pending,
)

TEST_USER_ID = "e2871beb-bcd3-47ad-ab77-1a3c0a145c84"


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
        pytest.skip("Redis 不可用，跳过悬空任务测试")
    return r


@pytest.fixture
async def pg():
    from core.pool import acquire, close_pool, init_pool

    await init_pool()
    yield acquire
    await close_pool()


async def _insert_orphan(acquire, task_id):
    async with acquire() as conn:
        await conn.execute(
            """
            INSERT INTO tasks (id, user_id, type, status, created_at)
            VALUES ($1::uuid, $2::uuid, 'compose', 'pending',
                    NOW() - INTERVAL '11 minutes')
            """,
            task_id,
            TEST_USER_ID,
        )


async def _task_status(acquire, task_id):
    async with acquire() as conn:
        return await conn.fetchval(
            "SELECT status FROM tasks WHERE id = $1::uuid", task_id
        )


async def _delete_task(acquire, task_id):
    async with acquire() as conn:
        await conn.execute("DELETE FROM tasks WHERE id = $1::uuid", task_id)


async def test_enqueue_capacity_failure_marks_failed_and_releases_slot(
    redis_ok, monkeypatch
):
    uid = f"test-enq-{uuid.uuid4().hex[:8]}"
    tid = str(uuid.uuid4())
    calls = []

    async def fake_set_failed(task_id, error):
        calls.append((task_id, error))

    async def boom(*args, **kwargs):
        raise QueueCapacityExceeded(100, 100)

    monkeypatch.setattr(q, "_enqueue_with_capacity", boom)
    monkeypatch.setattr("repositories.task_repo.set_failed", fake_set_failed)
    with pytest.raises(QueueCapacityExceeded):
        await enqueue("test-orphan-type", tid, {"x": 1}, user_id=uid)
    assert calls == [(tid, "当前任务队列已满，请稍后再提交")]
    r = redis_ok
    assert await r.scard(f"task:user:{uid}:active") == 0
    assert not await r.exists(f"task:active_slot:{tid}")


async def test_sweep_marks_orphan_failed(pg, redis_ok, monkeypatch):
    tid = str(uuid.uuid4())
    suffix = uuid.uuid4().hex[:8]
    temp_stream = f"test:queue:src:{suffix}"
    temp_retry = f"test:queue:retry:{suffix}"
    monkeypatch.setattr(q, "_CAPACITY_STREAMS", (temp_stream,))
    monkeypatch.setattr(q, "RETRY_DELAYED_SET", temp_retry)
    await _insert_orphan(pg, tid)
    try:
        # 槽位先占上：扫完应释放
        await redis_ok.sadd(f"task:user:{TEST_USER_ID}:active", tid)
        await redis_ok.set(f"task:active_slot:{tid}", TEST_USER_ID, ex=3600)
        assert await sweep_orphaned_pending() == 1
        assert await _task_status(pg, tid) == "failed"
        assert not await redis_ok.sismember(
            f"task:user:{TEST_USER_ID}:active", tid
        )
        assert not await redis_ok.exists(f"task:active_slot:{tid}")
    finally:
        await _delete_task(pg, tid)
        await redis_ok.delete(temp_stream, temp_retry)


async def test_sweep_skips_task_in_stream(pg, redis_ok, monkeypatch):
    tid = str(uuid.uuid4())
    suffix = uuid.uuid4().hex[:8]
    temp_stream = f"test:queue:src:{suffix}"
    temp_retry = f"test:queue:retry:{suffix}"
    monkeypatch.setattr(q, "_CAPACITY_STREAMS", (temp_stream,))
    monkeypatch.setattr(q, "RETRY_DELAYED_SET", temp_retry)
    await _insert_orphan(pg, tid)
    try:
        await redis_ok.xadd(temp_stream, {"task_id": tid, "task_type": "compose"})
        assert await sweep_orphaned_pending() == 0
        assert await _task_status(pg, tid) == "pending"
    finally:
        await _delete_task(pg, tid)
        await redis_ok.delete(temp_stream, temp_retry)
