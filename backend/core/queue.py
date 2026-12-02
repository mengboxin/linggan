"""
Redis Streams 消息队列
支持：
  - 多种任务类型（segmentation / generate / layer-edit / inpainting）
  - 优先级队列（high / normal / low）
  - 消费者组（Consumer Group），支持多实例部署
  - 消息确认（ACK）与死信队列（DLQ）
  - 任务重试（最多 3 次）
"""
import json
import os
import time
import uuid
import logging
from typing import Any, Optional

from core.redis import get_redis
from core.config import settings
from core.user_context import get_current_billing_mode

logger = logging.getLogger(__name__)


def _positive_int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default

# ─── 常量 ──────────────────────────────────────────────────────────────────────

STREAM_HIGH   = "queue:high"    # 高优先级流
STREAM_NORMAL = "queue:normal"  # 普通优先级流
STREAM_LOW    = "queue:low"     # 低优先级流
STREAM_DLQ    = "queue:dlq"     # 死信队列

CONSUMER_GROUP = "workers"      # 消费者组名称
MAX_RETRIES    = 3              # 最大重试次数（注意：这是“重试”次数，任务总共
                                # 执行 1 + MAX_RETRIES = 4 次；不要与
                                # orchestrator 的 MAX_SUBTASK_ATTEMPTS 混淆，
                                # 那边是“最多执行 3 次”）
CLAIM_IDLE_MS  = 300_000        # 300 秒（5分钟）未 ACK 则重新分配
# 延迟重试（P1-7）：nack 不再把重试消息立刻放回低优先级流，而是按指数
# 退避写入延迟集合 queue:retry（ZSET，score = retry_at 秒级时间戳），
# 由 worker 的 reclaim 循环（每 60 秒）把到期的消息扫回低优先级流。
# 旧行为是立即重试：上游 503 时几秒内烧光全部重试次数再进死信，
# 既无恢复窗口又放大上游压力；retry_at 字段写了当前时间且无人读取。
RETRY_DELAYED_SET = "queue:retry"
RETRY_BACKOFF_BASE_SECONDS = 30    # 第 1 次重试等 30 秒
RETRY_BACKOFF_MAX_SECONDS = 300    # 封顶 5 分钟
# 死亡 worker 判定：持有者已不存在且 idle 超过此时长 → 直接标记失败+退款，不再等待
DEAD_WORKER_FAIL_MS = 900_000   # 15 分钟
# 心跳死亡判定：worker 每 30 秒写一次心跳、TTL 90 秒；心跳缺失或上次心跳
# 超过此时长，即判持有者死亡（P1-3）。120 秒 = TTL 90 秒 + 30 秒宽限。
HEARTBEAT_DEAD_SECONDS = 120
# 僵尸判定：NO_RECLAIM 类型任务在 Redis 中无状态、无执行锁，且 idle 超过此时长，
# 视为 worker 已死且无人接管 → 标记失败 + ack（绝不重执行，避免重复扣费）
ZOMBIE_IDLE_MS = 3_600_000      # 1 小时
QUEUE_GLOBAL_MAX_ENTRIES = _positive_int_env("QUEUE_GLOBAL_MAX_ENTRIES", 10_000)
TASK_ACTIVE_SLOT_TTL_SECONDS = max(3600, int(settings.TASK_STATE_TTL_SECONDS))
NO_RECLAIM_TASK_TYPES = {"generate", "generate-video"}
LOCKED_RECLAIM_TASK_TYPES = {"poster", "poster-refine", "sci-fig", "sci-fig-refine", "paper-plan", "paper-write"}

_ACK_DELETE_STREAM_MESSAGE_SCRIPT = """
local acknowledged = redis.call('XACK', KEYS[1], ARGV[1], ARGV[2])
if tonumber(acknowledged) == 0 then
    return 0
end
redis.call('XDEL', KEYS[1], ARGV[2])
return 1
"""


def retry_delay_seconds(retries: int) -> int:
    """第 retries 次重试的等待秒数：30 / 60 / 120 / 240 / 300（封顶）秒。"""
    delay = RETRY_BACKOFF_BASE_SECONDS * (2 ** max(retries - 1, 0))
    return min(delay, RETRY_BACKOFF_MAX_SECONDS)


# 延迟重试入队：先写延迟集合，再 ACK 原消息；ACK 失败（已失 PEL 所有权）
# 则把刚写的成员删掉回滚，返回 0。沿用 _MOVE_STREAM_MESSAGE_SCRIPT 的模式。
_SCHEDULE_DELAYED_RETRY_SCRIPT = """
redis.call('ZADD', KEYS[2], ARGV[3], ARGV[4])
local acknowledged = redis.pcall('XACK', KEYS[1], ARGV[1], ARGV[2])
if type(acknowledged) == 'table' and acknowledged.err then
    redis.call('ZREM', KEYS[2], ARGV[4])
    return redis.error_reply(acknowledged.err)
end
if tonumber(acknowledged) == 0 then
    redis.call('ZREM', KEYS[2], ARGV[4])
    return 0
end
redis.call('XDEL', KEYS[1], ARGV[2])
return 1
"""

# 扫回到期重试：成员仍在集合里才 XADD 到目标流并删成员（多 worker 并发
# 扫时，ZSCORE 校验保证同一条只被一个 worker 扫回一次）。
_RESCHEDULE_DUE_RETRY_SCRIPT = """
if redis.call('ZSCORE', KEYS[1], ARGV[1]) == false then
    return 0
end
redis.call('XADD', KEYS[2], '*', unpack(ARGV, 2))
redis.call('ZREM', KEYS[1], ARGV[1])
return 1
"""

_TERMINAL_TASK_STATUSES = frozenset(("completed", "failed", "cancelled"))

