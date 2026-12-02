"""用户并发槽原子化 tests/test_user_slot_atomic.py（P1-8）。

真 Redis 验：20 个并发占位只能成功 MAX_USER_ACTIVE_TASKS 个；
prune 口径（已完成任务不占槽、坏 JSON 不占槽）与占位幂等。
"""

import asyncio
import json
import uuid

import pytest

from core.queue import (
    MAX_USER_ACTIVE_TASKS,
    UserConcurrencyExceeded,
    get_user_active_count,
    release_user_slot,
    reserve_user_slot,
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
        pytest.skip("Redis 不可用，跳过并发槽测试")
    return r


@pytest.fixture
async def user_ctx(redis_ok):
    uid = f"test-slot-{uuid.uuid4().hex[:8]}"
    yield {"r": redis_ok, "uid": uid}
    r = redis_ok
    key = f"task:user:{uid}:active"
    members = await r.smembers(key)
    for m in members:
        m = m.decode() if isinstance(m, bytes) else m
        await r.delete(f"task:active_slot:{m}")
        await r.delete(f"task:{m}")
    await r.delete(key)


async def test_concurrent_reserve_never_exceeds_limit(user_ctx):
    r, uid = user_ctx["r"], user_ctx["uid"]
    tids = [f"task-{i:02d}-{uuid.uuid4().hex[:8]}" for i in range(20)]
    results = await asyncio.gather(
        *[reserve_user_slot(uid, t) for t in tids], return_exceptions=True
    )
    ok = sum(1 for x in results if x is None)
    rejected = [x for x in results if isinstance(x, UserConcurrencyExceeded)]
    assert ok == MAX_USER_ACTIVE_TASKS
    assert len(rejected) == 20 - MAX_USER_ACTIVE_TASKS
    assert all(x.current == MAX_USER_ACTIVE_TASKS for x in rejected)
    assert await get_user_active_count(uid) == MAX_USER_ACTIVE_TASKS
    assert await r.scard(f"task:user:{uid}:active") == MAX_USER_ACTIVE_TASKS


async def test_prune_counts_only_active_tasks(user_ctx):
    r, uid = user_ctx["r"], user_ctx["uid"]
    key = f"task:user:{uid}:active"
    # 已完成任务：不占槽，应被 prune 掉
    done = f"done-{uuid.uuid4().hex[:8]}"
    await r.set(f"task:{done}", json.dumps({"status": "completed"}))
    await r.sadd(key, done)
    # 进行中任务：占槽
    running = f"run-{uuid.uuid4().hex[:8]}"
    await r.set(f"task:{running}", json.dumps({"status": "processing"}))
    await r.sadd(key, running)
    # 坏 JSON：不占槽，应被 prune 掉
    broken = f"bad-{uuid.uuid4().hex[:8]}"
    await r.set(f"task:{broken}", "{not json")
    await r.sadd(key, broken)
    # 无 task 行也无 slot key：不占槽
    ghost = f"ghost-{uuid.uuid4().hex[:8]}"
    await r.sadd(key, ghost)

    assert await get_user_active_count(uid) == 1
    members = await r.smembers(key)
    members = {m.decode() if isinstance(m, bytes) else m for m in members}
    assert members == {running}


async def test_reserve_same_task_is_idempotent(user_ctx):
    r, uid = user_ctx["r"], user_ctx["uid"]
    tid = f"once-{uuid.uuid4().hex[:8]}"
    await reserve_user_slot(uid, tid)
    await reserve_user_slot(uid, tid)
    assert await get_user_active_count(uid) == 1
    assert await r.scard(f"task:user:{uid}:active") == 1


async def test_release_frees_slot(user_ctx):
    r, uid = user_ctx["r"], user_ctx["uid"]
    tids = [f"rel-{i}-{uuid.uuid4().hex[:8]}" for i in range(MAX_USER_ACTIVE_TASKS)]
    for t in tids:
        await reserve_user_slot(uid, t)
    with pytest.raises(UserConcurrencyExceeded):
        await reserve_user_slot(uid, f"extra-{uuid.uuid4().hex[:8]}")
    await release_user_slot(uid, tids[0])
    await reserve_user_slot(uid, f"extra-{uuid.uuid4().hex[:8]}")
    assert await get_user_active_count(uid) == MAX_USER_ACTIVE_TASKS
