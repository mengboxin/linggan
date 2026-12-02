"""P0 数据迁移：将 conversation_messages.meta 中的 base64 图片转存到 R2

- 查找 meta.image_url 为 data: 开头的记录
- 上传到 R2，生成 asset_id
- 更新 meta：设置 asset_id，清空 image_url 中的 base64（保留缩略图）
- 幂等：已迁移的不重复处理
"""
import sys
sys.path.insert(0, "/www/wwwroot/pixelscribe/backend")
import os
os.chdir("/www/wwwroot/pixelscribe/backend")
import asyncio, json, base64, uuid
from core.pool import init_pool
from services import asset_storage

async def migrate():
    p = await init_pool()
    async with p.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, conversation_id, meta FROM conversation_messages
            WHERE meta::text LIKE '%data:image%'
            ORDER BY created_at DESC
        """)
        print(f"找到 {len(rows)} 条待迁移")
        migrated = 0
        for r in rows:
            msg_id = str(r["id"])
            meta = r["meta"] or {}
            if isinstance(meta, str):
                meta = json.loads(meta)
            # 已有 asset_id 就跳过
            if meta.get("asset_id"):
                print(f"跳过 {msg_id[:8]}（已有asset）")
                continue
            image_url = meta.get("image_url", "")
            if not image_url.startswith("data:image"):
                continue
            # 解析 base64
            try:
                header, b64data = image_url.split(",", 1)
                image_bytes = base64.b64decode(b64data)
                mime = header.split(";")[0].split(":")[1]  # image/png
                ext = mime.split("/")[1] if "/" in mime else "png"
            except Exception as e:
                print(f"解析失败 {msg_id[:8]}: {e}")
                continue
            # 获取 conversation 的 user_id
            conv = await conn.fetchrow(
                "SELECT user_id FROM conversations WHERE id = $1::uuid",
                str(r["conversation_id"])
            )
            user_id = str(conv["user_id"]) if conv else "00000000-0000-0000-000000000000"
            # 上传到 R2
            try:
                asset = await asset_storage.store_generated_image(
                    image_bytes=image_bytes,
                    user_id=user_id,
                    conversation_id=str(r["conversation_id"]),
                    task_id=meta.get("task_id") or meta.get("job_id") or msg_id,
                    prompt=meta.get("prompt", "")[:200],
                    model_id=meta.get("model_id", "migrated"),
                )
                if not asset:
                    print(f"上传失败 {msg_id[:8]}（R2返回None）")
                    continue
                # 更新 meta：设置 asset_id，清空 base64（保留字段但置空，减小体积）
                meta["asset_id"] = asset.id
                # 保留缩略图用的小图，清空原图 base64
                meta["image_url"] = ""
                meta["migrated_to_r2"] = True
                await conn.execute(
                    "UPDATE conversation_messages SET meta = $1 WHERE id = $2::uuid",
                    json.dumps(meta), msg_id
                )
                migrated += 1
                print(f"迁移成功 {msg_id[:8]} -> asset {asset.id[:8]} ({len(image_bytes)//1024}KB)")
            except Exception as e:
                print(f"迁移失败 {msg_id[:8]}: {str(e)[:100]}")
        print(f"完成：{migrated}/{len(rows)}")

asyncio.run(migrate())
