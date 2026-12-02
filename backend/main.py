import asyncio
from contextlib import asynccontextmanager
import sys
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware

from core.config import settings
from core.health import queue_health_snapshot
from core.error_handlers import (
    database_pool_busy_handler,
    queue_capacity_exceeded_handler,
)
from core.logging_filters import install_sensitive_query_filters
from core.pool import DatabasePoolBusy, acquire, pool_stats
from core.queue import QueueCapacityExceeded
from core.redis import close_redis_clients, get_redis
from routers import (
    segmentation, layer_edit, admin, auth, models, mask, nlp,
    nlp_enhanced, batch_enhanced, project_version, credits, collaboration, generate, generate_video,
    workspace, prompt, safety, layer_edit_agent, ppt, conversation_router, pet, system, downloads,
    payment, events, sci_fig, poster, paper, feature_flags, ppt_canvas, agent, attachments, assets, storage,
    public_gallery, notifications, go_image2, go_image_heavy, creative_styles,
    admin_backups, admin_subscriptions, image_prompt, legal, canvas_flow, history
)
from routers import queue_monitor


install_sensitive_query_filters()

import logging

logger = logging.getLogger(__name__)


async def _asset_cleanup_retry_loop() -> None:
    from services import asset_lifecycle, asset_storage

    while True:
        await asyncio.sleep(60)
        try:
            await asset_lifecycle.retry_pending_record_cleanup_intents(limit=200)
            await asset_storage.retry_pending_asset_deletions(limit=1000)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Asset cleanup retry failed: %s", exc)


async def _asset_mirror_retry_loop() -> None:
    from services import asset_storage

    while True:
        await asyncio.sleep(15)
        try:
            await asset_storage.retry_pending_asset_mirror_operations(limit=20)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Asset mirror retry failed: %s", exc)


def _check_required_env():
    """启动前校验必填环境变量"""
    import os
    missing = []
    # ADMIN_PASSWORD 不在这里校验：它是首次启动的初始口令，DB 已有 bcrypt
    # 哈希时不再需要；见 lifespan 里的 _ensure_admin_credential。
    if not settings.SECRET_KEY:
        missing.append("SECRET_KEY")
    if not os.getenv("DATABASE_URL") and not os.getenv("DB_PASSWORD"):
        missing.append("DB_PASSWORD 或 DATABASE_URL")
    if settings.QUEUE_REQUIRE_ASSET_REFERENCES:
        from services.asset_storage import is_asset_storage_enabled

        if not is_asset_storage_enabled():
            missing.append("S3/R2 object storage for queue asset references")
    if missing:
        logger.error("缺少必填环境变量: %s", ", ".join(missing))
        logger.error("请在 .env 文件中配置后重新启动")
        sys.exit(1)


async def _ensure_admin_credential() -> None:
    """管理员口令二选一：DB 已有 bcrypt 哈希，或 .env 提供初始口令。

    DB 有哈希时，登录不再需要初始口令，把它从内存中清除，避免明文口令
    长期驻留进程内存；DB 无哈希且 .env 也没有口令时，启动失败并明说原因。
    DB 读不到时只告警、不阻断启动（此时连接池已就绪，单次查询失败多为
    瞬时抖动；登录路径本身会再次校验）。
    """
    from core.pool import acquire

    has_db_hash = False
    db_readable = False
    try:
        async with acquire() as conn:
            row = await conn.fetchrow(
                "SELECT value FROM system_settings WHERE key = 'admin_password_hash'"
            )
            db_readable = True
            if row:
                stored = row["value"]
                if isinstance(stored, str):
                    import json

                    stored = json.loads(stored)
                has_db_hash = bool(stored.get("hash"))
    except Exception as e:
        logger.warning("无法读取管理员密码哈希: %s", e)

    if has_db_hash:
        if settings.ADMIN_PASSWORD:
            settings.ADMIN_PASSWORD = ""
            logger.info("数据库已有管理员密码哈希，已清除内存中的初始口令")
        return
    if db_readable and not settings.ADMIN_PASSWORD:
        logger.error("未设置管理员密码：数据库无 admin_password_hash，且 .env 缺少 ADMIN_PASSWORD")
        logger.error("请在 .env 设置 ADMIN_PASSWORD（首次登录后会自动转存为 bcrypt 哈希）后重新启动")
        raise RuntimeError("missing admin credential")


