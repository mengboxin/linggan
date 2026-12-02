"""错误文案不拼原始异常 tests/test_error_messages_no_leak.py（P1-14）。

原则：4xx 文案必须固定、用户可执行；原始异常只进服务端日志。
5xx 已由 core/api_errors 的全局 handler 统一中和为通用文案，
这里只验 4xx 与公开端点/任务状态等绕过 handler 的面。
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException


async def test_assets_download_hides_storage_error(monkeypatch):
    from routers import assets

    monkeypatch.setattr(
        assets, "_resolve_user", AsyncMock(return_value={"id": "user-1"})
    )
    monkeypatch.setattr(assets, "rate_limit", AsyncMock(return_value=None))
    monkeypatch.setattr(
        assets.asset_storage,
        "fetch_asset_key_bytes",
        AsyncMock(side_effect=OSError("R2 connect failed: https://internal.example.com:443/secret-bucket")),
    )

    with pytest.raises(HTTPException) as excinfo:
        await assets.get_file_by_key(
            request=MagicMock(), key="assets/users/user1/x.png", token=None, filename="x.png",
        )
    assert excinfo.value.status_code == 404
    assert "internal.example.com" not in str(excinfo.value.detail)
    assert "secret-bucket" not in str(excinfo.value.detail)
    assert excinfo.value.detail == "文件不存在或已损坏，请重新上传"


async def test_health_snapshot_hides_redis_error(monkeypatch):
    from core import health

    async def boom():
        raise ConnectionError("Error connecting to redis.internal:6379. Connection refused.")

    monkeypatch.setattr(health, "get_queue_stats", boom)
    fake_redis = MagicMock()
    fake_redis.keys = AsyncMock(
        side_effect=ConnectionError("Error connecting to redis.internal:6379. Connection refused.")
    )
    fake_redis.get = AsyncMock(return_value=None)

    snapshot = await health.queue_health_snapshot(fake_redis)

    assert snapshot["queues"] == {"error": "队列状态暂不可用"}
    assert snapshot["workers"] == {"error": "worker 状态暂不可用"}
    assert snapshot["circuit_breakers"] == {"error": "熔断器状态暂不可用"}
    assert "redis.internal" not in str(snapshot)


def test_ppt_json_parse_errors_do_not_echo_llm_output():
    from services.agents.ppt_agent import _fix_and_parse_json

    with pytest.raises(ValueError) as excinfo:
        _fix_and_parse_json("这里没有 JSON，只有模型胡言乱语 SECRET-TOKEN-123")
    assert "SECRET-TOKEN-123" not in str(excinfo.value)
    assert str(excinfo.value) == "LLM 未返回有效 JSON，请重试"

    with pytest.raises(ValueError) as excinfo2:
        # 候选 JSON 里含敏感串，且缺值导致任何修复路径都失败：
        # 旧代码会把 candidate[:300] 原样拼进 ValueError。
        _fix_and_parse_json('{"a": "SECRET-TOKEN-456", "b": }')
    assert "SECRET-TOKEN-456" not in str(excinfo2.value)
    assert str(excinfo2.value) == "JSON 解析失败，请重新生成"


async def test_backup_endpoints_hide_service_errors(monkeypatch):
    from routers import admin_backups

    monkeypatch.setattr(
        admin_backups.backup_service,
        "test_backup_storage",
        AsyncMock(side_effect=RuntimeError("pg_dump failed: /var/lib/postgresql/data secret")),
    )
    with pytest.raises(HTTPException) as excinfo:
        await admin_backups.test_backup_storage(True)
    assert excinfo.value.status_code == 400
    assert "secret" not in str(excinfo.value.detail)
    assert excinfo.value.detail == "备份存储测试失败，请检查存储配置后重试"
