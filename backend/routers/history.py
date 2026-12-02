"""统一历史接口 - 工业级方案

以 PG tasks 表为唯一真相源，移动端和桌面端共用同一套接口，
彻底解决两套历史系统不同步的问题。

- GET /api/history - 分页获取用户所有任务历史
- GET /api/history/{task_id} - 获取单个任务详情
- DELETE /api/history/{task_id} - 删除任务（级联清理关联数据）
"""
import logging
from typing import Optional
from fastapi import APIRouter, Depends, Query, HTTPException
from core.pool import acquire
from core.rate_limit import RateLimitExceeded, rate_limit
from routers.auth import get_current_user

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/history", tags=["history"])


@router.get("")
async def list_history(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    task_type: Optional[str] = Query(None, description="按任务类型过滤: generate, generate-video, poster, etc."),
    status: Optional[str] = Query(None, description="按状态过滤: completed, failed, processing, etc."),
    user: dict = Depends(get_current_user),
):
    """获取用户统一任务历史（分页）
    
    数据源：PG tasks 表（唯一真相源）
    排序：created_at DESC（最新的在前）
    """
    user_id = str(user.get("id", ""))
    try:
        await rate_limit(user_id, "history")
    except RateLimitExceeded as e:
        raise HTTPException(429, str(e), headers={"Retry-After": str(e.retry_after)})
    
    async with acquire() as conn:
        # 构建查询（软删除的任务不在历史中出现）
        where_clauses = ["user_id = $1::uuid", "deleted_at IS NULL"]
        params = [user_id]
        param_idx = 2
        
        if task_type:
            where_clauses.append(f"type = ${param_idx}")
            params.append(task_type)
            param_idx += 1
        
        if status:
            where_clauses.append(f"status = ${param_idx}")
            params.append(status)
            param_idx += 1
        
        where_sql = " AND ".join(where_clauses)
        
        # 总数
        count_sql = f"SELECT COUNT(*) FROM tasks WHERE {where_sql}"
        total = await conn.fetchval(count_sql, *params)
        
        # 分页数据
        data_sql = f"""
            SELECT id, type, status, progress, model_id, error, 
                   cost_credits, created_at, completed_at, result
            FROM tasks 
            WHERE {where_sql}
            ORDER BY created_at DESC
            LIMIT ${param_idx} OFFSET ${param_idx + 1}
        """
        params.extend([limit, offset])
        rows = await conn.fetch(data_sql, *params)
        
        items = []
        for row in rows:
            result = row["result"] or {}
            # result 可能是 JSONB dict 或字符串
            if isinstance(result, str):
                import json
                try:
                    result = json.loads(result)
                except:
                    result = {}
            
            items.append({
                "id": str(row["id"]),
                "type": row["type"],
                "status": row["status"],
                "progress": row["progress"],
                "model_id": row["model_id"],
                "error": row["error"],
                "cost_credits": float(row["cost_credits"] or 0),
                "created_at": row["created_at"].isoformat() if row["created_at"] else None,
                "completed_at": row["completed_at"].isoformat() if row["completed_at"] else None,
                # 从 result JSONB 提取业务字段
                "prompt": result.get("prompt", ""),
                "image_url": result.get("image_url", ""),
                "thumbnail_url": result.get("thumbnail_url", ""),
                "images": result.get("images", []),
            })
        
        return {
            "items": items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": offset + len(items) < total,
        }


