import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest

from services.models import Lead, utc_now
from services.outbox import OutboxWorker, retry_failed_leads


class TestOutbox:
    @pytest.mark.asyncio
    async def test_retry_failed_leads_respects_max_attempts(self, real_db, monkeypatch):
        lead1 = await real_db.create_lead(1, "User1", "111", "Req1")
        lead2 = await real_db.create_lead(2, "User2", "222", "Req2")
        lead3 = await real_db.create_lead(3, "User3", "333", "Req3")

        await real_db.mark_lead_failed(lead1.id, "Err1")  # attempts=1
        await real_db.mark_lead_failed(lead2.id, "Err2")
        await real_db.mark_lead_failed(lead2.id, "Err2")
        await real_db.mark_lead_failed(lead2.id, "Err2")
        await real_db.mark_lead_failed(lead2.id, "Err2")  # attempts=4
        for _ in range(5):
            await real_db.mark_lead_failed(lead3.id, "Err3")

        import services.outbox as outbox_mod

        monkeypatch.setattr(outbox_mod.db, "get_pending_leads", real_db.get_pending_leads)
        monkeypatch.setattr(outbox_mod.db, "mark_lead_sent", real_db.mark_lead_sent)
        monkeypatch.setattr(outbox_mod.db, "mark_lead_failed", real_db.mark_lead_failed)

        sheet_mock = AsyncMock(return_value=True)
        monkeypatch.setattr(outbox_mod.sheets, "add_lead_to_sheet", sheet_mock)

        sent, failed = await retry_failed_leads(max_attempts=5)
        assert sent == 2
        assert failed == 0
        assert sheet_mock.await_count == 2
        for call_args in sheet_mock.await_args_list:
            assert call_args.kwargs.get("check_duplicate") is True

        async with real_db.async_session() as session:
            l1 = await session.get(Lead, lead1.id)
            l2 = await session.get(Lead, lead2.id)
            l3 = await session.get(Lead, lead3.id)
        assert l1.status == "sent"
        assert l2.status == "sent"
        assert l3.status == "failed"

    @pytest.mark.asyncio
    async def test_retry_failed_leads_picks_up_stale_pending_and_skips_fresh_pending(self, real_db, monkeypatch):
        fresh = await real_db.create_lead(1, "Fresh", "111", "Req fresh")
        stale = await real_db.create_lead(2, "Stale", "222", "Req stale")
        async with real_db.async_session.begin() as session:
            stale_row = await session.get(Lead, stale.id)
            stale_row.created_at = utc_now() - timedelta(seconds=90)

        import services.outbox as outbox_mod

        monkeypatch.setattr(outbox_mod.db, "get_pending_leads", real_db.get_pending_leads)
        monkeypatch.setattr(outbox_mod.db, "mark_lead_sent", real_db.mark_lead_sent)
        monkeypatch.setattr(outbox_mod.db, "mark_lead_failed", real_db.mark_lead_failed)

        sheet_mock = AsyncMock(return_value=True)
        monkeypatch.setattr(outbox_mod.sheets, "add_lead_to_sheet", sheet_mock)

        sent, failed = await retry_failed_leads(max_attempts=5)
        assert sent == 1
        assert failed == 0
        sheet_mock.assert_awaited_once_with(
            stale.name,
            stale.phone,
            stale.request_text,
            lead_uuid=stale.lead_uuid,
            check_duplicate=True,
        )

        async with real_db.async_session() as session:
            saved_fresh = await session.get(Lead, fresh.id)
            saved_stale = await session.get(Lead, stale.id)
        assert saved_fresh.status == "pending"
        assert saved_stale.status == "sent"

    @pytest.mark.asyncio
    async def test_retry_failed_leads_without_limit_retries_all(self, real_db, monkeypatch):
        lead = await real_db.create_lead(10, "User10", "1010", "Req10")
        for _ in range(10):
            await real_db.mark_lead_failed(lead.id, "Err")

        import services.outbox as outbox_mod

        monkeypatch.setattr(outbox_mod.db, "get_pending_leads", real_db.get_pending_leads)
        monkeypatch.setattr(outbox_mod.db, "mark_lead_sent", real_db.mark_lead_sent)
        monkeypatch.setattr(outbox_mod.db, "mark_lead_failed", real_db.mark_lead_failed)

        sheet_mock = AsyncMock(return_value=True)
        monkeypatch.setattr(outbox_mod.sheets, "add_lead_to_sheet", sheet_mock)

        sent, failed = await retry_failed_leads(max_attempts=None)
        assert sent == 1
        assert failed == 0
        sheet_mock.assert_awaited_once_with(
            lead.name,
            lead.phone,
            lead.request_text,
            lead_uuid=lead.lead_uuid,
            check_duplicate=True,
        )

        async with real_db.async_session() as session:
            l = await session.get(Lead, lead.id)
        assert l.status == "sent"

    @pytest.mark.asyncio
    async def test_retry_failed_leads_mutual_exclusion(self, monkeypatch):
        import services.outbox as outbox_mod

        active = 0
        max_active = 0

        async def slow_get_pending_leads(*args, **kwargs):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.05)
            active -= 1
            return []

        monkeypatch.setattr(outbox_mod.db, "get_pending_leads", slow_get_pending_leads)

        await asyncio.gather(
            retry_failed_leads(),
            retry_failed_leads(),
        )

        assert max_active == 1

    @pytest.mark.asyncio
    async def test_worker_lifecycle_start_and_stop(self):
        worker = OutboxWorker(interval_sec=0.01, max_attempts=3)
        assert worker._task is None
        assert worker._running is False

        first_call = asyncio.Event()

        async def fake_retry(*args, **kwargs):
            first_call.set()
            return (0, 0)

        with patch("services.outbox.retry_failed_leads", side_effect=fake_retry) as mock_retry:
            worker.start()
            assert worker._running is True
            assert worker._task is not None
            task = worker._task

            worker.start()
            assert worker._task is task

            await asyncio.wait_for(first_call.wait(), timeout=2.0)
            assert mock_retry.call_count >= 1

            await worker.stop()
            assert worker._running is False
            assert worker._task is None

            await worker.stop()

    @pytest.mark.asyncio
    async def test_worker_handles_unexpected_exceptions_in_loop(self):
        worker = OutboxWorker(interval_sec=0.01, max_attempts=3)
        calls = 0
        recovered = asyncio.Event()

        async def faulty_retry(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("Temporary Sheets failure")
            recovered.set()
            return (0, 0)

        with patch("services.outbox.retry_failed_leads", side_effect=faulty_retry):
            worker.start()
            await asyncio.wait_for(recovered.wait(), timeout=2.0)
            await worker.stop()

        assert calls >= 2