_MOVE_STREAM_MESSAGE_SCRIPT = """
local destination_id = redis.call('XADD', KEYS[2], '*', unpack(ARGV, 3))
local acknowledged = redis.pcall('XACK', KEYS[1], ARGV[1], ARGV[2])
if type(acknowledged) == 'table' and acknowledged.err then
    redis.call('XDEL', KEYS[2], destination_id)
    return redis.error_reply(acknowledged.err)
end
if tonumber(acknowledged) == 0 then
    redis.call('XDEL', KEYS[2], destination_id)
    return {0, ''}
end
redis.call('XDEL', KEYS[1], ARGV[2])
return {1, destination_id}
"""

_ENQUEUE_WITH_CAPACITY_SCRIPT = """
local total = 0
for _, stream in ipairs(KEYS) do
    total = total + redis.call('XLEN', stream)
end
if total >= tonumber(ARGV[1]) then
    return {0, tostring(total)}
end
local message_id = redis.call('XADD', ARGV[2], '*', unpack(ARGV, 3))
return {1, message_id}
"""

_CAPACITY_STREAMS = (STREAM_HIGH, STREAM_NORMAL, STREAM_LOW, "queue:image2", "queue:image-heavy")

PRIORITY_MAP = {
    "high":   STREAM_HIGH,
    "normal": STREAM_NORMAL,
    "low":    STREAM_LOW,
}

# 任务类型 → 默认优先级
TASK_PRIORITY = {
    "segmentation": "normal",
    "segmentation-partial": "normal",
    "generate":     "normal",
    "generate-video": "normal",
    "poster":       "normal",
    "poster-refine": "normal",
    "sci-fig":      "normal",
    "sci-fig-refine": "normal",
    "layer-edit":   "normal",
    "touch-replace": "normal",
    "touch-recolor": "normal",
    "touch-remove": "normal",
    "icon-alternatives": "normal",
    "ppt-start": "normal",
    "ppt-confirm-outline-direct": "normal",
    "ppt-confirm-outline-images": "normal",
    "ppt-post-checkpoint": "normal",
    "ppt-slide-render": "normal",
    "ppt-direct-slide-render": "normal",
    "paper-plan": "normal",
    "paper-write": "normal",
    "batch":        "low",
}


def _locked_job_keys(task_type: str, job_id: str) -> tuple[str, str]:
    if task_type.startswith("sci-fig"):
        state_key = f"sci_fig_job:{job_id}"
    elif task_type.startswith("paper"):
        state_key = f"paper_job:{job_id}"
    else:
        state_key = f"poster_job:{job_id}"
    return state_key, f"{state_key}:running"


# ─── 初始化消费者组 ────────────────────────────────────────────────────────────

async def ensure_consumer_groups():
    """确保所有流的消费者组存在（应用启动时调用）"""
    r = get_redis()
    for stream in [STREAM_HIGH, STREAM_NORMAL, STREAM_LOW, STREAM_DLQ]:
        try:
            # MKSTREAM 自动创建流
            await r.xgroup_create(stream, CONSUMER_GROUP, id="0", mkstream=True)
            logger.info(f"[queue] 消费者组已创建: {stream}/{CONSUMER_GROUP}")
        except Exception as e:
            if "BUSYGROUP" in str(e):
                pass  # 已存在，忽略
            else:
                logger.warning(f"[queue] 创建消费者组失败 {stream}: {e}")


async def cleanup_idle_consumer(consumer_name: str) -> None:
    """Remove this worker's consumer metadata only when it owns no pending work."""
    r = get_redis()
    for stream in [STREAM_HIGH, STREAM_NORMAL, STREAM_LOW]:
        try:
            pending = await r.xpending_range(
                stream,
                CONSUMER_GROUP,
                min="-",
                max="+",
                count=1,
                consumername=consumer_name,
            )
            if pending:
                logger.warning(
                    "[queue] 保留仍有 pending 的消费者: stream=%s consumer=%s",
                    stream,
                    consumer_name,
                )
                continue
            await r.xgroup_delconsumer(stream, CONSUMER_GROUP, consumer_name)
        except Exception as e:
            logger.warning(
                "[queue] 清理消费者失败: stream=%s consumer=%s error=%s",
                stream,
                consumer_name,
                e,
            )


# ─── 用户级并发限制（R8.1, R8.2）─────────────────────────────────────────────

MAX_USER_ACTIVE_TASKS = 10  # 每用户最多 10 个活跃任务


class UserConcurrencyExceeded(Exception):
    """用户活跃任务数超过上限"""
    def __init__(self, user_id: str, current: int, limit: int):
        self.user_id = user_id
        self.current = current
        self.limit = limit
        super().__init__(
            f"User {user_id} has {current} active tasks (limit={limit})"
        )


class QueueCapacityExceeded(Exception):
    def __init__(self, current: int, limit: int):
        self.current = current
        self.limit = limit
        super().__init__(f"Global task queue has {current} active entries (limit={limit})")


async def _prune_user_active_slots(user_id: str) -> int:
    """Drop finished, missing, or malformed task ids before counting active work.

    实现复用 _RESERVE_USER_SLOT_SCRIPT（reserve=0）：prune 逻辑只有一份，
    计数口径与占位路径完全一致。
    """
    r = get_redis()
    key = f"task:user:{user_id}:active"
    _, active = await r.eval(
        _RESERVE_USER_SLOT_SCRIPT,
        1,
        key,
        "",
        str(MAX_USER_ACTIVE_TASKS),
        str(TASK_ACTIVE_SLOT_TTL_SECONDS),
        user_id,
        "0",
    )
    return int(active or 0)


