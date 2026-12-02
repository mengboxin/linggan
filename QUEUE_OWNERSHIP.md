# 双队列归属说明（P2-6）

灵感有两个队列实现：Python（主）与 Go controlplane（窄切面）。
本文档定归属、定路由、定语义对照；改任一侧前先读这篇。

## 归属总表

| 流 / 集合 | 所有者 | 消费者 | 用途 |
| --- | --- | --- | --- |
| `queue:high` / `queue:normal` / `queue:low` | Python（`backend/core/queue.py`） | Python worker（`backend/core/worker.py`） | 除 Go 切面外的全部任务 |
| `queue:retry`（延迟 ZSET） | Python | worker 的 reclaim 循环 | 延迟重试，到期扫回低优先级流 |
| `queue:dlq` | Python | 无（人工/告警处理） | 超过重试上限的失败任务 |
| `queue:image2` | Go（`go-controlplane`，组 `image2-go`） | Go image2 worker | 符合条件的 `generate` 任务 |
| `queue:image-heavy` | Go（组 `image-heavy-go`） | Go heavy worker | `touch-replace` / `touch-recolor` |

## 路由：只由 Python 决定

入队入口只有 Python 的 `enqueue()`（`backend/core/queue.py:434` 附近，
`_should_use_go_image2_worker`）。Go 从不写 Python 的流，Python 从不写
Go 的流。

- 符合以下全部条件 → `queue:image2`：`task_type=generate`、来源以
  `image2_shortcut` 结尾、恰好一个输出、无 LLM/视觉模型、无视觉复核、
  只有对象存储引用（无 Base64 图）。
- `touch-replace` / `touch-recolor`（且有对象引用）→ `queue:image-heavy`。
- 其余全部 → `queue:high/normal/low`（按优先级）。
- `touch-remove` 留在 Python（LaMa→SDXL 回退是厂商相关的），批量分割
  留在原队列（不是 image2 调用）。

## 权威划分

- Python 是唯一权威：鉴权、任务记录、积分、历史、广场投稿、资产变体、
  SSE 用户事件、**计费**。Go 永远不扣费。
- Go 只做一件事：执行一次窄的上游调用（image2 或 Flux Fill），成功后
  调 Python 的内部完成回调；Python 归档结果并原子完成任务，终态 outbox
  用幂等键 `task-terminal:<task_id>:charge` 只扣一次费。
- 取消与终态竞争：先赢得终态转移的一方生效，迟到的 Go 回调不能再扣费。

## 语义对照

| 行为 | Python 三流 | Go 两流 |
| --- | --- | --- |
| 重试 | nack 后进 `queue:retry`，退避 30/60/120/240/300 秒，最多重试 3 次（总执行 4 次），随后进 DLQ + 标 failed + 告警 | **不重入队**：只重试“调 Python 回调”本身（`CallbackRetries` 次，线性退避）。可重试的上游失败 → 任务不 ACK，留在 pending 等 XAUTOCLAIM 重新投递，**整任务重跑** |
| 投递次数上限 | 有：3 次重试后进 DLQ | **无**：见漂移 1 |
| 死信 | `queue:dlq` + `record_error` 告警 | 无 DLQ：终态失败靠 Python Fail 回调落库 |
| 悬空认领 | worker reclaim 循环每 60 秒：`xpending_range` + `xclaim`，空闲 >300 秒认领；心跳死亡判定 >120 秒（P1-3）。另有悬空 pending 兜底（超 10 分钟且不在任何流/延迟集合 → 标失败退预留，每 300 秒） | XAUTOCLAIM，空闲 ≥300 秒（5 分钟），单次投递上限 14 分钟（`defaultProcessTimeout`），低于 15 分钟 PEL 认领阈值，避免旧消费者 ACK 已被接管的消息 |
| 完成确认 | Lua 脚本内原子 XACK + XDEL（移动/完成时） | XACK 后再 XDEL（Redis 6.2 无原子 XACKDEL，故分两步） |
| 流截断 | 两边都不用 MAXLEN 截断（截断可能删掉仍在 pending 的任务）；内存靠完成后 XDEL 释放 | 同左（`queue:image2` 明确不用近似 MAXLEN） |
| 并发 | worker 进程内多任务 | 每个 Go worker 进程一次只跑一个任务；扩量靠加副本，不加单进程并发 |

## 已知的语义漂移（改之前先看）

1. **Go 无投递次数上限**。上游持续报可重试错误时，同一任务会被
   XAUTOCLAIM 反复投递、每次全量重跑（重新调上游、重新计上游调用），
   没有 Python 那种“3 次后进 DLQ”的刹车。建议：给 Go 加投递次数上限
   （读 XAUTOCLAIM 返回的投递计数，超限后调 Python Fail 回调并 ACK），
   或 Python 侧按任务失败次数兜底。
2. **Go 无 DLQ，且失败终态依赖回调成功**。如果 Python 的 Fail/完成回调
   本身持续失败（`CallbackRetries` 耗尽），消息留在 pending 等待下一次
   投递，任务状态一直停在 running；Python 的悬空 pending 兜底只覆盖
   自己的三个流，不覆盖 `queue:image2` / `queue:image-heavy`。
3. **认领阈值表面一致、机制不同**。两边都是 5 分钟空闲认领，但 Python
   用 `xpending_range` + `xclaim` + 心跳死亡判定，Go 用 XAUTOCLAIM；
   Python 的 reclaim 不扫 Go 的流，Go 的 reclaim 不扫 Python 的流。
   各自流的悬空任务只能由各自的认领循环救回，互不兜底。

## 运维要点

- Go 服务只监听内网：`127.0.0.1:8082`（生产端口，Docker 内网 `:8082`），
  HTTP 端点必须带 `X-Control-Plane-Secret`（空密钥 fail-closed）。
- Python API 8000、worker 由 supervisor 守护；改后端代码后 API 与 worker
  必须一起重启并核对启动时间。
- 部署 Go worker 时要给 15 分钟停止宽限（`GO_IMAGE2_WORKER_SHUTDOWN_GRACE_SECONDS`
  默认 900 秒），与 14 分钟单次投递上限对应；SIGTERM 后停止读新消息，
  当前投递允许跑完。
