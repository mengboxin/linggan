"""Tests for backup failure alerting (P0-6).

Backups failed 118 times with nobody noticing: pg_dump was missing and
failures were only written to the log. A failed backup now sends a direct
email alert (the 5-minute window counter never fires for a once-a-day job),
with a 6-hour cooldown, and the scheduler logs loudly at startup when
pg_dump is unavailable.
"""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from services import backup_service


async def test_alert_backup_failure_sends_email_once_per_cooldown(monkeypatch):
    monkeypatch.setattr(backup_service, "_last_backup_failure_alert_ts", 0.0)
    send = AsyncMock(return_value=True)
    monkeypatch.setattr("services.error_alert.send_direct_alert_email", send)
    monkeypatch.setattr("services.emailer.linggan_email_layout", lambda **kwargs: "<html/>")

    await backup_service._alert_backup_failure("record-1", "pg_dump is not available")
    await backup_service._alert_backup_failure("record-2", "pg_dump is not available")

    assert send.await_count == 1
    subject, _body = send.await_args.args
    assert "备份失败" in subject


async def test_alert_backup_failure_tolerates_mail_failure(monkeypatch):
    monkeypatch.setattr(backup_service, "_last_backup_failure_alert_ts", 0.0)
    monkeypatch.setattr(
        "services.error_alert.send_direct_alert_email",
        AsyncMock(side_effect=RuntimeError("smtp down")),
    )
    monkeypatch.setattr("services.emailer.linggan_email_layout", lambda **kwargs: "<html/>")

    # 报警本身失败也不能把备份流程炸掉
    await backup_service._alert_backup_failure("record-1", "boom")


async def test_start_backup_scheduler_warns_without_pg_dump(monkeypatch, caplog):
    import logging

    monkeypatch.setattr(backup_service, "ensure_backup_tables", AsyncMock())
    monkeypatch.setattr(
        backup_service, "_require_executable", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no pg_dump"))
    )
    loop_started = asyncio.Event()

    async def fake_loop():
        loop_started.set()

    monkeypatch.setattr(backup_service, "_scheduler_loop", fake_loop)

    with caplog.at_level(logging.ERROR, logger="services.backup_service"):
        await backup_service.start_backup_scheduler()

    await asyncio.sleep(0)  # 让被调度的 scheduler 任务跑起来
    assert "pg_dump 不可用" in caplog.text
    assert loop_started.is_set()
    await backup_service.stop_backup_scheduler()


async def test_send_direct_alert_email(monkeypatch):
    from core import config
    from services import error_alert

    monkeypatch.setattr(config.settings, "SMTP_USER", "admin@example.com")
    monkeypatch.setattr(config.settings, "SMTP_PASSWORD", "secret")
    monkeypatch.setattr(config.settings, "SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(config.settings, "SMTP_PORT", 465)
    monkeypatch.setattr(config.settings, "SMTP_SSL", True)
    sent = {}

    async def fake_send(msg, **kwargs):
        sent["subject"] = msg["Subject"]

    monkeypatch.setattr(error_alert.aiosmtplib, "send", fake_send)

    assert await error_alert.send_direct_alert_email("subject-x", "<p>body</p>") is True
    assert sent["subject"] == "subject-x"
