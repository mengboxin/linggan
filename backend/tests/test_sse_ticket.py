"""SSE 一次性票据 tests/test_sse_ticket.py（P1-4）。

旧实现把长期有效的 access token 放进 query（/api/events/stream?token=...），
query 会进 nginx 访问日志、浏览器历史和 Referer。新实现：先用
Authorization 头换 60 秒有效的一次性票据，再用票据建流；票据用
Redis GETDEL 原子消费，重放直接 401。
"""

import asyncio

import pytest
from fastapi import HTTPException, Request

from routers import events


class FakeRedis:
    def __init__(self):
        self.store = {}
        self.ttls = {}

    async def set(self, key, value, ex=None):
        self.store[key] = value
        self.ttls[key] = ex
        return True

    async def getdel(self, key):
        return self.store.pop(key, None)


class FakeBroker:
    async def subscribe(self, user_id):
        return asyncio.Queue()

    async def unsubscribe(self, user_id, queue):
        return None


@pytest.fixture
def fake_redis(monkeypatch):
    redis = FakeRedis()
    monkeypatch.setattr(events, "get_redis", lambda: redis)
    monkeypatch.setattr(events, "_event_broker", FakeBroker())
    return redis


@pytest.fixture
def fake_user(monkeypatch):
    user = {"id": "user-1", "email": "u@example.com"}

    async def get_by_id(user_id):
        return user if user_id == "user-1" else None

    monkeypatch.setattr(events.user_repo, "get_by_id", get_by_id)
    import routers.auth as auth_mod

    monkeypatch.setattr(
        auth_mod, "_require_current_legal_acceptance", _noop_legal_check()
    )
    return user


def _noop_legal_check():
    async def _check(user, payload):
        return None

    return _check


def _request_with_auth(token="access-token"):
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/events/ticket",
        "headers": [(b"authorization", f"Bearer {token}".encode())],
        "query_string": b"",
    }

    async def receive():
        return {"type": "http.disconnect"}

    return Request(scope, receive)


async def test_ticket_issued_with_60s_ttl(fake_redis, fake_user, monkeypatch):
    monkeypatch.setattr(events, "_authenticate", _fake_authenticate(fake_user))
    resp = await events.create_event_ticket(_request_with_auth())
    ticket = resp["ticket"]
    assert resp["expires_in"] == 60
    assert len(ticket) >= 32
    assert fake_redis.store[f"sse_ticket:{ticket}"] == "user-1"
    assert fake_redis.ttls[f"sse_ticket:{ticket}"] == 60


async def test_ticket_consumed_once(fake_redis, fake_user):
    r = fake_redis
    await r.set("sse_ticket:once", "user-1", ex=60)
    user = await events._authenticate_ticket("once")
    assert user["id"] == "user-1"
    with pytest.raises(HTTPException) as exc:
        await events._authenticate_ticket("once")
    assert exc.value.status_code == 401


async def test_unknown_ticket_rejected(fake_redis, fake_user):
    with pytest.raises(HTTPException) as exc:
        await events._authenticate_ticket("nope")
    assert exc.value.status_code == 401


async def test_stream_with_valid_ticket(fake_redis, fake_user):
    await fake_redis.set("sse_ticket:good", "user-1", ex=60)
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/events/stream",
        "headers": [],
        "query_string": b"ticket=good",
    }

    async def receive():
        return {"type": "http.disconnect"}

    resp = await events.event_stream(Request(scope, receive), ticket="good")
    assert resp.status_code == 200
    chunks = []
    async for chunk in resp.body_iterator:
        chunks.append(chunk)
        if len(chunks) >= 2:
            break
    assert chunks[0] == b"retry: 15000\n\n"
    assert b"user-1" in chunks[1]


async def test_stream_rejects_reused_ticket(fake_redis, fake_user):
    await fake_redis.set("sse_ticket:used", "user-1", ex=60)
    await events._authenticate_ticket("used")
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/events/stream",
        "headers": [],
        "query_string": b"ticket=used",
    }

    async def receive():
        return {"type": "http.disconnect"}

    with pytest.raises(HTTPException) as exc:
        await events.event_stream(Request(scope, receive), ticket="used")
    assert exc.value.status_code == 401


def _fake_authenticate(user):
    async def _auth(token):
        return user

    return _auth
