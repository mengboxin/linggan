"""Tests for admin password handling (P0-3).

- change_admin_password must store a bcrypt hash and must NOT sync the
  plaintext password into process memory (settings.ADMIN_PASSWORD).
- Login with a legacy unsalted SHA256 hash still works and upgrades the
  stored hash to bcrypt on first success.
- Startup credential check: DB hash present -> bootstrap password wiped
  from memory; neither present -> startup fails; DB unreadable -> warn only.
"""

import hashlib
import json
from unittest.mock import AsyncMock

import pytest
from fastapi import Request

from core import config
from core.security import verify_password
from models.schemas import AdminLoginRequest
from routers import admin


class FakeRedis:
    async def scan(self, cursor=0, match=None):
        return (0, [])

    async def delete(self, *keys):
        return len(keys)

    async def set(self, *args, **kwargs):
        return True


def _request() -> Request:
    return Request({"type": "http", "client": ("127.0.0.1", 1234), "headers": []})


async def test_change_password_stores_bcrypt_and_keeps_memory_clear(monkeypatch):
    import services.otp as otp_service

    saved = {}
    monkeypatch.setattr(
        admin, "_save_admin_setting", AsyncMock(side_effect=lambda k, v: saved.__setitem__(k, v))
    )
    monkeypatch.setattr(admin, "_get_admin_email", lambda: "admin@example.com")
    monkeypatch.setattr(admin, "get_redis", lambda: FakeRedis())
    monkeypatch.setattr(otp_service, "verify_otp", AsyncMock(return_value=True))
    monkeypatch.setattr(config.settings, "ADMIN_PASSWORD", "old-bootstrap")

    result = await admin.change_admin_password(
        admin.ChangePasswordBody(new_password="NewPass123", confirm_password="NewPass123", code="123456")
    )

    assert result == {"ok": True, "message": "密码已修改，请重新登录"}
    stored = saved["admin_password_hash"]["hash"]
    assert stored.startswith("$2b$") or stored.startswith("$2a$")
    assert verify_password("NewPass123", stored)
    # 内存中的初始口令未被新密码覆盖
    assert config.settings.ADMIN_PASSWORD == "old-bootstrap"


async def test_legacy_sha256_login_upgrades_to_bcrypt(monkeypatch):
    legacy = hashlib.sha256("LegacyPass1".encode()).hexdigest()
    saved = {}
    monkeypatch.setattr(
        admin,
        "_load_admin_settings",
        AsyncMock(return_value={"username": "admin", "password_hash": legacy}),
    )
    monkeypatch.setattr(
        admin, "_save_admin_setting", AsyncMock(side_effect=lambda k, v: saved.__setitem__(k, v))
    )
    monkeypatch.setattr(admin, "rate_limit", AsyncMock())
    monkeypatch.setattr(admin, "get_redis", lambda: FakeRedis())

    response = await admin.login(AdminLoginRequest(username="admin", password="LegacyPass1"), _request())

    assert response.token
    stored = saved["admin_password_hash"]["hash"]
    assert stored.startswith("$2b$")
    assert verify_password("LegacyPass1", stored)


class FakeConn:
    def __init__(self, row=None, fail=False):
        self.row = row
        self.fail = fail

    async def fetchrow(self, *args, **kwargs):
        if self.fail:
            raise RuntimeError("db down")
        return self.row


class FakeAcquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


async def test_startup_wipes_bootstrap_password_when_db_hash_exists(monkeypatch):
    import main
    import core.pool as pool_module

    row = {"value": json.dumps({"hash": "$2b$12$abcdefghijklmnopqrstuv"})}
    monkeypatch.setattr(pool_module, "acquire", lambda: FakeAcquire(FakeConn(row)))
    monkeypatch.setattr(config.settings, "ADMIN_PASSWORD", "bootstrap-secret")

    await main._ensure_admin_credential()

    assert config.settings.ADMIN_PASSWORD == ""


async def test_startup_fails_when_no_credential_anywhere(monkeypatch):
    import main
    import core.pool as pool_module

    monkeypatch.setattr(pool_module, "acquire", lambda: FakeAcquire(FakeConn(None)))
    monkeypatch.setattr(config.settings, "ADMIN_PASSWORD", "")

    with pytest.raises(RuntimeError, match="missing admin credential"):
        await main._ensure_admin_credential()


async def test_startup_keeps_bootstrap_when_db_has_no_hash(monkeypatch):
    import main
    import core.pool as pool_module

    monkeypatch.setattr(pool_module, "acquire", lambda: FakeAcquire(FakeConn(None)))
    monkeypatch.setattr(config.settings, "ADMIN_PASSWORD", "bootstrap-secret")

    await main._ensure_admin_credential()

    assert config.settings.ADMIN_PASSWORD == "bootstrap-secret"


async def test_startup_warns_but_continues_when_db_unreadable(monkeypatch):
    import main
    import core.pool as pool_module

    monkeypatch.setattr(pool_module, "acquire", lambda: FakeAcquire(FakeConn(fail=True)))
    monkeypatch.setattr(config.settings, "ADMIN_PASSWORD", "bootstrap-secret")

    await main._ensure_admin_credential()

    assert config.settings.ADMIN_PASSWORD == "bootstrap-secret"