@router.get("/mobile")
async def list_mobile_history(
    limit: int = Query(50, ge=1, le=200),
    user: dict = Depends(get_current_user),
):
    """移动端统一历史（一次返回所有类型）
    
    聚合 4 个数据源，一次请求替代原来的 4 次：
    1. images - 对话中的图片消息
    2. conversations - 文本对话
    3. posters - 海报历史
    4. sci_figs - 科研图历史
    
    不使用 ui_cache，避免缓存过期导致新记录不显示。
    """
    user_id = str(user.get("id", ""))
    try:
        await rate_limit(user_id, "history")
    except RateLimitExceeded as e:
        raise HTTPException(429, str(e), headers={"Retry-After": str(e.retry_after)})

    from repositories import conversation_repo
    from core import history_artifacts
    from services import asset_storage
    
    # 并行获取 4 个数据源
    import asyncio
    async def get_images():
        try:
            summaries = await conversation_repo.list_image_message_summaries(user_id, limit=limit * 2)
            prepared = await asset_storage.prepare_image_asset_payload(summaries, user_id)
            items = []
            for msg in prepared:
                try:
                    item = history_artifacts.image_history_item(msg)
                    if item:
                        items.append(item)
                except Exception:
                    continue
            items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
            return items[:limit]
        except Exception as e:
            logger.warning(f"[history/mobile] images 失败: {e}")
            return []
    
    async def get_conversations():
        try:
            async with acquire() as conn:
                rows = await conn.fetch(
                    """
                    SELECT id, title, type, created_at, updated_at
                    FROM conversations
                    WHERE user_id = $1::uuid AND (is_archived = false OR is_archived IS NULL)
                    ORDER BY updated_at DESC
                    LIMIT $2
                    """,
                    user_id, limit,
                )
                return [dict(r) for r in rows]
        except Exception as e:
            logger.warning(f"[history/mobile] conversations 失败: {e}")
            return []
    
    async def get_posters():
        try:
            rows = await conversation_repo.list_poster_history_summaries(user_id, limit=limit, offset=0)
            prepared = await asset_storage.prepare_image_asset_payload(rows, user_id)
            return [history_artifacts.poster_history_item(row) for row in prepared if row]
        except Exception as e:
            logger.warning(f"[history/mobile] posters 失败: {e}")
            return []
    
    async def get_sci_figs():
        try:
            rows = await conversation_repo.list_sci_fig_history_summaries(user_id, limit=limit, offset=0)
            prepared = await asset_storage.prepare_image_asset_payload(rows, user_id)
            return [history_artifacts.sci_fig_history_item(row) for row in prepared if row]
        except Exception as e:
            logger.warning(f"[history/mobile] sci_figs 失败: {e}")
            return []
    
    images, conversations, posters, sci_figs = await asyncio.gather(
        get_images(), get_conversations(), get_posters(), get_sci_figs()
    )
    
    return {
        "images": images,
        "conversations": conversations,
        "posters": posters,
        "sci_figs": sci_figs,
    }