# 用户并发槽占位（P1-8）：prune + 计数 + 占位必须在一段 Lua 里原子完成。
# 旧代码是 check-then-set：两个并发请求可以同时看到 9 个活跃任务、
# 同时 SADD，最终 11 个任务在线，突破上限 10。
# KEYS[1] = task:user:{uid}:active（SET）
# ARGV[1] = task_id，ARGV[2] = 上限，ARGV[3] = TTL 秒，
# ARGV[4] = user_id，ARGV[5] = "1" 占位 / "0" 只 prune+计数
# 返回 {是否成功, 活跃数}；占位模式下成功时活跃数含本次。
_RESERVE_USER_SLOT_SCRIPT = """
local members = redis.call('SMEMBERS', KEYS[1])
local active = 0
local stale = {}
local already_active = 0
for _, member in ipairs(members) do
    local raw = redis.call('GET', 'task:' .. member)
    local is_active = 0
    if raw then
        local ok, task = pcall(cjson.decode, raw)
        if ok and type(task) == 'table'
            and (task.status == 'pending' or task.status == 'processing') then
            is_active = 1
        end
    else
        if redis.call('EXISTS', 'task:active_slot:' .. member) == 1 then
            is_active = 1
        end
    end
    if is_active == 1 then
        active = active + 1
        if member == ARGV[1] then
            already_active = 1
        end
    else
        table.insert(stale, member)
    end
end
if #stale > 0 then
    redis.call('SREM', KEYS[1], unpack(stale))
end
if tonumber(ARGV[5]) == 0 then
    return {1, active}
end
if already_active == 1 then
    redis.call('SET', 'task:active_slot:' .. ARGV[1], ARGV[4], 'EX', ARGV[3])
    redis.call('EXPIRE', KEYS[1], ARGV[3])
    return {1, active}
end
if active >= tonumber(ARGV[2]) then
    return {0, active}
end
redis.call('SADD', KEYS[1], ARGV[1])
redis.call('SET', 'task:active_slot:' .. ARGV[1], ARGV[4], 'EX', ARGV[3])
redis.call('EXPIRE', KEYS[1], ARGV[3])
return {1, active + 1}
"""


async def reserve_user_slot(user_id: str, task_id: str) -> None:
    """
    检查并预留用户活跃任务槽位。

    如果用户活跃任务数 >= MAX_USER_ACTIVE_TASKS，抛出 UserConcurrencyExceeded。
    否则将 task_id 加入用户活跃集合。

    原子性（P1-8）：prune + 计数 + 占位在一段 Lua 里完成，同一用户
    的并发入队不会突破上限；同一 task_id 重复占位是幂等的（不重复计数）。

    Redis key: task:user:{uid}:active (SET)
    """
    r = get_redis()
    key = f"task:user:{user_id}:active"

    ok, current = await r.eval(
        _RESERVE_USER_SLOT_SCRIPT,
        1,
        key,
        task_id,
        str(MAX_USER_ACTIVE_TASKS),
        str(TASK_ACTIVE_SLOT_TTL_SECONDS),
        user_id,
        "1",
    )
    if not int(ok or 0):
        raise UserConcurrencyExceeded(user_id, int(current or 0), MAX_USER_ACTIVE_TASKS)
    logger.debug(f"[queue] reserve_user_slot: user={user_id} task={task_id} active={current}")


async def release_user_slot(user_id: str, task_id: str) -> None:
    """
    释放用户活跃任务槽位（任务完成/失败/取消时调用）。

    从 task:user:{uid}:active 集合中移除 task_id。
    """
    r = get_redis()
    key = f"task:user:{user_id}:active"
    await r.srem(key, task_id)
    await r.delete(f"task:active_slot:{task_id}")
    logger.debug(f"[queue] release_user_slot: user={user_id} task={task_id}")


async def get_user_active_count(user_id: str) -> int:
    """获取用户当前活跃任务数"""
    return await _prune_user_active_slots(user_id)


async def _enqueue_with_capacity(r, stream: str, message: dict) -> str:
    result = await r.eval(
        _ENQUEUE_WITH_CAPACITY_SCRIPT,
        len(_CAPACITY_STREAMS),
        *_CAPACITY_STREAMS,
        QUEUE_GLOBAL_MAX_ENTRIES,
        stream,
        *_message_values(message),
    )
    accepted = bool(result and int(result[0] or 0) > 0)
    if not accepted:
        current = int(result[1] or 0) if result and len(result) > 1 else QUEUE_GLOBAL_MAX_ENTRIES
        raise QueueCapacityExceeded(current, QUEUE_GLOBAL_MAX_ENTRIES)
    return str(result[1])


# ─── 入队 ──────────────────────────────────────────────────────────────────────

async def enqueue(
    task_type: str,
    task_id: str,
    payload: dict[str, Any],
    priority: Optional[str] = None,
    user_id: Optional[str] = None,
) -> str:
    """
    将任务推入消息队列。
    如果提供了 user_id，会先检查并发限制（R8.1）。
    返回 Redis Stream 消息 ID。
    """
    r = get_redis()

    # 用户并发限制检查（R8.1）
    slot_reserved = False
    if user_id:
        await reserve_user_slot(user_id, task_id)
        slot_reserved = True

    p = priority or TASK_PRIORITY.get(task_type, "normal")
    stream = PRIORITY_MAP.get(p, STREAM_NORMAL)

    message = {
        "task_id":   task_id,
        "task_type": task_type,
        "payload":   json.dumps(payload, ensure_ascii=False),
        "enqueue_at": str(time.time()),
        "retries":   "0",
    }
    if user_id:
        message["user_id"] = user_id
    billing_mode = get_current_billing_mode()
    if billing_mode:
        message["billing_mode"] = billing_mode

    execution_target = ""
    if _should_use_go_image_heavy_worker(task_type, payload):
        execution_target = "go-image-heavy"
    elif _should_use_go_image2_worker(task_type, payload):
        execution_target = "go-image2"
    try:
        if execution_target or _should_use_go_control_plane(task_type):
            try:
                msg_id = await _enqueue_via_go_control_plane(
                    task_id=task_id,
                    task_type=task_type,
                    user_id=user_id or "",
                    priority=p,
                    payload=payload,
                    billing_mode=billing_mode or "",
                    execution_target=execution_target,
                )
            except _GoControlPlaneUnavailable as e:
                # Go 控制平面不可用（连接失败/超时/5xx）：回退到 Python 原生入队，保证提交可用性
                logger.warning(
                    f"[queue] Go control plane 不可用，回退原生入队: task_id={task_id} error={e}"
                )
                msg_id = await _enqueue_with_capacity(r, stream, message)
        else:
            msg_id = await _enqueue_with_capacity(r, stream, message)
    except Exception as e:
        if slot_reserved and user_id:
            await release_user_slot(user_id, task_id)
        # 入队失败：任务行仍是 pending 且永远不会被执行（P1-11）。
        # 必须标 failed，否则用户看到的任务一直卡在“排队中”，积分预留
        # 也不退。set_failed 走终态转移，会触发退款；失败本身只记日志，
        # 不能掩盖原始入队异常。悬空兜底见 sweep_orphaned_pending。
        try:
            import repositories.task_repo as task_repo

            if isinstance(e, QueueCapacityExceeded):
                message = "当前任务队列已满，请稍后再提交"
            else:
                message = "任务提交失败，请稍后重试"
            await task_repo.set_failed(task_id, message)
        except Exception as mark_error:
            logger.error(f"[queue] 入队失败后标记任务失败异常: task_id={task_id} {mark_error}")
        raise
    logger.info(f"[queue] 入队: task_id={task_id} type={task_type} priority={p} msg_id={msg_id}")
    return msg_id


