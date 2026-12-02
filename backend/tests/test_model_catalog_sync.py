"""Tests for the scheduled FoxAPI model catalog sync (P0-1).

The sync exists because the catalog used to be refreshed only when a user
manually clicked refresh: GPT Image 2.6 (released 2026-11-04) never appeared
for a user whose last refresh was 2026-10-23.
"""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from services import model_catalog_sync
from services.foxapi_credentials import InvalidFoxApiKey


def _fake_acquire(rows):
    conn = AsyncMock()
    conn.fetch.return_value = rows
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=conn)
    context.__aexit__ = AsyncMock(return_value=False)
    return context


class FakeRedis:
    def __init__(self):
        self.store = {}

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    async def get(self, key):
        return self.store.get(key)

    async def delete(self, key):
        self.store.pop(key, None)
        return 1


@pytest.fixture
def fake_redis(monkeypatch):
    redis = FakeRedis()
    monkeypatch.setattr(model_catalog_sync, "get_redis", lambda: redis)
    return redis


def _setup_catalogs(monkeypatch, catalogs, refresh_impl=None):
    async def get_credential(user_id, include_secret=False):
        return {"model_catalog": catalogs.get(user_id, [])}

    async def refresh(user_id):
        if refresh_impl is not None:
            return await refresh_impl(user_id)
        return len(catalogs.get(user_id, []))

    monkeypatch.setattr(
        model_catalog_sync.foxapi_credentials, "get_runtime_credential", get_credential
    )
    monkeypatch.setattr(
        model_catalog_sync.foxapi_credentials, "refresh_api_key_catalog", refresh
    )


async def test_refresh_all_active_catalogs_reports_new_models(
    monkeypatch, fake_redis
):
    catalogs = {
        "user-1": [{"id": "gpt-image-2.5-flare"}],
        "user-2": [],
    }

    async def refresh(user_id):
        if user_id == "user-1":
            catalogs[user_id] = catalogs[user_id] + [{"id": "gpt-image-2.6-flare"}]
        return len(catalogs[user_id])

    _setup_catalogs(monkeypatch, catalogs, refresh)
    monkeypatch.setattr(
        model_catalog_sync,
        "acquire",
        MagicMock(
            return_value=_fake_acquire(
                [{"user_id": "user-1"}, {"user_id": "user-2"}]
            )
        ),
    )

    summary = await model_catalog_sync.refresh_all_active_catalogs()

    assert summary["total"] == 2
    assert summary["succeeded"] == 2
    assert summary["failed"] == 0
    assert summary["new_models"] == ["gpt-image-2.6-flare"]
    stored = json.loads(fake_redis.store[model_catalog_sync.LAST_RUN_KEY])
    assert stored["succeeded"] == 2
    assert stored["new_models"] == ["gpt-image-2.6-flare"]


async def test_refresh_all_active_catalogs_survives_bad_key(monkeypatch, fake_redis):
    catalogs = {"user-1": [], "user-2": []}

    async def refresh(user_id):
        if user_id == "user-2":
            raise InvalidFoxApiKey("key revoked")
        return 0

    _setup_catalogs(monkeypatch, catalogs, refresh)
    monkeypatch.setattr(
        model_catalog_sync,
        "acquire",
        MagicMock(
            return_value=_fake_acquire(
                [{"user_id": "user-1"}, {"user_id": "user-2"}]
            )
        ),
    )
    record_error = AsyncMock()
    monkeypatch.setattr("services.error_alert.record_error", record_error)

    summary = await model_catalog_sync.refresh_all_active_catalogs()

    assert summary["total"] == 2
    assert summary["succeeded"] == 1
    assert summary["failed"] == 1
    assert summary["failures"][0]["user_id"] == "user-2"
    record_error.assert_awaited_once()
    assert record_error.await_args.kwargs["status_code"] == 502


def test_is_due_without_last_run():
    assert model_catalog_sync._is_due(None) is True
    assert model_catalog_sync._is_due({}) is True
    assert model_catalog_sync._is_due({"finished_at": "not-a-date"}) is True


def test_is_due_respects_24h_interval():
    now = datetime.now(timezone.utc)
    assert (
        model_catalog_sync._is_due(
            {"finished_at": (now - timedelta(hours=25)).isoformat()}
        )
        is True
    )
    assert (
        model_catalog_sync._is_due(
            {"finished_at": (now - timedelta(hours=1)).isoformat()}
        )
        is False
    )


async def test_scheduler_tick_skips_when_not_due(monkeypatch, fake_redis):
    now = datetime.now(timezone.utc)
    fake_redis.store[model_catalog_sync.LAST_RUN_KEY] = json.dumps(
        {"finished_at": (now - timedelta(hours=1)).isoformat()}
    )
    refresh = AsyncMock()
    monkeypatch.setattr(model_catalog_sync, "refresh_all_active_catalogs", refresh)

    await model_catalog_sync._scheduler_tick()

    refresh.assert_not_awaited()


async def test_scheduler_tick_runs_when_due_and_releases_lock(
    monkeypatch, fake_redis
):
    now = datetime.now(timezone.utc)
    fake_redis.store[model_catalog_sync.LAST_RUN_KEY] = json.dumps(
        {"finished_at": (now - timedelta(hours=25)).isoformat()}
    )
    refresh = AsyncMock(return_value={"total": 0, "succeeded": 0, "failed": 0})
    monkeypatch.setattr(model_catalog_sync, "refresh_all_active_catalogs", refresh)

    await model_catalog_sync._scheduler_tick()

    refresh.assert_awaited_once()
    assert model_catalog_sync.LOCK_KEY not in fake_redis.store
