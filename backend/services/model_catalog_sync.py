"""Scheduled FoxAPI model catalog sync.

Before this module existed, a user's FoxAPI model catalog was only refreshed
when they manually clicked "refresh" on the compute-source page or re-bound
their key. The snapshot then went stale: GPT Image 2.6 (released 2026-11-04)
never appeared for a user whose last refresh was 2026-10-23.

This scheduler refreshes every ``active`` FoxAPI credential once a day
(24h interval, first run shortly after startup when any credential is stale),
records the last run in Redis so the admin console can show it, and raises an
error alert when any credential fails to refresh so an upstream outage is
noticed instead of silently leaving the catalog stale.

New models discovered during a run are logged and reported in the run
summary; the platform ``ai_models`` table is intentionally NOT auto-enabled
here -- new platform rows stay admin drafts until their credit price is
verified (see ``migrations/20261201_001_stage_foxapi_gpt_image_26.sql``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any

from core.pool import acquire
from core.redis import get_redis
from services import foxapi_credentials

logger = logging.getLogger(__name__)

LAST_RUN_KEY = "model_catalog_sync:last_run"
LOCK_KEY = "model_catalog_sync:lock"
LOCK_TTL_SECONDS = 3600
SYNC_INTERVAL_SECONDS = 24 * 3600
LAST_RUN_TTL_SECONDS = 7 * 24 * 3600
TICK_SECONDS = 300

_scheduler_task: asyncio.Task | None = None


async def _list_active_credential_user_ids() -> list[str]:
    async with acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT user_id::text AS user_id
            FROM user_api_credentials
            WHERE provider = $1 AND status = 'active'
            ORDER BY user_id
            """,
            foxapi_credentials.PROVIDER,
        )
    return [row["user_id"] for row in rows]


async def _catalog_model_ids(user_id: str) -> set[str]:
    credential = await foxapi_credentials.get_runtime_credential(
        user_id, include_secret=False
    )
    if not credential:
        return set()
    catalog = credential.get("model_catalog") or []
    return {
        str(item.get("id"))
        for item in catalog
        if isinstance(item, dict) and item.get("id")
    }


async def refresh_all_active_catalogs() -> dict[str, Any]:
    """Refresh every active FoxAPI credential's model catalog once.

    Per-credential failures are collected, not raised, so one bad key never
    kills the whole batch. Returns the run summary (also persisted to Redis
    under :data:`LAST_RUN_KEY` for the admin console).
    """
    started_at = datetime.now(timezone.utc)
    user_ids = await _list_active_credential_user_ids()
    succeeded: list[str] = []
    failed: list[dict[str, str]] = []
    new_models: list[str] = []
    for user_id in user_ids:
        before = await _catalog_model_ids(user_id)
        try:
            await foxapi_credentials.refresh_api_key_catalog(user_id)
        except Exception as exc:  # noqa: BLE001 - batch must survive bad keys
            failed.append({"user_id": user_id, "error": str(exc)[:300]})
            logger.warning("model catalog sync failed user=%s: %s", user_id, exc)
            continue
        after = await _catalog_model_ids(user_id)
        added = sorted(after - before)
        if added:
            new_models.extend(added)
            logger.info(
                "model catalog sync user=%s new models: %s",
                user_id,
                ", ".join(added),
            )
        succeeded.append(user_id)
    finished_at = datetime.now(timezone.utc)
    summary: dict[str, Any] = {
        "started_at": started_at.isoformat(),
        "finished_at": finished_at.isoformat(),
        "total": len(user_ids),
        "succeeded": len(succeeded),
        "failed": len(failed),
        "failures": failed,
        "new_models": sorted(set(new_models)),
    }
    try:
        r = get_redis()
        await r.set(
            LAST_RUN_KEY,
            json.dumps(summary, ensure_ascii=False),
            ex=LAST_RUN_TTL_SECONDS,
        )
    except Exception:
        logger.warning(
            "model catalog sync could not persist last-run summary", exc_info=True
        )
    if failed:
        try:
            from services.error_alert import record_error

            await record_error(
                path="/api/admin/model-sync",
                status_code=502,
                detail=(
                    f"model catalog sync: {len(failed)}/{len(user_ids)} "
                    "credentials failed"
                ),
            )
        except Exception:
            logger.warning(
                "model catalog sync failed to record error alert", exc_info=True
            )
    logger.info(
        "model catalog sync finished: %s/%s succeeded, new models=%s",
        len(succeeded),
        len(user_ids),
        summary["new_models"],
    )
    return summary


async def get_last_run_summary() -> dict[str, Any] | None:
    """Last sync run summary, or None if no run has been recorded yet."""
    try:
        r = get_redis()
        raw = await r.get(LAST_RUN_KEY)
    except Exception:
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


async def _acquire_lock() -> bool:
    try:
        r = get_redis()
        return bool(
            await r.set(LOCK_KEY, str(time.time()), ex=LOCK_TTL_SECONDS, nx=True)
        )
    except Exception:
        return False


async def _release_lock() -> None:
    try:
        r = get_redis()
        await r.delete(LOCK_KEY)
    except Exception:
        pass


def _is_due(last_run: dict[str, Any] | None) -> bool:
    if not last_run:
        return True
    finished = last_run.get("finished_at")
    if not finished:
        return True
    try:
        finished_at = datetime.fromisoformat(str(finished))
    except ValueError:
        return True
    if finished_at.tzinfo is None:
        finished_at = finished_at.replace(tzinfo=timezone.utc)
    return (
        datetime.now(timezone.utc) - finished_at
    ).total_seconds() >= SYNC_INTERVAL_SECONDS


async def _scheduler_tick() -> None:
    last_run = await get_last_run_summary()
    if not _is_due(last_run):
        return
    if not await _acquire_lock():
        logger.info("model catalog sync skipped: another run holds the lock")
        return
    try:
        await refresh_all_active_catalogs()
    finally:
        await _release_lock()


async def _scheduler_loop() -> None:
    logger.info("model catalog sync scheduler started")
    try:
        while True:
            try:
                await _scheduler_tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("model catalog sync scheduler tick failed")
            await asyncio.sleep(TICK_SECONDS)
    finally:
        logger.info("model catalog sync scheduler stopped")


async def start_model_catalog_sync_scheduler() -> None:
    global _scheduler_task
    if _scheduler_task and not _scheduler_task.done():
        return
    _scheduler_task = asyncio.create_task(_scheduler_loop())


async def stop_model_catalog_sync_scheduler() -> None:
    global _scheduler_task
    if not _scheduler_task:
        return
    _scheduler_task.cancel()
    try:
        await _scheduler_task
    except asyncio.CancelledError:
        pass
    _scheduler_task = None
