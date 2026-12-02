"""Tests for refresh token rotation, revocation and reuse detection (P0-2).

Before this module, ``POST /api/auth/refresh`` only verified the JWT
signature: a stolen refresh token stayed valid for 30 days and password
changes / bans could not revoke outstanding sessions.
"""

import pytest
from fastapi import HTTPException

from core.security import create_refresh_token, decode_token
from services import refresh_tokens


class FakePipeline:
    def __init__(self, redis):
        self.redis = redis
        self.ops = []

    def set(self, key, value, ex=None):
        self.ops.append(("set", key, value))
        return self

    def sadd(self, key, value):
        self.ops.append(("sadd", key, value))
        return self

    def delete(self, key):
        self.ops.append(("delete", key))
        return self

    async def execute(self):
        for kind, key, *rest in self.ops:
            if kind == "set":
                self.redis.store[key] = rest[0]
            elif kind == "sadd":
                self.redis.sets.setdefault(key, set()).add(rest[0])
            elif kind == "delete":
                self.redis.store.pop(key, None)
                self.redis.sets.pop(key, None)
        return [True] * len(self.ops)


class FakeRedis:
    def __init__(self):
        self.store = {}
        self.sets = {}

    def pipeline(self):
        return FakePipeline(self)

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    async def get(self, key):
        return self.store.get(key)

    async def delete(self, key):
        self.store.pop(key, None)
        self.sets.pop(key, None)
        return 1

    async def sadd(self, key, value):
        self.sets.setdefault(key, set()).add(value)
        return 1

    async def smembers(self, key):
        return set(self.sets.get(key, set()))

    async def eval(self, script, numkeys, *keys_and_args):
        # Mirrors _CONSUME_LUA: consume only when the jti still belongs to
        # this user, otherwise report 0 (reuse / revoked). On success it
        # also records the reuse grace key (keys[2]) and the grace-set
        # member (keys[3]) used by revoke_all.
        keys = keys_and_args[:numkeys]
        args = keys_and_args[numkeys:]
        if self.store.get(keys[0]) == args[1]:
            self.store.pop(keys[0], None)
            self.sets.get(keys[1], set()).discard(args[0])
            if len(keys) > 2:
                self.store[keys[2]] = "1"
            if len(keys) > 3:
                self.sets.setdefault(keys[3], set()).add(args[0])
            return 1
        return 0

    async def expire(self, key, seconds):
        return True


@pytest.fixture
def fake_redis(monkeypatch):
    redis = FakeRedis()
    monkeypatch.setattr(refresh_tokens, "get_redis", lambda: redis)
    return redis


async def test_issue_registers_jti_and_consume_rotates(fake_redis):
    token = await refresh_tokens.issue_refresh_token("user-1")
    payload = decode_token(token)
    assert payload["type"] == "refresh"
    assert payload["sub"] == "user-1"
    assert payload["jti"]

    consumed = await refresh_tokens.consume_refresh_token(token)
    assert consumed["jti"] == payload["jti"]

    # 宽限期内再次出现：多标签页并发刷新，放行（不判盗用）。
    again = await refresh_tokens.consume_refresh_token(token)
    assert again["jti"] == payload["jti"]

    # 宽限过期后再次出现：仍是盗用复用（FakeRedis 不处理 TTL，
    # 这里手动删宽限 key 模拟过期）。
    await fake_redis.delete(refresh_tokens._grace_key(payload["jti"]))
    with pytest.raises(refresh_tokens.RefreshTokenReuse) as exc:
        await refresh_tokens.consume_refresh_token(token)
    assert exc.value.user_id == "user-1"


async def test_consume_rejects_garbage_token(fake_redis):
    with pytest.raises(refresh_tokens.InvalidRefreshToken):
        await refresh_tokens.consume_refresh_token("not-a-token")


