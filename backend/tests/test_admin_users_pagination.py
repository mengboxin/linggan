"""管理端用户列表分页 tests/test_admin_users_pagination.py（P1-13）。

真 PG：插 3 个前缀唯一的测试用户，验 limit/offset/q/billing，
跑完即删。
"""

import uuid

import pytest

from repositories import user_repo

PREFIX = f"pagetest-{uuid.uuid4().hex[:8]}"


@pytest.fixture
async def pg():
    from core.pool import acquire, close_pool, init_pool

    await init_pool()
    yield acquire
    await close_pool()


@pytest.fixture
async def three_users(pg):
    emails = [f"{PREFIX}-{i}@example.com" for i in range(3)]
    async with pg() as conn:
        for email in emails:
            await conn.execute(
                "INSERT INTO users (email, password_hash, display_name, credits)"
                " VALUES ($1, 'x', '分页测试', 0)",
                email,
            )
        # 第 1 个改成 FoxAPI Key 计费且无凭据行：应进 attention。
        await conn.execute(
            "UPDATE users SET billing_mode='external_api_key' WHERE email=$1",
            emails[0],
        )
    yield emails
    async with pg() as conn:
        await conn.execute("DELETE FROM users WHERE email LIKE $1", f"{PREFIX}-%")


async def test_list_page_limit_offset(three_users):
    rows, total = await user_repo.list_page(2, 0, q=PREFIX)
    assert total == 3
    assert len(rows) == 2
    rows2, total2 = await user_repo.list_page(2, 2, q=PREFIX)
    assert total2 == 3
    assert len(rows2) == 1
    assert rows2[0]["email"] not in {r["email"] for r in rows}


async def test_list_page_billing_filters(three_users):
    _, total_ext = await user_repo.list_page(50, 0, q=PREFIX, billing="external_api_key")
    assert total_ext == 1
    _, total_att = await user_repo.list_page(50, 0, q=PREFIX, billing="attention")
    assert total_att == 1
    _, total_plat = await user_repo.list_page(50, 0, q=PREFIX, billing="platform_credits")
    assert total_plat == 2
    _, total_none = await user_repo.list_page(50, 0, q=f"{PREFIX}-zzz")
    assert total_none == 0


async def test_list_users_endpoint_forwards_pagination(monkeypatch):
    """端点把 limit/offset/q/billing 原样传给 list_page，并返回新包体。"""
    from unittest.mock import AsyncMock, MagicMock

    from routers import admin

    row = {
        "id": "user-1", "email": "a@example.com", "display_name": None,
        "role": "user", "status": "active", "created_at": "2026-07-13",
        "auth_provider": "password", "billing_mode": "platform_credits",
        "key_fingerprint": None, "api_key_status": None,
        "foxapi_model_count": 0, "request_count": 0, "failed_count": 0,
        "last_used_at": None, "last_verified_at": None,
        "last_model_id": None, "last_error": None,
    }
    spy = AsyncMock(return_value=([row], 7))
    monkeypatch.setattr(admin.user_repo, "list_page", spy)
    conn = AsyncMock()
    conn.fetch.side_effect = [[], [], []]
    conn.fetchrow = AsyncMock(return_value={
        "total": 7, "external": 2, "platform": 5, "attention": 1,
    })
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=conn)
    context.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(admin, "acquire", MagicMock(return_value=context))

    result = await admin.list_users(True, limit=2, offset=4, q="foo", billing="attention")

    spy.assert_awaited_once_with(2, 4, q="foo", billing="attention")
    assert result.total == 7
    assert result.limit == 2
    assert result.offset == 4
    assert len(result.users) == 1
    assert result.stats.attention == 1