class _GoControlPlaneUnavailable(RuntimeError):
    """Go 控制平面不可用（网络/超时/5xx），调用方可回退到原生入队。"""


def _should_use_go_control_plane(task_type: str) -> bool:
    enabled_types = {
        value.strip()
        for value in settings.GO_CONTROL_PLANE_TASK_TYPES.split(",")
        if value.strip()
    }
    return bool(settings.GO_CONTROL_PLANE_URL and task_type in enabled_types)


def _should_use_go_image2_worker(task_type: str, payload: dict[str, Any]) -> bool:
    """Route only the first safe image2 slice to Go's dedicated stream.

    This is deliberately stricter than the generic control-plane switch. The
    Python and Go consumers must never share a stream for upstream image calls,
    and the Go processor currently owns one direct image2 call only.
    """
    if not (
        settings.GO_IMAGE2_WORKER_ENABLED
        and settings.GO_CONTROL_PLANE_URL
        and settings.GO_CONTROL_PLANE_SHARED_SECRET
        and task_type == "generate"
        and isinstance(payload, dict)
    ):
        return False

    params = payload.get("params")
    if not isinstance(params, dict):
        return False
    source = str(params.get("source") or "").strip()
    if not source.endswith("image2_shortcut"):
        return False
    try:
        output_count = int(params.get("n") or 1)
    except (TypeError, ValueError):
        return False
    if output_count != 1:
        return False
    if payload.get("llm_model_id") or payload.get("vision_model_id"):
        return False
    visual_review = params.get("enable_visual_review")
    if visual_review is True or str(visual_review).strip().lower() == "true":
        return False

    # A non-empty legacy field means the request still contains raw input data
    # and must stay with Python until the storage migration is complete.
    legacy_inputs = payload.get("images_bytes_b64")
    if legacy_inputs or payload.get("image_bytes") or payload.get("image_base64") or payload.get("image_b64"):
        return False
    references = payload.get("image_assets")
    return references is None or isinstance(references, list)


def _should_use_go_image_heavy_worker(task_type: str, payload: dict[str, Any]) -> bool:
    """Route only asset-backed Flux Fill edits to the isolated Go worker.

    Remove stays on Python because its LaMa -> SDXL fallback is provider
    specific. Icon alternatives also fan out four calls and keep their
    palette-analysis contract in Python.
    """
    if not (
        settings.GO_IMAGE_HEAVY_WORKER_ENABLED
        and settings.GO_CONTROL_PLANE_URL
        and settings.GO_CONTROL_PLANE_SHARED_SECRET
        and task_type in {"touch-replace", "touch-recolor"}
        and isinstance(payload, dict)
    ):
        return False
    if payload.get("image_bytes") or payload.get("mask_bytes"):
        return False
    image_asset = payload.get("image_asset")
    mask_asset = payload.get("mask_asset")
    if not isinstance(image_asset, dict) or not isinstance(mask_asset, dict):
        return False
    image_key = str(image_asset.get("key") or "").strip()
    mask_key = str(mask_asset.get("key") or "").strip()
    if not image_key or not mask_key or "://" in image_key or "://" in mask_key:
        return False
    return True


async def _enqueue_via_go_control_plane(
    *,
    task_id: str,
    task_type: str,
    user_id: str,
    priority: str,
    payload: dict[str, Any],
    billing_mode: str,
    execution_target: str = "",
) -> str:
    """Send a compact, asset-reference-only job through the Go control plane."""
    if not settings.GO_CONTROL_PLANE_SHARED_SECRET:
        raise RuntimeError("GO_CONTROL_PLANE_SHARED_SECRET is required when GO_CONTROL_PLANE_URL is set")
    import httpx

    request_payload = {
        "task_id": task_id,
        "task_type": task_type,
        "user_id": user_id,
        "priority": priority,
        "billing_mode": billing_mode,
        "payload": payload,
    }
    if execution_target:
        request_payload["execution_target"] = execution_target
    timeout = httpx.Timeout(10.0, connect=3.0)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                f"{settings.GO_CONTROL_PLANE_URL}/internal/v1/jobs",
                headers={"X-Control-Plane-Secret": settings.GO_CONTROL_PLANE_SHARED_SECRET},
                json=request_payload,
            )
    except (httpx.ConnectError, httpx.TimeoutException) as e:
        raise _GoControlPlaneUnavailable(f"连接失败: {e}") from e
    except Exception as e:
        raise _GoControlPlaneUnavailable(f"请求异常: {e}") from e
    if response.status_code == 503:
        try:
            error_code = str((response.json() or {}).get("error") or "").strip().lower()
        except Exception:
            error_code = ""
        if error_code == "queue is temporarily full":
            raise QueueCapacityExceeded(
                QUEUE_GLOBAL_MAX_ENTRIES,
                QUEUE_GLOBAL_MAX_ENTRIES,
            )
        raise _GoControlPlaneUnavailable(f"Go 返回 503: {error_code or 'service unavailable'}")
    if response.status_code >= 500:
        raise _GoControlPlaneUnavailable(f"Go 返回 {response.status_code}")
    if response.status_code != 202:
        raise RuntimeError(f"Go control plane rejected job: status={response.status_code}")
    body = response.json()
    message_id = str(body.get("message_id") or "")
    if not message_id:
        raise RuntimeError("Go control plane did not return a Redis message id")
    return message_id