@router.get("/{task_id}")
async def get_history_item(
    task_id: str,
    user: dict = Depends(get_current_user),
):
    """获取单个任务详情"""
    user_id = str(user.get("id", ""))
    try:
        await rate_limit(user_id, "history")
    except RateLimitExceeded as e:
        raise HTTPException(429, str(e), headers={"Retry-After": str(e.retry_after)})
    
    async with acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT id, type, status, progress, model_id, error,
                   cost_credits, created_at, completed_at, result
            FROM tasks
            WHERE id = $1::uuid AND user_id = $2::uuid AND deleted_at IS NULL
            """,
            task_id, user_id,
        )
        if not row:
            raise HTTPException(404, "任务不存在")
        
        result = row["result"] or {}
        if isinstance(result, str):
            import json
            try:
                result = json.loads(result)
            except:
                result = {}
        
        return {
            "id": str(row["id"]),
            "type": row["type"],
            "status": row["status"],
            "progress": row["progress"],
            "model_id": row["model_id"],
            "error": row["error"],
            "cost_credits": float(row["cost_credits"] or 0),
            "created_at": row["created_at"].isoformat() if row["created_at"] else None,
            "completed_at": row["completed_at"].isoformat() if row["completed_at"] else None,
            "prompt": result.get("prompt", ""),
            "image_url": result.get("image_url", ""),
            "thumbnail_url": result.get("thumbnail_url", ""),
            "images": result.get("images", []),
            "result": result,
        }


@router.delete("/{task_id}")
async def delete_history_item(
    task_id: str,
    user: dict = Depends(get_current_user),
):
    """删除任务（软删除 + 精确级联 + 审计）

    1. 任务本身只打 deleted_at 标记，不物理删除，可追溯、可恢复；
    2. 关联的 conversation messages 按 meta 里的 task_id/job_id 精确相等
       匹配删除（旧实现用 task_id 前 8 位 LIKE 模糊匹配，可能误删其他
       对话的消息）；消息删除复用 conversation_repo.delete_message，
       其内部做资产引用计数：只释放不再被任何记录引用的资产；
    3. 写 audit_log 审计行；清理 Redis 缓存。
    """
    import json

    from repositories import conversation_repo

    user_id = str(user.get("id", ""))
    try:
        await rate_limit(user_id, "history-delete")
    except RateLimitExceeded as e:
        raise HTTPException(429, str(e), headers={"Retry-After": str(e.retry_after)})

    async with acquire() as conn:
        # 验证任务属于当前用户且未删除（精确 id 匹配）
        row = await conn.fetchrow(
            "SELECT id FROM tasks WHERE id = $1::uuid AND user_id = $2::uuid AND deleted_at IS NULL",
            task_id, user_id,
        )
        if not row:
            raise HTTPException(404, "任务不存在")

        # 精确查找关联消息：meta.task_id 或 meta.job_id 与任务 id 完全相等，
        # 且所属对话归当前用户所有
        msg_rows = await conn.fetch(
            """
            SELECT m.id::text AS id, m.conversation_id::text AS conversation_id
            FROM conversation_messages m
            JOIN conversations c ON c.id = m.conversation_id
            WHERE c.user_id = $1::uuid
              AND (m.meta->>'task_id' = $2 OR m.meta->>'job_id' = $2)
            """,
            user_id, task_id,
        )

        # 资产引用计数快照：与该任务关联的资产各有多少
        asset_counts = {}
        for kind, table in (("image", "image_assets"), ("file", "file_assets")):
            cnt = await conn.fetchval(
                f"SELECT COUNT(*) FROM {table} WHERE user_id = $1::uuid AND task_id = $2",
                user_id, task_id,
            )
            asset_counts[kind] = int(cnt or 0)

    # 在事务外逐条删消息：复用已有的引用计数清理流程
    deleted_messages = 0
    cleanup_summary: dict = {}
    for msg in msg_rows:
        try:
            result = await conversation_repo.delete_message(
                msg["conversation_id"], msg["id"], user_id
            )
            if result.get("success"):
                deleted_messages += 1
                for key, value in (result.get("cleanup") or {}).items():
                    if isinstance(value, (int, float)):
                        cleanup_summary[key] = cleanup_summary.get(key, 0) + value
        except Exception as e:
            logger.warning(f"[history] 删除关联消息失败 task={task_id} msg={msg['id']}: {e}")

    async with acquire() as conn:
        async with conn.transaction():
            # 软删除任务
            await conn.execute(
                "UPDATE tasks SET deleted_at = NOW() WHERE id = $1::uuid AND deleted_at IS NULL",
                task_id,
            )
            # 审计
            await conn.execute(
                """
                INSERT INTO audit_log (user_id, action, entity_type, entity_id, detail)
                VALUES ($1::uuid, 'history.delete', 'task', $2, $3::jsonb)
                """,
                user_id,
                task_id,
                json.dumps({
                    "messages_deleted": deleted_messages,
                    "messages_found": len(msg_rows),
                    "linked_assets": asset_counts,
                    "cleanup": cleanup_summary,
                }),
            )

    # 清理 Redis 缓存
    try:
        from core.redis import get_redis
        r = get_redis()
        await r.delete(f"task:{task_id}")
        await r.delete(f"task:{task_id}:generate_started")
    except Exception as e:
        logger.warning(f"[history] 清理 Redis 缓存失败: {e}")

    return {"ok": True, "deleted": task_id, "messages_deleted": deleted_messages}
