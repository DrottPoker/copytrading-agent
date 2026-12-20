import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import LiveCopyWork, RealtimeExecutionInbox, WalletFill
from app.services.realtime_execution_inbox_service import (
    claim_next_realtime_execution,
    complete_realtime_execution,
    renew_realtime_execution,
    retry_realtime_execution,
)
from app.services.realtime_fill_service import StoredRealtimeFills, store_realtime_fills
from app.workers import monitor_worker as worker

pytestmark = pytest.mark.integration


def inbox_payload(external_fill_id: str) -> dict[str, object]:
    return StoredRealtimeFills(
        wallet_address="0xsource",
        fetched=1,
        inserted=1,
        duplicate=0,
        is_snapshot=False,
        latest_fill_time_ms=1,
        inserted_rows=[{"externalFillId": external_fill_id}],
    ).execution_payload()


@pytest.mark.asyncio
async def test_realtime_fill_inbox_and_live_copy_work_are_committed_together(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    address = "0x" + "1" * 40
    fill_time_ms = int(datetime.now(UTC).timestamp() * 1000)
    async with integration_sessionmaker() as session:
        stored = await store_realtime_fills(
            session,
            wallet_address=address,
            fills=[
                {
                    "tid": "atomic-first-fill",
                    "coin": "HYPE",
                    "side": "B",
                    "dir": "Open Long",
                    "px": "40",
                    "sz": "1",
                    "time": fill_time_ms,
                }
            ],
            is_snapshot=False,
        )

    assert stored.inbox_id is not None
    assert stored.live_copy_work_enqueued == 1
    async with integration_sessionmaker() as session:
        wallet_fill_count = await session.scalar(select(func.count()).select_from(WalletFill))
        work_count = await session.scalar(select(func.count()).select_from(LiveCopyWork))
        inbox = await session.get(RealtimeExecutionInbox, UUID(stored.inbox_id))
    assert wallet_fill_count == 1
    assert work_count == 1
    assert inbox is not None
    assert inbox.payload["insertedRows"][0]["externalFillId"] == "atomic-first-fill"


@pytest.mark.asyncio
async def test_poll_inserted_fill_still_creates_realtime_execution_inbox(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    address = "0x" + "2" * 40
    fill_time_ms = int(datetime.now(UTC).timestamp() * 1000)
    fill = {
        "tid": "poll-before-websocket",
        "coin": "HYPE",
        "side": "B",
        "dir": "Open Long",
        "px": "40",
        "sz": "1",
        "time": fill_time_ms,
    }
    async with integration_sessionmaker() as session:
        first = await store_realtime_fills(
            session,
            wallet_address=address,
            fills=[fill],
            is_snapshot=False,
        )
    async with integration_sessionmaker() as session:
        duplicate = await store_realtime_fills(
            session,
            wallet_address=address,
            fills=[fill],
            is_snapshot=False,
        )

    assert first.inserted == 1
    assert duplicate.inserted == 0
    assert duplicate.duplicate == 1
    assert duplicate.inbox_id is not None
    assert duplicate.rows_for_execution[0]["externalFillId"] == "poll-before-websocket"
    async with integration_sessionmaker() as session:
        inbox = await session.get(RealtimeExecutionInbox, UUID(duplicate.inbox_id))
    assert inbox is not None
    assert inbox.payload["insertedRows"] == []
    assert inbox.payload["executionRows"][0]["externalFillId"] == "poll-before-websocket"


@pytest.mark.asyncio
async def test_realtime_duplicate_after_snapshot_enqueues_exactly_one_live_copy_work_item(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    address = "0x" + "3" * 40
    fill_time_ms = int(datetime.now(UTC).timestamp() * 1000)
    fill = {
        "tid": "snapshot-then-realtime",
        "coin": "HYPE",
        "side": "B",
        "dir": "Open Long",
        "px": "40",
        "sz": "1",
        "time": fill_time_ms,
    }
    async with integration_sessionmaker() as session:
        snapshot = await store_realtime_fills(
            session,
            wallet_address=address,
            fills=[fill],
            is_snapshot=True,
        )
    async with integration_sessionmaker() as session:
        realtime = await store_realtime_fills(
            session,
            wallet_address=address,
            fills=[fill],
            is_snapshot=False,
        )
    async with integration_sessionmaker() as session:
        work_rows = list((await session.scalars(select(LiveCopyWork))).all())

    assert snapshot.inserted == 1
    assert snapshot.live_copy_work_enqueued == 0
    assert realtime.inserted == 0
    assert realtime.duplicate == 1
    assert realtime.live_copy_work_enqueued == 1
    assert len(work_rows) == 1
    assert work_rows[0].source_fill_id == "snapshot-then-realtime"
    assert work_rows[0].origin == "realtime"


@pytest.mark.asyncio
async def test_realtime_inbox_claims_first_fill_without_copy_history(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        session.add(
            RealtimeExecutionInbox(
                wallet_address="0xsource",
                payload=inbox_payload("first-fill"),
            )
        )
        await session.commit()

    claimed = await claim_next_realtime_execution(
        integration_sessionmaker,
        owner="worker-1",
        claim_timeout_seconds=300,
        retry_base_seconds=1,
    )

    assert claimed is not None
    assert claimed.stored.inserted_rows[0]["externalFillId"] == "first-fill"
    assert await complete_realtime_execution(
        integration_sessionmaker,
        inbox_id=claimed.inbox_id,
        owner="worker-1",
    )
    async with integration_sessionmaker() as session:
        remaining = await session.scalar(select(func.count()).select_from(RealtimeExecutionInbox))
    assert remaining == 0


@pytest.mark.asyncio
async def test_realtime_inbox_retry_does_not_starve_newer_work_and_stale_claim_recovers(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    now = datetime.now(UTC)
    async with integration_sessionmaker() as session:
        session.add_all(
            [
                RealtimeExecutionInbox(
                    wallet_address="0xsource",
                    payload=inbox_payload("first-fill"),
                    created_at=now,
                ),
                RealtimeExecutionInbox(
                    wallet_address="0xsource",
                    payload=inbox_payload("second-fill"),
                    created_at=now + timedelta(microseconds=1),
                ),
            ]
        )
        await session.commit()

    first = await claim_next_realtime_execution(
        integration_sessionmaker,
        owner="worker-1",
        claim_timeout_seconds=300,
        retry_base_seconds=30,
    )
    assert first is not None
    assert first.stored.inserted_rows[0]["externalFillId"] == "first-fill"
    assert await retry_realtime_execution(
        integration_sessionmaker,
        inbox_id=first.inbox_id,
        owner="worker-1",
        attempt_count=first.attempt_count,
        error="temporary failure",
        retry_base_seconds=30,
    )

    second = await claim_next_realtime_execution(
        integration_sessionmaker,
        owner="worker-1",
        claim_timeout_seconds=300,
        retry_base_seconds=30,
    )
    assert second is not None
    assert second.stored.inserted_rows[0]["externalFillId"] == "second-fill"
    assert await complete_realtime_execution(
        integration_sessionmaker,
        inbox_id=second.inbox_id,
        owner="worker-1",
    )

    async with integration_sessionmaker() as session:
        pending = await session.get(RealtimeExecutionInbox, first.inbox_id)
        assert pending is not None
        pending.status = "processing"
        pending.claimed_by = "dead-worker"
        pending.claimed_at = now - timedelta(seconds=301)
        await session.commit()

    reclaimed = await claim_next_realtime_execution(
        integration_sessionmaker,
        owner="worker-2",
        claim_timeout_seconds=300,
        retry_base_seconds=30,
    )
    assert reclaimed is not None
    assert reclaimed.inbox_id == first.inbox_id
    assert reclaimed.attempt_count == 2
    before = first.stored.rows_for_execution[0]
    after = reclaimed.stored.rows_for_execution[0]
    assert before["_attempt"] == 1 and after["_attempt"] == 2
    assert datetime.fromisoformat(after["_claimed_at"]) >= datetime.fromisoformat(
        before["_claimed_at"]
    )
    assert "_claimed_at" not in reclaimed.stored.inserted_rows[0]
    for owner in ("dead-worker", "worker-1"):
        assert not await renew_realtime_execution(
            integration_sessionmaker, inbox_id=first.inbox_id, owner=owner
        )
        assert not await complete_realtime_execution(
            integration_sessionmaker, inbox_id=first.inbox_id, owner=owner
        )
        assert not await retry_realtime_execution(
            integration_sessionmaker,
            inbox_id=first.inbox_id,
            owner=owner,
            attempt_count=1,
            error="stale",
            retry_base_seconds=1,
        )
    assert await renew_realtime_execution(
        integration_sessionmaker, inbox_id=first.inbox_id, owner="worker-2"
    )
    assert await complete_realtime_execution(
        integration_sessionmaker, inbox_id=first.inbox_id, owner="worker-2"
    )


@pytest.mark.asyncio
async def test_ready_exits_get_bounded_priority_across_wallets_only(integration_sessionmaker):
    now = datetime.now(UTC)
    opening = {
        "tid": "open",
        "coin": "BTC",
        "side": "B",
        "dir": "Open Long",
        "px": "100",
        "sz": "1",
        "startPosition": "0",
        "time": int(now.timestamp() * 1000),
    }
    closing = dict(opening, tid="close", side="A", dir="Close Long", startPosition="1")
    oldest, same, other = ("0x" + n * 40 for n in "123")
    async with integration_sessionmaker() as session:
        for i, (wallet, fill) in enumerate(
            [(oldest, opening), (same, opening), (same, closing), (other, closing)]
        ):
            stored = await store_realtime_fills(
                session, wallet_address=wallet, fills=[fill], is_snapshot=False
            )
            item = await session.get(RealtimeExecutionInbox, UUID(stored.inbox_id))
            item.available_at = now - timedelta(seconds=3 if not i else 1 - i / 10)
            await session.commit()

    order = []
    for _ in range(4):
        claim = await claim_next_realtime_execution(
            integration_sessionmaker, owner="worker", claim_timeout_seconds=60, retry_base_seconds=1
        )
        assert claim is not None
        order.append(
            (claim.stored.wallet_address, claim.stored.rows_for_execution[0]["externalFillId"])
        )
        assert await complete_realtime_execution(
            integration_sessionmaker, inbox_id=claim.inbox_id, owner="worker"
        )
    assert order == [(oldest, "open"), (other, "close"), (same, "open"), (same, "close")]


@pytest.mark.asyncio
async def test_locked_or_deferred_snapshot_keeps_its_place(integration_sessionmaker):
    now = datetime.now(UTC)
    async with integration_sessionmaker() as session:
        head = RealtimeExecutionInbox(
            wallet_address="0xsource",
            payload=dict(inbox_payload("snapshot"), isSnapshot=True),
            created_at=now,
        )
        session.add_all(
            [
                head,
                RealtimeExecutionInbox(
                    wallet_address="0xsource",
                    payload=inbox_payload("later"),
                    created_at=now + timedelta(seconds=1),
                ),
            ]
        )
        await session.commit()

        async def claim(allow_snapshots=True):
            return await claim_next_realtime_execution(
                integration_sessionmaker,
                owner="another-worker",
                claim_timeout_seconds=60,
                retry_base_seconds=1,
                allow_snapshots=allow_snapshots,
            )

        assert await claim(False) is None
        await session.refresh(head, with_for_update=True)
        assert await claim() is None
        await session.commit()
        first = await claim()
        assert first.inbox_id == head.id
        assert await claim() is None


@pytest.mark.asyncio
async def test_slow_snapshot_does_not_hold_an_independent_exit(
    integration_sessionmaker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second, third = ("0x" + n * 40 for n in "123")
    started, release, exited = asyncio.Event(), asyncio.Event(), asyncio.Event()
    processed = []
    now = datetime.now(UTC)
    async with integration_sessionmaker() as session:
        for i, (wallet, snapshot) in enumerate(
            [(first, True), (first, False), (third, True), (second, False)]
        ):
            session.add(
                RealtimeExecutionInbox(
                    wallet_address=wallet,
                    payload=dict(
                        inbox_payload(f"fill-{i}"), walletAddress=wallet, isSnapshot=snapshot
                    ),
                    created_at=now + timedelta(microseconds=i),
                )
            )
        await session.commit()

    async def process(item: StoredRealtimeFills, **kwargs: object) -> None:
        if item.wallet_address == first and item.is_snapshot:
            started.set()
            await release.wait()
        processed.append((item.wallet_address, item.is_snapshot))
        if item.wallet_address == second:
            exited.set()

    monkeypatch.setattr(worker, "process_stored_realtime_fills", process)
    stop = asyncio.Event()
    stop.set()
    task = asyncio.create_task(
        worker.run_realtime_execution_loop(
            execution_queue=asyncio.Queue(maxsize=1),
            sessionmaker=integration_sessionmaker,
            redis=object(),
            stop_event=stop,
            intake_closed_event=stop,
            settings=SimpleNamespace(),
            price_cache=None,
            runtime=worker.WorkerRuntimeState(role="trading", capabilities=("trading",)),
        )
    )
    try:
        await asyncio.wait_for(started.wait(), 3)
        await asyncio.wait_for(exited.wait(), 2)
        assert processed == [(second, False)]
    finally:
        release.set()
        await asyncio.wait_for(task, 5)
    assert processed[:2] == [(second, False), (first, True)]
    assert set(processed[2:]) == {(first, False), (third, True)}
    assert len(processed) == 4
    async with integration_sessionmaker() as session:
        assert await session.scalar(select(func.count()).select_from(RealtimeExecutionInbox)) == 0
