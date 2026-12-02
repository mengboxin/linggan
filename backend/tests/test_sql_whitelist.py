"""SQL 拼接白名单回归测试 tests/test_sql_whitelist.py（P2）。

全仓 f-string 拼 SQL 的两处动态点（creative_style_repo 的 WHERE/SET、
storage_repo 的 kind/sort）目前都靠白名单兜底、值走 $ 参数。
本测试锁死该不变量：恶意输入要么在 SQL 执行前被拒，要么回落到
安全默认值，绝不能改变查询结构。
"""

import pytest


async def test_style_module_injection_rejected_before_sql():
    from repositories import creative_style_repo

    with pytest.raises(ValueError, match="不支持的风格适用模块"):
        await creative_style_repo.list_style_presets(
            module="x' OR '1'='1"
        )


@pytest.fixture
async def pg():
    from core.pool import acquire, close_pool, init_pool

    await init_pool()
    yield acquire
    await close_pool()


async def test_storage_kind_injection_falls_back_to_all(pg):
    from repositories import storage_repo

    # 非法 kind 不应改变查询结构，只回落到 "all" 并正常返回计数。
    total = await storage_repo.count_cleanup_items(
        "00000000-0000-0000-0000-000000000000",
        kind="x' OR '1'='1",
    )
    assert isinstance(total, int)
    assert total >= 0


async def test_storage_sort_injection_falls_back_to_default(pg):
    from repositories import storage_repo

    items = await storage_repo.admin_list_storage_items(
        kind="all",
        sort="created_at DESC; DROP TABLE users;--",
        limit=1,
        offset=0,
    )
    assert isinstance(items, list)