# ─── 读取待处理消息 ────────────────────────────────────────────────────────────

async def read_messages(
    consumer_name: str,
    count: int = 5,
    block_ms: int = 2000,
) -> list[tuple[str, str, dict]]:
    """
    从高→普通→低优先级依次读取消息。
    返回 [(stream, msg_id, fields), ...]
    """
    r = get_redis()
    results = []

    # 按优先级顺序读取
    for stream in [STREAM_HIGH, STREAM_NORMAL, STREAM_LOW]:
        try:
            entries = await r.xreadgroup(
                groupname=CONSUMER_GROUP,
                consumername=consumer_name,
                streams={stream: ">"},  # ">" 表示只读取未分配的新消息
                count=count,
                block=block_ms if not results else 0,  # 有消息时不阻塞
            )
            if entries:
                for stream_name, messages in entries:
                    for msg_id, fields in messages:
                        results.append((stream_name, msg_id, fields))
                if results:
                    break  # 高优先级有消息就不读低优先级
        except Exception as e:
            logger.error(f"[queue] 读取消息失败 {stream}: {e}")

    return results


# ─── 确认消息 ──────────────────────────────────────────────────────────────────

async def ack_message(stream: str, msg_id: str) -> bool:
    """Acknowledge and then remove one terminal stream entry."""
    r = get_redis()
    try:
        acknowledged = int(await r.eval(
            _ACK_DELETE_STREAM_MESSAGE_SCRIPT,
            1,
            stream,
            CONSUMER_GROUP,
            msg_id,
        ) or 0)
        if acknowledged <= 0:
            logger.warning(f"[queue] ACK did not own pending entry: stream={stream} msg_id={msg_id}")
            return False
        logger.debug(f"[queue] ACK: stream={stream} msg_id={msg_id}")
        return True
    except Exception as e:
        logger.error(f"[queue] ACK 失败: {e}")
        return False


def _message_values(message: dict) -> list[str]:
    values: list[str] = []
    for key, value in message.items():
        values.extend((str(key), "" if value is None else str(value)))
    return values


async def _move_message(r, source_stream: str, destination_stream: str, msg_id: str, message: dict) -> bool:
    result = await r.eval(
        _MOVE_STREAM_MESSAGE_SCRIPT,
        2,
        source_stream,
        destination_stream,
        CONSUMER_GROUP,
        msg_id,
        *_message_values(message),
    )
    return bool(result and int(result[0] or 0) > 0)


# ─── 重试或移入死信队列 ────────────────────────────────────────────────────────

async def nack_message(stream: str, msg_id: str, fields: dict, error: str) -> bool:
    """
    处理失败的消息：
    - 失败后重试计数 ≤ MAX_RETRIES 时重新入队（即最多重试 3 次、
      总执行 4 次：1 次首次执行 + 3 次重试；见 38 行常量注释）。
      注意不要与 services/agents/orchestrator.py 的 MAX_SUBTASK_ATTEMPTS
      混淆——那边同名常量已被改名，因为它表示“最多执行 3 次”
      （重试 2 次），语义与这里不同。
    - 超过重试次数：移入死信队列 + 标记任务失败
    """
    r = get_redis()
    retries = int(fields.get("retries", "0")) + 1

    if retries <= MAX_RETRIES:
        # 延迟重试：按指数退避写入延迟集合，到期后由 sweep 扫回低优先级流。
        # retry_at 写的是未来的时间戳（旧代码写当前时间且无人读取，是死字段）。
        delay = retry_delay_seconds(retries)
        retry_at = time.time() + delay
        message = {
            **fields,
            "retries": str(retries),
            "last_error": error[:500],
            "retry_at": str(retry_at),
        }
        member = json.dumps(
            {"stream": stream, "msg_id": msg_id, "fields": message},
            ensure_ascii=False,
        )
        scheduled = await r.eval(
            _SCHEDULE_DELAYED_RETRY_SCRIPT,
            2,
            stream,
            RETRY_DELAYED_SET,
            CONSUMER_GROUP,
            msg_id,
            str(retry_at),
            member,
        )
        if not scheduled:
            logger.warning(f"[queue] retry schedule lost PEL ownership: stream={stream} msg_id={msg_id}")
            return False
        logger.warning(
            f"[queue] 延迟重试 {retries}/{MAX_RETRIES}（{delay}s 后）: "
            f"task_id={fields.get('task_id')} error={error[:100]}"
        )
    else:
        # 移入死信队列
        dlq_message = {
            **fields,
            "retries": str(retries),
            "final_error": error[:500],
            "failed_at": str(time.time()),
            "original_stream": stream,
        }
        if not await _move_message(r, stream, STREAM_DLQ, msg_id, dlq_message):
            logger.warning(f"[queue] DLQ move lost PEL ownership: stream={stream} msg_id={msg_id}")
            return False

        # 关键：标记任务为失败状态（释放积分预留 + 通知用户）
        task_id = fields.get("task_id")
        if task_id:
            try:
                import repositories.task_repo as task_repo
                await task_repo.set_failed(
                    task_id,
                    f"任务重试 {MAX_RETRIES} 次后仍失败：{error[:200]}",
                )
            except Exception as e:
                logger.error(f"[queue] DLQ 标记任务失败异常: task_id={task_id} {e}")

        # DLQ 告警：接入统一错误告警，避免死信无人知晓
        try:
            from services.error_alert import record_error
            await record_error(
                f"queue:dlq:{fields.get('task_type', 'unknown')}",
                500,
                f"task_id={task_id} error={error[:200]}",
            )
        except Exception as e:
            logger.warning(f"[queue] DLQ 告警发送失败: {e}")

        user_id = fields.get("user_id")
        if task_id and user_id:
            try:
                await release_user_slot(str(user_id), task_id)
            except Exception as e:
                logger.error(f"[queue] DLQ release user slot failed: task_id={task_id} user={user_id} {e}")

        if user_id:
            try:
                payload = json.loads(fields.get("payload") or "{}")
                if isinstance(payload, dict):
                    from services import queue_assets

                    await queue_assets.release_consumed_queue_inputs(
                        user_id=str(user_id),
                        payload=payload,
                    )
            except Exception as e:
                logger.warning(
                    "[queue] DLQ queue input cleanup scheduling failed task_id=%s error=%s",
                    task_id,
                    e,
                )

        logger.error(
            f"[queue] 死信队列: task_id={fields.get('task_id')} "
            f"retries={retries} error={error[:100]}"
        )
    return True