@asynccontextmanager
async def lifespan(app: FastAPI):
    _check_required_env()

    # 关键初始化失败即 fail-fast（P1-10）：DB 连接池 / Redis / 内嵌 Worker
    # 任一失败都直接让启动抛错、进程退出（由 systemd/supervisor 重启），
    # 绝不带病上线——旧行为只打印 WARN 继续跑，请求进来后每次 DB/Redis
    # 操作都失败，健康端点却照常返回，看起来像服务正常。
    # 后台作业（终态 effects / 结算对账 / 备份调度 / 模型目录同步）不在
    # 此列：它们失败只影响辅助能力，不应拖垮生图主链路，仍只告警。

    # 1. 初始化 asyncpg 连接池
    from core.pool import init_pool, close_pool
    try:
        await init_pool()
        logger.info(
            "数据库连接池已就绪（min=%s, max=%s）",
            settings.DB_POOL_MIN_SIZE,
            settings.DB_POOL_MAX_SIZE,
        )
    except Exception as e:
        logger.error("数据库连接池初始化失败，拒绝带病启动: %s", e)
        raise RuntimeError("database pool init failed") from e

    # 1.5 管理员口令：DB 哈希或初始口令二选一；有哈希时清除内存明文
    await _ensure_admin_credential()

    # 2. 检查 Redis
    try:
        from services import asset_lifecycle

        recovery = await asset_lifecycle.retry_pending_record_cleanup_intents(limit=25)
        if recovery["requested"]:
            logger.info(
                "Recovered record cleanup intents: processed=%s deferred=%s",
                recovery["processed"],
                recovery["deferred"],
            )
    except Exception as e:
        logger.warning("Pending record cleanup recovery failed: %s", e)

    try:
        r = get_redis()
        await r.ping()
        logger.info("灵感后端已启动")
        logger.info("Redis: %s", settings.REDIS_URL)
        logger.info("API 文档: http://localhost:%s/docs", settings.PORT)
    except Exception as e:
        logger.error("Redis 连接失败，拒绝带病启动: %s", e)
        raise RuntimeError("redis ping failed") from e

    # 3. 启动消息队列 Worker
    worker_started = False
    if settings.START_EMBEDDED_WORKER:
        from core.worker import start_worker
        worker_concurrency = int(getattr(settings, "WORKER_CONCURRENCY", 4))
        try:
            await start_worker(concurrency=worker_concurrency)
            worker_started = True
            logger.info("消息队列 Worker 已启动（并发数: %s）", worker_concurrency)
        except Exception as e:
            logger.error("内嵌 Worker 启动失败，拒绝带病启动: %s", e)
            raise RuntimeError("embedded worker start failed") from e
    else:
        logger.info("消息队列 Worker 未在 API 进程内启动（START_EMBEDDED_WORKER=false）")

    terminal_effect_worker_started = False
    if settings.TASK_TERMINAL_EFFECT_WORKER_ENABLED:
        try:
            from repositories.task_repo import start_terminal_effect_worker

            await start_terminal_effect_worker()
            terminal_effect_worker_started = True
        except Exception as e:
            logger.warning("Terminal task effect worker failed to start: %s", e)

    model_billing_worker_started = False
    try:
        from services.model_billing_reconciler import start_model_call_settlement_worker

        await start_model_call_settlement_worker()
        model_billing_worker_started = True
    except Exception as e:
        logger.warning("Model-call settlement worker failed to start: %s", e)

    try:
        from services.backup_service import start_backup_scheduler

        await start_backup_scheduler()
    except Exception as e:
        logger.warning("database backup scheduler failed to start: %s", e)

    try:
        from services.model_catalog_sync import start_model_catalog_sync_scheduler

        await start_model_catalog_sync_scheduler()
    except Exception as e:
        logger.warning("model catalog sync scheduler failed to start: %s", e)

    asset_cleanup_task = asyncio.create_task(_asset_cleanup_retry_loop())
    asset_mirror_task = asyncio.create_task(_asset_mirror_retry_loop())

    yield

    asset_cleanup_task.cancel()
    asset_mirror_task.cancel()
    await asyncio.gather(asset_cleanup_task, asset_mirror_task, return_exceptions=True)

    # 关闭时优雅停止 Worker
    if model_billing_worker_started:
        try:
            from services.model_billing_reconciler import stop_model_call_settlement_worker

            await stop_model_call_settlement_worker()
        except Exception as e:
            logger.warning("Model-call settlement worker shutdown failed: %s", e)

    if terminal_effect_worker_started:
        try:
            from repositories.task_repo import stop_terminal_effect_worker

            await stop_terminal_effect_worker()
        except Exception as e:
            logger.warning("Terminal task effect worker shutdown failed: %s", e)

    if worker_started:
        try:
            from core.worker import stop_worker
            await stop_worker()
            logger.info("Worker 已优雅关闭")
        except Exception as e:
            logger.warning("Worker 关闭异常: %s", e)

    # 关闭连接池
    try:
        from services.backup_service import stop_backup_scheduler

        await stop_backup_scheduler()
    except Exception as e:
        logger.warning("database backup scheduler shutdown failed: %s", e)

    try:
        from services.model_catalog_sync import stop_model_catalog_sync_scheduler

        await stop_model_catalog_sync_scheduler()
    except Exception as e:
        logger.warning("model catalog sync scheduler shutdown failed: %s", e)

    try:
        await close_pool()
        logger.info("数据库连接池已关闭")
    except Exception as e:
        logger.warning("连接池关闭异常: %s", e)

    # 先停止共享 Pub/Sub 监听，再关闭 Redis 连接。
    await events.close_event_broker()
    await close_redis_clients()


