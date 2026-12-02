"""P2-2: 上游熔断器

当上游服务连续失败时，熔断一段时间，直接返回友好错误，
避免浪费配额和用户等待时间。

状态机：
- CLOSED: 正常，请求通过
- OPEN: 熔断中，直接拒绝
- HALF_OPEN: 试探恢复，只允许一个探针请求通过

原子性（P1-2）：全部状态转移都在 Redis Lua 脚本内一次完成。
旧实现是先 GET 再 SET：半开时多个并发任务会同时放行探针，
失败计数也会因读写竞态丢失。这里用 Lua 保证：
- OPEN -> HALF_OPEN 的转移与探针认领是同一个原子操作；
- HALF_OPEN 下探针带 120 秒租约，租约期内其他任务一律拒绝，
  探针方崩溃也不至于把熔断器卡死；
- 失败计数用 HINCRBY，不丢数；
- 只有半开探针成功才能关闭熔断，OPEN 期间迟到的成功不关闭熔断。
"""

import time
import logging
from typing import Dict
from core.redis import get_redis

logger = logging.getLogger(__name__)

# 熔断配置
FAILURE_THRESHOLD = 5      # 连续失败5次后熔断
OPEN_TIMEOUT = 60          # 熔断60秒
HALF_OPEN_TIMEOUT = 30     # 半开状态试探间隔（保留字段，供管理端展示参考）
PROBE_TIMEOUT = 120        # 半开探针租约：探针方 120s 内无结果，允许下一方重探

_CIRCUIT_KEY_PREFIX = "circuit_breaker:"

# can_execute：返回 1 允许执行，0 拒绝。
_CAN_EXECUTE_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local open_timeout = tonumber(ARGV[2])
local probe_timeout = tonumber(ARGV[3])
local state = redis.call('HGET', key, 'state') or 'CLOSED'
if state == 'CLOSED' then
  return 1
end
if state == 'OPEN' then
  local opened_at = tonumber(redis.call('HGET', key, 'opened_at') or '0')
  if now - opened_at >= open_timeout then
    redis.call('HSET', key, 'state', 'HALF_OPEN', 'probe_at', now)
    redis.call('EXPIRE', key, 300)
    return 1
  end
  return 0
end
-- HALF_OPEN：只有探针租约过期才允许新的探针
local probe_at = tonumber(redis.call('HGET', key, 'probe_at') or '0')
if now - probe_at >= probe_timeout then
  redis.call('HSET', key, 'probe_at', now)
  redis.call('EXPIRE', key, 300)
  return 1
end
return 0
"""

# record_failure：返回 {state, failures, reason}，state 为转移后的状态，
# reason 为 'probe'（半开探针失败）/'threshold'（连续失败达阈值）/''。
_RECORD_FAILURE_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local threshold = tonumber(ARGV[2])
local failures = redis.call('HINCRBY', key, 'failures', 1)
local state = redis.call('HGET', key, 'state') or 'CLOSED'
redis.call('EXPIRE', key, 300)
if state == 'HALF_OPEN' then
  redis.call('HSET', key, 'state', 'OPEN', 'opened_at', now)
  return {'OPEN', failures, 'probe'}
end
if state == 'OPEN' then
  return {'OPEN', failures, ''}
end
if failures >= threshold then
  redis.call('HSET', key, 'state', 'OPEN', 'opened_at', now)
  return {'OPEN', failures, 'threshold'}
end
return {'CLOSED', failures, ''}
"""

# record_success：返回 1 表示由半开探针成功关闭了熔断，0 表示无状态变化。
# OPEN 期间迟到的成功不关闭熔断；CLOSED 下的成功把连续失败计数清零。
_RECORD_SUCCESS_LUA = """
local key = KEYS[1]
local state = redis.call('HGET', key, 'state') or 'CLOSED'
if state == 'HALF_OPEN' then
  redis.call('HSET', key, 'state', 'CLOSED', 'failures', 0, 'probe_at', 0)
  redis.call('EXPIRE', key, 300)
  return 1
end
if state == 'CLOSED' then
  redis.call('HSET', key, 'failures', 0)
  redis.call('EXPIRE', key, 300)
  return 0
end
return 0
"""


async def _get_state(service: str) -> dict:
    """获取熔断器状态（诊断/管理端用）"""
    r = get_redis()
    key = f"{_CIRCUIT_KEY_PREFIX}{service}"
    data = await r.hgetall(key)
    if not data:
        return {"state": "CLOSED", "failures": 0, "opened_at": 0, "probe_at": 0}
    return {
        "state": data.get("state", "CLOSED"),
        "failures": int(data.get("failures", 0)),
        "opened_at": float(data.get("opened_at", 0)),
        "probe_at": float(data.get("probe_at", 0)),
    }


async def can_execute(service: str) -> bool:
    """检查是否可以执行（未熔断）。半开时只放行一个探针。"""
    r = get_redis()
    key = f"{_CIRCUIT_KEY_PREFIX}{service}"
    allowed = await r.eval(
        _CAN_EXECUTE_LUA,
        1,
        key,
        time.time(),
        OPEN_TIMEOUT,
        PROBE_TIMEOUT,
    )
    return bool(allowed)


async def record_success(service: str):
    """记录成功。只有关闭中的半开探针成功才会关闭熔断。"""
    r = get_redis()
    key = f"{_CIRCUIT_KEY_PREFIX}{service}"
    closed = await r.eval(_RECORD_SUCCESS_LUA, 1, key)
    if closed:
        logger.info(f"[circuit] {service} 恢复正常，关闭熔断")


async def record_failure(service: str):
    """记录失败，可能触发熔断。"""
    r = get_redis()
    key = f"{_CIRCUIT_KEY_PREFIX}{service}"
    state, failures, reason = await r.eval(
        _RECORD_FAILURE_LUA,
        1,
        key,
        time.time(),
        FAILURE_THRESHOLD,
    )
    if reason == "threshold":
        logger.warning(f"[circuit] {service} 连续失败 {failures} 次，触发熔断 {OPEN_TIMEOUT}s")
    elif reason == "probe":
        logger.warning(f"[circuit] {service} 半开试探失败，重新熔断")