async def sweep_due_retries(limit: int = 100, dest_stream: str = STREAM_LOW) -> int:
    """把延迟集合里已到期的重试消息扫回目标流（默认低优先级流）。

    由 worker 的 reclaim 循环每 60 秒调用一次。到期判定以 ZSET score
    （retry_at）为准；终态任务（completed/failed/cancelled）的重试直接
    丢弃——任务在等待期间可能已被取消或由其他路径标记失败，扫回重跑
    会重复扣费/重复出图。任务行读不到（DB 异常或已删）时 fail-open
    照常扫回：worker 消费端会再次失败并走 nack/DLQ 收敛，不会死循环。
    返回实际扫回的条数。
    """
    r = get_redis()
    now = time.time()
    members = await r.zrangebyscore(RETRY_DELAYED_SET, "-inf", now, start=0, num=limit)
    rescheduled = 0
    for member in members:
        try:
            entry = json.loads(member)
            fields = entry["fields"]
        except Exception:
            logger.error(f"[queue] 延迟重试成员损坏，已丢弃: {member[:200]}")
            await r.zrem(RETRY_DELAYED_SET, member)
            continue
        task_id = fields.get("task_id")
        if task_id:
            try:
                import repositories.task_repo as task_repo

                task = await task_repo.get_from_db(str(task_id))
            except Exception as e:
                logger.warning(f"[queue] 扫回重试读任务状态异常，仍扫回: task_id={task_id} {e}")
                task = None
            if task is not None and task.get("status") in _TERMINAL_TASK_STATUSES:
                logger.info(f"[queue] 延迟重试已终态，丢弃: task_id={task_id} status={task.get('status')}")
                await r.zrem(RETRY_DELAYED_SET, member)
                continue
        moved = await r.eval(
            _RESCHEDULE_DUE_RETRY_SCRIPT,
            2,
            RETRY_DELAYED_SET,
            dest_stream,
            member,
            *_message_values(fields),
        )
        if moved:
            rescheduled += 1
    if rescheduled:
        logger.info(f"[queue] 扫回 {rescheduled} 条到期重试 -> {dest_stream}")
    return rescheduled


# ─── 悬空 pending 任务清理（P1-11）───────────────────────────────────────────

ORPHANED_PENDING_MIN_AGE_SECONDS = 600  # 任务创建超 10 分钟仍 pending 才扫
ORPHANED_PENDING_BATCH = 100
_STREAM_SCAN_LIMIT = 5000  # 每流最多扫 5000 条；超限则放弃本轮


