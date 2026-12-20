"""Exercise the durable worker with synthetic exchange responses and real paper commits."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import httpx
import pytest
from sqlalchemy import select

from app.db.models import (
    PaperCopyFill,
    PaperPosition,
    PaperTradingAccount,
    RealtimeExecutionInbox,
    WatchedWallet,
)
from app.services import paper_trading_service as paper
from app.services.realtime_fill_service import store_realtime_fills
from app.workers import monitor_worker as worker

from .test_paper_copy_activation import (
    SOURCE,
    STARTED_AT,
    NoFees,
    account,
    copy_market,  # noqa: F401
    position,
    seed,
    settings,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.usefixtures("copy_market")]
OTHER = "0x" + "9" * 40
FETCH_QUOTES = paper.QuoteCache.fetch


def lot(count):
    # Keep inventory constant and even the smallest reduction above the exchange minimum.
    return Decimal(55) / count if count in (44, 440) else Decimal(1)


async def prepare(sessions, monkeypatch, count):
    original = paper.copy_allocations

    async def allocations(*args, **kwargs):
        result = await original(*args, **kwargs)
        return {**result, OTHER: replace(result[SOURCE], source_wallet=OTHER)}

    async def publish(*args, **kwargs):
        pass

    monkeypatch.setattr(paper, "copy_allocations", allocations)
    monkeypatch.setattr(worker, "publish_event_batch", publish)
    monkeypatch.setattr(
        worker,
        "paper_copy_resource_kwargs",
        lambda _: {"client": object(), "fee_schedule": NoFees()},
    )
    balances = dict.fromkeys(
        ("starting_balance_usd", "cash_balance_usd", "equity_usd"), Decimal(10000)
    )
    async with sessions() as session:
        await seed(
            session,
            WatchedWallet(address=OTHER, enabled=True, copy_eligibility_started_at=STARTED_AT),
            *(account(key=f"trial_{i}", **balances) for i in range(6)),
            **balances,
        )
        for key in await session.scalars(select(PaperTradingAccount.key)):
            held = position(opened_at=STARTED_AT)
            held.account_key = key
            held.size = lot(count) * count
            held.notional_usd = held.entry_price * held.size
            held.margin_usd = held.notional_usd / held.leverage
            session.add(held)
        await session.commit()


async def ingest(sessions, count, *, page_size=44, include_entry=True):
    timestamp = int(datetime.now(UTC).timestamp() * 1000)
    entry = {
        "tid": "entry",
        "coin": "ETH",
        "side": "B",
        "dir": "Open Long",
        "px": "100",
        "sz": "1",
        "startPosition": "0",
        "time": timestamp,
    }
    async with sessions() as session:
        if include_entry:
            await store_realtime_fills(
                session, wallet_address=OTHER, fills=[entry], is_snapshot=False
            )
        pages = []
        for start in range(0, count, page_size):
            exits = [
                dict(
                    entry,
                    tid=f"exit-{i:04}",
                    coin="BTC",
                    side="A",
                    dir="Close Long",
                    sz=str(lot(count)),
                    startPosition=str(lot(count) * (count - i)),
                )
                for i in range(start, min(start + page_size, count))
            ]
            receipt = await store_realtime_fills(
                session, wallet_address=SOURCE, fills=exits, is_snapshot=False
            )
            pages.append(UUID(receipt.inbox_id))
    return pages


async def drain(sessions, *, stop=None, queue=None):
    if stop is None:
        stop = asyncio.Event()
        stop.set()
    async with asyncio.timeout(90):
        await worker.run_realtime_execution_loop(
            execution_queue=queue if queue is not None else asyncio.Queue(maxsize=1),
            sessionmaker=sessions,
            redis=object(),
            stop_event=stop,
            intake_closed_event=stop,
            settings=settings(paper_copy_fee_rate=Decimal("0.001")),
            price_cache=None,
            runtime=worker.WorkerRuntimeState(role="trading", capabilities=("trading",)),
        )


async def verify(sessions, count, *, outage=False):
    async with sessions() as session:
        assert await session.scalar(select(RealtimeExecutionInbox.id)) is None
        rows = list(await session.scalars(select(PaperCopyFill)))
        assert (
            len(rows) == len({(r.account_key, r.source_fill_id) for r in rows}) == 7 * (count + 1)
        )
        assert all(r.raw_payload["trace"]["claimedAt"] for r in rows)
        exits = [r for r in rows if r.source_wallet == SOURCE]
        assert sum(r.action == "close" for r in exits) == 7
        assert all(r.action in {"close", "reduce"} for r in exits), {
            r.skipped_reason for r in exits
        }
        assert all(abs(r.size - lot(count)) < Decimal("1e-18") for r in exits)
        assert all(r.retry_position_id is None for r in exits)
        entries = [r for r in rows if r.source_wallet == OTHER]
        positions = list(await session.scalars(select(PaperPosition)))
        assert len(entries) == 7
        if outage:
            assert not positions
            assert all(r.skipped_reason == "paper_valuation_unavailable" for r in entries)
        else:
            assert len(positions) == 7 and all(p.coin == "ETH" for p in positions), {
                r.skipped_reason for r in entries
            }
            assert all(r.action == "open" and r.fee_usd > 0 for r in entries)
        accounts = list(await session.scalars(select(PaperTradingAccount).with_for_update()))
        await paper.reconcile_paper_cash(session, accounts, verify_events=True)
        for owner in accounts:
            assert owner.ledger_blocked_at is None
            assert sum(r.size for r in exits if r.account_key == owner.key) == lot(count) * count
            assert owner.fee_usd == sum(r.fee_usd for r in rows if r.account_key == owner.key) > 0
    return rows


async def test_throttled_entry_cannot_hold_another_sources_exits(
    integration_sessionmaker, monkeypatch
):
    sessions = integration_sessionmaker
    await prepare(sessions, monkeypatch, 3)
    await ingest(sessions, 0)
    stop = asyncio.Event()
    queue = asyncio.Queue(maxsize=1)
    waiting, release, completed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    complete = worker.complete_realtime_execution

    class Throttled:
        calls = 0

        async def meta_and_asset_ctxs(self, **kwargs):
            self.calls += 1
            waiting.set()
            await release.wait()
            request = httpx.Request("POST", "https://exchange.invalid")
            httpx.Response(429, request=request).raise_for_status()

    client = Throttled()

    async def fetch(cache, _client, coins, ttl):
        return await FETCH_QUOTES(cache, client, coins, ttl)

    async def finish(*args, inbox_id, **kwargs):
        result = await complete(*args, inbox_id=inbox_id, **kwargs)
        if inbox_id == page and result:
            completed.set()
        return result

    monkeypatch.setattr(paper.QuoteCache, "fetch", fetch)
    monkeypatch.setattr(worker, "complete_realtime_execution", finish)
    task = asyncio.create_task(drain(sessions, stop=stop, queue=queue))
    try:
        await asyncio.wait_for(waiting.wait(), 5)
        (page,) = await ingest(sessions, 3, include_entry=False)
        queue.put_nowait(worker.RealtimeExecutionWorkItem(inbox_id=str(page)))
        await asyncio.wait_for(completed.wait(), 3)
    finally:
        stop.set()
        release.set()
        await task
    await verify(sessions, 3, outage=True)
    assert client.calls == 2


async def test_restart_after_commit_reclaims_only_unacknowledged_work(
    integration_sessionmaker, monkeypatch
):
    sessions = integration_sessionmaker
    await prepare(sessions, monkeypatch, 6)
    pages = await ingest(sessions, 6, page_size=2)
    committed = asyncio.Event()
    complete = worker.complete_realtime_execution

    async def interrupt(*args, inbox_id, **kwargs):
        if inbox_id == pages[0]:
            committed.set()
            await asyncio.Event().wait()
        return await complete(*args, inbox_id=inbox_id, **kwargs)

    monkeypatch.setattr(worker, "complete_realtime_execution", interrupt)
    task = asyncio.create_task(drain(sessions))
    try:
        await asyncio.wait_for(committed.wait(), 5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    async with sessions() as session:
        first = await session.get(RealtimeExecutionInbox, pages[0])
        assert first.status == "processing"
        # A crash can also interrupt acknowledgment on the other execution slot.
        for item in await session.scalars(
            select(RealtimeExecutionInbox).where(RealtimeExecutionInbox.status == "processing")
        ):
            item.claimed_at = datetime.now(UTC) - timedelta(minutes=10)
        await session.commit()
    monkeypatch.setattr(worker, "complete_realtime_execution", complete)
    await drain(sessions)
    rows = await verify(sessions, 6)
    assert all(
        r.raw_payload["diagnostics"]["batch"]["attempt"] == 1 for r in rows if r.coin == "BTC"
    )
