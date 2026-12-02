"""队列子系统健康快照 core/health.py（P1-9）。

/api/health 与管理端健康页共用的只读快照：队列深度、worker 心跳新鲜度、
熔断器状态。字段均不含用户数据，可随公开的 /api/health 一起返回。
各段独立 try/except：Redis 局部读失败只污染本段，不让健康端点 500。
"""

import logging
import time

from core.circuit_breaker import _CIRCUIT_KEY_PREFIX
from core.queue import HEARTBEAT_DEAD_SECONDS, get_queue_stats

logger = logging.getLogger(__name__)


async def queue_health_snapshot(r) -> dict:
    """返回 {"queues", "workers", "workers_ok", "circuit_breakers", "open_breakers"}。"""
    now = time.time()
    snapshot: dict = {
        "queues": {},
        "workers": [],
        "workers_ok": False,
        "circuit_breakers": [],
        "open_breakers": 0,
    }

    # 1. 队列深度（含待确认数与延迟重试数）
    try:
        snapshot["queues"] = await get_queue_stats()
    except Exception:
        # /api/health 是公开端点：Redis 报错里含连接地址等内部信息，
        # 不能原样返回，详情只记服务端日志。
        logger.exception("队列状态快照失败")
        snapshot["queues"] = {"error": "队列状态暂不可用"}

    # 2. Worker 心跳：每 30 秒写一次、TTL 90 秒；120 秒内（TTL+宽限，
    # 与 P1-3 的 HEARTBEAT_DEAD_SECONDS 同口径）有心跳算存活。
    try:
        keys = await r.keys("worker:heartbeat:*")
        alive = 0
        workers = []
        for k in keys:
            k_str = k.decode() if isinstance(k, bytes) else k
            try:
                ts_raw = await r.get(k)
                ts = float(ts_raw) if ts_raw else 0
            except (TypeError, ValueError):
                ts = 0
            age = now - ts if ts else -1
            is_alive = 0 <= age < HEARTBEAT_DEAD_SECONDS
            alive += 1 if is_alive else 0
            workers.append(
                {
                    "id": k_str.replace("worker:heartbeat:", ""),
                    "last_seen": ts,
                    "age_seconds": round(age, 1) if age >= 0 else -1,
                    "alive": is_alive,
                }
            )
        snapshot["workers"] = workers
        snapshot["workers_ok"] = alive > 0
    except Exception:
        logger.exception("worker 心跳快照失败")
        snapshot["workers"] = {"error": "worker 状态暂不可用"}

    # 3. 熔断器状态
    try:
        cb_keys = await r.keys(f"{_CIRCUIT_KEY_PREFIX}*")
        breakers = []
        for k in cb_keys:
            k_str = k.decode() if isinstance(k, bytes) else k
            data = await r.hgetall(k)
            decoded = {
                kk.decode() if isinstance(kk, bytes) else kk: (
                    vv.decode() if isinstance(vv, bytes) else vv
                )
                for kk, vv in data.items()
            }
            try:
                opened_at = float(decoded.get("opened_at", 0))
            except (TypeError, ValueError):
                opened_at = 0
            try:
                failures = int(decoded.get("failures", 0))
            except (TypeError, ValueError):
                failures = 0
            breakers.append(
                {
                    "service": k_str.replace(_CIRCUIT_KEY_PREFIX, ""),
                    "state": decoded.get("state", "CLOSED"),
                    "failures": failures,
                    "opened_ago": round(now - opened_at, 1) if opened_at else None,
                }
            )
        snapshot["circuit_breakers"] = breakers
        snapshot["open_breakers"] = sum(
            1 for b in breakers if b["state"] == "OPEN"
        )
    except Exception:
        logger.exception("熔断器状态快照失败")
        snapshot["circuit_breakers"] = {"error": "熔断器状态暂不可用"}

    return snapshot