async def test_legacy_token_exchanges_once_then_reuse(fake_redis):
    legacy = create_refresh_token("user-1")  # no jti: pre-rotation token

    first = await refresh_tokens.consume_refresh_token(legacy)
    assert first["sub"] == "user-1"

    # 宽限期内再次出现：并发刷新，放行。
    again = await refresh_tokens.consume_refresh_token(legacy)
    assert again["sub"] == "user-1"

    # 宽限过期后再次出现：仍是盗用复用。
    import hashlib

    token_hash = hashlib.sha256(legacy.encode()).hexdigest()
    await fake_redis.delete(refresh_tokens._legacy_grace_key(token_hash))
    with pytest.raises(refresh_tokens.RefreshTokenReuse) as exc:
        await refresh_tokens.consume_refresh_token(legacy)
    assert exc.value.user_id == "user-1"


async def test_concurrent_double_consume_is_not_reuse(fake_redis):
    """两个并发消费（多标签页同时刷新）都成功，不触发吊销。"""
    import asyncio

    token = await refresh_tokens.issue_refresh_token("user-1")
    first, second = await asyncio.gather(
        refresh_tokens.consume_refresh_token(token),
        refresh_tokens.consume_refresh_token(token),
    )
    assert first["jti"] == second["jti"]


async def test_revoke_clears_grace_window(fake_redis):
    """吊销后宽限 key 也清掉：旧 token 不能再靠宽限放行。"""
    token = await refresh_tokens.issue_refresh_token("user-1")
    await refresh_tokens.consume_refresh_token(token)
    await refresh_tokens.revoke_all_refresh_tokens("user-1")
    with pytest.raises(refresh_tokens.RefreshTokenReuse):
        await refresh_tokens.consume_refresh_token(token)


async def test_revoke_all_removes_every_session(fake_redis):
    token_a = await refresh_tokens.issue_refresh_token("user-1")
    token_b = await refresh_tokens.issue_refresh_token("user-1")
    await refresh_tokens.issue_refresh_token("user-2")

    revoked = await refresh_tokens.revoke_all_refresh_tokens("user-1")
    assert revoked == 2

    # Both revoked tokens now fail; user-2 is untouched.
    with pytest.raises(refresh_tokens.RefreshTokenReuse):
        await refresh_tokens.consume_refresh_token(token_a)
    with pytest.raises(refresh_tokens.RefreshTokenReuse):
        await refresh_tokens.consume_refresh_token(token_b)


async def test_refresh_endpoint_revokes_all_sessions_on_reuse(monkeypatch):
    from routers import auth
    from unittest.mock import AsyncMock

    monkeypatch.setattr(
        auth.refresh_tokens,
        "consume_refresh_token",
        AsyncMock(side_effect=refresh_tokens.RefreshTokenReuse("user-1")),
    )
    revoke = AsyncMock()
    monkeypatch.setattr(auth.refresh_tokens, "revoke_all_refresh_tokens", revoke)

    with pytest.raises(HTTPException) as error:
        await auth.refresh(auth.RefreshRequest(refresh_token="stolen"))

    assert error.value.status_code == 401
    assert "已被吊销" in str(error.value.detail)
    revoke.assert_awaited_once_with("user-1")


async def test_refresh_endpoint_rotates_on_success(monkeypatch):
    from routers import auth
    from unittest.mock import AsyncMock

    user = {"id": "user-1", "email": "a@example.com", "role": "user", "status": "active"}
    monkeypatch.setattr(
        auth.refresh_tokens,
        "consume_refresh_token",
        AsyncMock(return_value={"sub": "user-1", "type": "refresh"}),
    )
    monkeypatch.setattr(auth.user_repo, "get_by_id", AsyncMock(return_value=user))
    monkeypatch.setattr(auth, "_require_current_legal_acceptance", AsyncMock())
    monkeypatch.setattr(
        auth,
        "_token_response",
        AsyncMock(
            return_value=auth.TokenResponse(
                access_token="new-access",
                refresh_token="new-refresh",
                user={"id": "user-1"},
            )
        ),
    )

    response = await auth.refresh(auth.RefreshRequest(refresh_token="old"))

    assert response.access_token == "new-access"
    assert response.refresh_token == "new-refresh"