async def sweep_orphaned_pending(
    limit: int = ORPHANED_PENDING_BATCH,
    min_age_seconds: int = ORPHANED_PENDING_MIN_AGE_SECONDS,
) -> int:
    """把悬空的 pending 任务标 failed（退款 + 释放槽位）。

    悬空 = 任务行已建（status pending）但消息从未进入任何队列流：
    入队失败时 set_failed 本身也失败、或 API 在建行与入队之间崩溃。
    判定必须有完整证据才动手：
    1. 先查 PG：超时的 pending 任务；没有就直接返回，不扫流；
    2. 再扫全部 5 条容量流（Go 控制平面入队最终也落 Redis 流）与延迟
       重试集合，收集已知 task_id；任一流超限（无法证明无遗漏）则
       放弃本轮；
    3. 逐条标 failed 前再读一次 Redis 任务状态：processing 说明 worker
       刚认领（消息已 ack 离流），跳过。
    标失败用 mark_failed_in_db（Redis 任务状态可能已丢，走正常
    set_failed 落不了库；它内部会退积分预留），再显式释放用户槽位。
    残留竞态：DLQ 手动重试在“流扫描”与“标失败”之间重新入队时，
    任务可能被误标——窗口约毫秒级、需管理员恰好在此时点重试，
    后果限于单任务（可再次重试），见注释。
    返回实际标记的条数。
    """
    from core.pool import acquire

    async with acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id::text AS id, user_id::text AS user_id
            FROM tasks
            WHERE status = 'pending'
              AND deleted_at IS NULL
              AND created_at < NOW() - make_interval(secs => $1)
            ORDER BY created_at ASC
            LIMIT $2
            """,
            min_age_seconds,
            limit,
        )
    if not rows:
        return 0

    r = get_redis()
    known: set[str] = set()
    for stream in _CAPACITY_STREAMS:
        entries = await r.xrange(stream, "-", "+", count=_STREAM_SCAN_LIMIT + 1)
        if len(entries) > _STREAM_SCAN_LIMIT:
            logger.warning(
                f"[queue] 悬空扫描放弃：流 {stream} 超 {_STREAM_SCAN_LIMIT} 条，无法证明无遗漏"
            )
            return 0
        for _, fields in entries:
            tid = fields.get(b"task_id", fields.get("task_id"))
            if tid:
                known.add(tid.decode() if isinstance(tid, bytes) else tid)
    try:
        due = await r.zrange(RETRY_DELAYED_SET, 0, -1)
    except Exception:
        due = []
    for member in due:
        try:
            entry = json.loads(member)
            tid = entry["fields"].get("task_id")
            if tid:
                known.add(tid)
        except Exception:
            continue

    marked = 0
    for row in rows:
        task_id, user_id = row["id"], row["user_id"]
        if task_id in known:
            continue
        try:
            raw = await r.get(f"task:{task_id}")
            if raw:
                state = json.loads(raw)
                if state.get("status") == "processing":
                    continue
        except Exception:
            pass
        try:
            import repositories.task_repo as task_repo

            await task_repo.mark_failed_in_db(
                task_id,
                "任务提交后长时间未进入处理队列，已自动标记为失败；如已扣积分将自动退回，请重新提交。",
            )
        except Exception as e:
            logger.error(f"[queue] 悬空任务标记失败异常: task_id={task_id} {e}")
            continue
        try:
            if user_id:
                await release_user_slot(user_id, task_id)
        except Exception as e:
            logger.warning(f"[queue] 悬空任务释放槽位异常: task_id={task_id} {e}")
        marked += 1
        logger.warning(f"[queue] 悬空 pending 任务已标记失败: task_id={task_id} user={user_id}")
    return marked


# ─── 认领超时消息（防止消息卡死）─────────────────────────────────────────────

async def _is_holder_dead(r, holder: str, live_consumers: set) -> bool:
    """双重死亡检测：持有者是否已死。

    消费者名格式为 ``{worker_id}-consumer``；心跳由 worker 每 30 秒刷新、
    TTL 90 秒。心跳缺失或上次心跳超过 120 秒即判死亡——Redis 不会自动
    清理空闲消费者，只看消费者列表会把事件循环卡死的 worker 当成活的。
    Redis 读失败时保守返回 False（不断言死亡）。
    """
    if not holder:
        return False
    if holder not in live_consumers:
        return True
    try:
        worker_id = holder.replace("-consumer", "")
        hb = await r.get(f"worker:heartbeat:{worker_id}")
    except Exception:
        return False
    if hb is None:
        return True
    try:
        hb_age = time.time() - float(hb)
    except (TypeError, ValueError):
        return True
    return hb_age > HEARTBEAT_DEAD_SECONDS


async def reclaim_idle_messages(consumer_name: str, count: int = 10):
    """
    认领超过 CLAIM_IDLE_MS 未处理的消息（其他 Worker 崩溃时恢复）
    """
    r = get_redis()
    reclaimed = []

    for stream in [STREAM_HIGH, STREAM_NORMAL, STREAM_LOW]:
        try:
            # 查询 PEL（待确认消息列表）中超时的消息
            pending = await r.xpending_range(
                stream, CONSUMER_GROUP,
                min="-", max="+",
                count=count,
            )
            # 获取存活的消费者列表，用于判断持有者是否已死
            live_consumers = set()
            try:
                consumers_info = await r.xinfo_consumers(stream, CONSUMER_GROUP)
                for c in consumers_info:
                    # xinfo_consumers 返回 dict 或 list，兼容两种格式
                    if isinstance(c, dict):
                        name = c.get("name")
                    else:
                        # list 格式：[name, ..., idle, ...]
                        name = c[0] if len(c) > 0 else None
                    if name:
                        live_consumers.add(name if isinstance(name, str) else name.decode())
            except Exception:
                pass  # 获取失败时保守处理，不误判
            
            for entry in pending:
                msg_id = entry["message_id"]
                idle_ms = entry.get("time_since_delivered", 0)
                delivery_count = entry.get("times_delivered", 0)
                holder = entry.get("consumer", "")
                if isinstance(holder, bytes):
                    holder = holder.decode()
                # P2-1: 双重死亡检测 - 消费者列表 + 心跳（P1-3）
                # Redis 不会自动清理空闲消费者，只看消费者列表会把事件循环
                # 卡死的 worker 当成活的，任务既不被认领、也不被判失败。
                holder_dead = await _is_holder_dead(r, holder, live_consumers)

                if idle_ms >= CLAIM_IDLE_MS:
                    try:
                        current = await r.xrange(stream, min=msg_id, max=msg_id, count=1)
                        current_fields = current[0][1] if current else {}
                        task_type = current_fields.get("task_type")
                        if task_type in LOCKED_RECLAIM_TASK_TYPES:
                            task_id = current_fields.get("task_id")
                            try:
                                payload = json.loads(current_fields.get("payload") or "{}")
                            except Exception:
                                payload = {}
                            job_id = payload.get("job_id") or (task_id or "").split(":refine:", 1)[0]
                            state_key, running_key = _locked_job_keys(task_type or "", job_id) if job_id else ("", "")
                            if job_id:
                                raw_state = await r.get(state_key)
                                if raw_state:
                                    try:
                                        job_state = json.loads(raw_state)
                                    except Exception:
                                        job_state = {}
                                    if job_state.get("status") in {"preview", "done", "failed"}:
                                        await ack_message(stream, msg_id)
                                        logger.info(
                                            f"[queue] 清理已结束的长任务 pending 消息: stream={stream} "
                                            f"msg_id={msg_id} task_id={task_id} type={task_type} status={job_state.get('status')}"
                                        )
                                        continue
                            if job_id and await r.exists(running_key):
                                logger.warning(
                                    f"[queue] 跳过仍在运行的长任务认领: stream={stream} "
                                    f"msg_id={msg_id} idle={idle_ms}ms task_id={task_id} type={task_type}"
                                )
                                continue
                            logger.warning(
                                f"[queue] 长任务运行锁已过期，准备重新认领: stream={stream} "
                                f"msg_id={msg_id} idle={idle_ms}ms task_id={task_id} type={task_type}"
                            )

                        if task_type in NO_RECLAIM_TASK_TYPES:
                            task_id = current_fields.get("task_id")
                            task_status = ""
                            task_key_exists = False
                            exec_lock_exists = False
                            if task_id:
                                raw_task = await r.get(f"task:{task_id}")
                                task_key_exists = raw_task is not None
                                if raw_task:
                                    try:
                                        task_status = (json.loads(raw_task).get("status") or "")
                                    except Exception:
                                        task_status = ""
                                # generate 有独立执行锁（24h TTL）：存在说明近期有 worker 认领过
                                if task_type == "generate":
                                    exec_lock_exists = bool(
                                        await r.exists(f"task:{task_id}:generate_started")
                                    )
                            if task_status in {"completed", "failed", "cancelled"}:
                                await ack_message(stream, msg_id)
                                logger.info(
                                    f"[queue] 清理已结束的生图 pending 消息: stream={stream} "
                                    f"msg_id={msg_id} task_id={task_id} status={task_status}"
                                )
                            elif holder_dead and idle_ms >= DEAD_WORKER_FAIL_MS:
                                # 死亡 worker：持有者已不存在，任务不可能恢复。
                                # 直接标记失败 + 退款 + ack，不再无限等待。
                                dead_msg = "任务处理中断（worker异常退出），已自动标记为失败，费用已退回，请重新提交。"
                                try:
                                    import repositories.task_repo as task_repo
                                    from core import credit_reserve

                                    await task_repo.set_failed(task_id, dead_msg)
                                    await task_repo.mark_failed_in_db(task_id, dead_msg)
                                    # 释放预留 = 退款（用户已确认：失败退款）
                                    try:
                                        await credit_reserve.release_task_reservation(task_id)
                                    except Exception as re:
                                        logger.error(f"[queue] 死亡任务退款失败 task_id={task_id}: {re}")
                                    # 清理执行锁
                                    try:
                                        await r.delete(f"task:{task_id}:generate_started")
                                    except Exception:
                                        pass
                                except Exception as e:
                                    logger.error(
                                        f"[queue] 死亡任务标记失败异常: task_id={task_id} {e}"
                                    )
                                await ack_message(stream, msg_id)
                                logger.warning(
                                    f"[queue] 清理死亡worker任务: stream={stream} "
                                    f"msg_id={msg_id} task_id={task_id} holder={holder} idle={idle_ms}ms"
                                )
                            elif (
                                not task_key_exists
                                and not exec_lock_exists
                                and idle_ms >= ZOMBIE_IDLE_MS
                            ):
                                # 僵尸任务：Redis 状态已消失、无执行锁、长时间无人认领。
                                # 不重执行（防重复扣费），仅标记失败 + ack，避免永久卡死。
                                zombie_msg = (
                                    "任务处理中断后未能恢复，已自动标记为失败，请重新提交。"
                                )
                                try:
                                    import repositories.task_repo as task_repo

                                    await task_repo.set_failed(task_id, zombie_msg)
                                    # set_failed 在 Redis key 缺失时不会落库，兜底直写 PG
                                    #（仅 pending/processing 会被更新，已完成的不会被覆盖）
                                    await task_repo.mark_failed_in_db(task_id, zombie_msg)
                                except Exception as e:
                                    logger.error(
                                        f"[queue] 僵尸任务标记失败异常: task_id={task_id} {e}"
                                    )
                                await ack_message(stream, msg_id)
                                logger.warning(
                                    f"[queue] 清理僵尸任务: stream={stream} "
                                    f"msg_id={msg_id} task_id={task_id} idle={idle_ms}ms"
                                )
                            else:
                                logger.warning(
                                    f"[queue] 跳过生图超时认领，避免重复调用上游: stream={stream} "
                                    f"msg_id={msg_id} idle={idle_ms}ms task_id={task_id}"
                                )
                            continue
                    except Exception as e:
                        logger.error(f"[queue] 检查 pending 生图消息失败 {stream}/{msg_id}: {e}")
                        continue

                    # 认领该消息
                    claimed = await r.xclaim(
                        stream, CONSUMER_GROUP, consumer_name,
                        min_idle_time=CLAIM_IDLE_MS,
                        message_ids=[msg_id],
                    )
                    if claimed:
                        for c_id, c_fields in claimed:
                            reclaimed.append((stream, c_id, c_fields))
                            logger.warning(
                                f"[queue] 认领超时消息: stream={stream} "
                                f"msg_id={c_id} idle={idle_ms}ms"
                            )
        except Exception as e:
            logger.error(f"[queue] 认领超时消息失败 {stream}: {e}")

    return reclaimed


# ─── 队列统计 ──────────────────────────────────────────────────────────────────

async def get_queue_stats() -> dict:
    """获取队列统计信息。Redis 异常时向上抛出，不再返回全 0 的假健康数据。"""
    r = get_redis()
    stats = {}

    for name, stream in [("high", STREAM_HIGH), ("normal", STREAM_NORMAL),
                          ("low", STREAM_LOW), ("dlq", STREAM_DLQ)]:
        info = await r.xinfo_stream(stream)
        pending_info = await r.xpending(stream, CONSUMER_GROUP)
        stats[name] = {
            "length":  info.get("length", 0),
            "pending": pending_info.get("pending", 0) if isinstance(pending_info, dict) else 0,
        }

    stats["retry"] = {"delayed": await r.zcard(RETRY_DELAYED_SET)}

    return stats