app = FastAPI(title="灵感 API", version="3.0.0", lifespan=lifespan)
app.add_exception_handler(DatabasePoolBusy, database_pool_busy_handler)
app.add_exception_handler(QueueCapacityExceeded, queue_capacity_exceeded_handler)

# 统一报错口径：所有 HTTPException / 校验错误 / 未捕获异常都归一化为
# {"ok": False, "error": {"code", "message"}, "detail": "..."} 形状
from core.api_errors import (
    AppError,
    app_error_handler,
    http_exception_handler,
    unhandled_exception_handler,
    validation_error_handler,
)
from fastapi.exceptions import HTTPException as FastAPIHTTPException
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

app.add_exception_handler(AppError, app_error_handler)
app.add_exception_handler(FastAPIHTTPException, http_exception_handler)
app.add_exception_handler(StarletteHTTPException, http_exception_handler)
app.add_exception_handler(RequestValidationError, validation_error_handler)
app.add_exception_handler(Exception, unhandled_exception_handler)


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ALLOW_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ─── 错误报警中间件 ────────────────────────────────────────────────────────────
class ErrorAlertMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        if response.status_code >= 500:
            try:
                from services.error_alert import record_error
                await record_error(
                    path=request.url.path,
                    status_code=response.status_code,
                    detail=f"{request.method} {request.url.path}",
                )
            except Exception:
                pass
        return response

app.add_middleware(ErrorAlertMiddleware)

app.include_router(auth.router)
app.include_router(segmentation.router)
app.include_router(layer_edit.router)
app.include_router(admin.router)
app.include_router(models.router)
app.include_router(mask.router)
app.include_router(nlp.router)
app.include_router(nlp_enhanced.router)
# batch_enhanced 已下线（2026-12-01，P1-6 附带发现）：15 个端点全部无鉴权，
# 其中 POST /submit 直接拿表单里的 folder_path 扫服务器本地目录，且全仓
# 无任何调用方（Web 前端、管理端、PS 插件、测试均未引用）。模块文件保留，
# 如需恢复，须先补用户归属 + 鉴权 + 路径白名单再挂载。
app.include_router(project_version.router)
app.include_router(credits.router)
app.include_router(collaboration.router)
app.include_router(generate.router)
app.include_router(generate_video.router)
app.include_router(workspace.router)
app.include_router(canvas_flow.router)
app.include_router(history.router)
app.include_router(prompt.router)
app.include_router(safety.router)
app.include_router(layer_edit_agent.router)
app.include_router(queue_monitor.router)
app.include_router(ppt.router)
app.include_router(sci_fig.router)
app.include_router(poster.router)
app.include_router(paper.router)
app.include_router(attachments.router)
app.include_router(conversation_router.router)
app.include_router(pet.router)
app.include_router(system.router)
app.include_router(downloads.router)
app.include_router(payment.router)
app.include_router(events.router)
app.include_router(feature_flags.router)
app.include_router(ppt_canvas.router)
app.include_router(agent.router)
app.include_router(assets.router)
app.include_router(storage.router)
app.include_router(public_gallery.router)
app.include_router(creative_styles.router)
app.include_router(image_prompt.router)
app.include_router(notifications.router)
app.include_router(go_image2.router)
app.include_router(go_image_heavy.router)
app.include_router(admin_backups.router)
app.include_router(admin_subscriptions.router)
app.include_router(legal.router)


@app.get("/api/health")
async def health():
    r = get_redis()
    redis_ok = False
    database_ok = False
    try:
        await r.ping()
        redis_ok = True
    except Exception:
        pass
    try:
        async with acquire() as conn:
            await conn.fetchval("SELECT 1")
        database_ok = True
    except Exception:
        pass
    # P1-9：队列子系统快照（队列深度 / worker 心跳 / 熔断器）。worker
    # 超过 120 秒无心跳即判不健康：任务会积压，API 本身正常也不算健康。
    # 部署重启的 worker 心跳中断只有几秒，远小于 120 秒宽限，不会误报。
    snapshot = await queue_health_snapshot(r)
    workers_ok = bool(snapshot.get("workers_ok", False))
    return {
        "ok": redis_ok and database_ok and workers_ok,
        "redis": redis_ok,
        "database": database_ok,
        "db_pool": pool_stats(),
        "workers_ok": workers_ok,
        "queue": snapshot["queues"],
        "workers": snapshot["workers"],
        "circuit_breakers": snapshot["circuit_breakers"],
        "open_breakers": snapshot["open_breakers"],
    }
