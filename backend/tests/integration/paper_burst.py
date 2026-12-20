"""Opt-in real Postgres entry burst matrix with deterministic market inputs."""

import re
from collections import Counter, defaultdict
from datetime import UTC, datetime
from decimal import Decimal
from math import ceil
from time import perf_counter

import pytest
from sqlalchemy import event, select

from app.db.models import PaperCopyFill, PaperPosition, PaperTradingAccount
from app.services import paper_trading_service as paper
from app.services.decision_history import digest
from app.services.realtime_execution_inbox_service import (
    claim_next_realtime_execution,
    complete_realtime_execution,
)
from app.services.realtime_fill_service import store_realtime_fills

from . import test_concurrent_copy as concurrent
from .test_paper_copy_activation import (
    SOURCE,
    STARTED_AT,
    NoFees,
    account,
    copy_market,  # noqa: F401
    position,
    seed,
    settings,
    source_fill,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.usefixtures("copy_market")]


def percentile(values, fraction):
    return round(sorted(values)[ceil(len(values) * fraction) - 1], 1)


@pytest.mark.parametrize("accounts", [1, 3, 6, 7])
@pytest.mark.parametrize("count", [10, 44, 100, 500])
async def test_entry_burst(integration_sessionmaker, accounts, count, monkeypatch):
    async with integration_sessionmaker() as session:
        await seed(session, *(account(key=f"trial_{i}") for i in range(1, accounts)))
        engine = session.get_bind()
    calls = Counter()
    sql_ms = Counter()

    def before(conn, cursor, statement, params, context, many):
        context.burst_started = perf_counter()

    def after(conn, cursor, statement, params, context, many):
        elapsed_ms = (perf_counter() - context.burst_started) * 1000
        match = re.search(r"\b(?:FROM|INTO|UPDATE)\s+(\w+)", statement)
        name = statement.split(maxsplit=1)[0] + "/" + (match[1] if match else "other")
        calls[name] += 1
        sql_ms[name] += elapsed_ms

    reads = Counter()

    def track(owner, method):
        original = getattr(owner, method)

        async def measured(*args, **kwargs):
            reads[method] += 1
            return await original(*args, **kwargs)

        monkeypatch.setattr(owner, method, measured)

    track(paper.QuoteCache, "fetch")
    track(paper, "load_paper_order_books")
    track(paper, "load_source_account_states")
    config = settings(trading_copy_max_decision_age_seconds=20)
    received = datetime.now(UTC)
    fills = [source_fill(f"burst-{i:04}", at=received, start_position=str(i)) for i in range(count)]
    event.listen(engine, "before_cursor_execute", before)
    event.listen(engine, "after_cursor_execute", after)
    start = perf_counter()
    try:
        async with integration_sessionmaker() as session:
            await paper.process_paper_copy_fills(
                session,
                source_wallet=SOURCE,
                fills=fills,
                settings=config,
                first_observed_at_by_fill_id={f["externalFillId"]: received for f in fills},
                client=object(),
                fee_schedule=NoFees(),
            )
    finally:
        event.remove(engine, "before_cursor_execute", before)
        event.remove(engine, "after_cursor_execute", after)
    statements = sum(calls.values())
    elapsed = (perf_counter() - start) * 1000
    async with integration_sessionmaker() as session:
        rows = list(await session.scalars(select(PaperCopyFill)))
    assert len(rows) == len({(r.account_key, r.source_fill_id) for r in rows}) == count * accounts
    by_signal = defaultdict(list)
    batches = set()
    outcomes = Counter()
    first = Counter()
    for row in rows:
        data = row.raw_payload["diagnostics"]
        batches.add(data["batch"]["id"])
        first[row.account_key] += int(data["accountTurn"] == 0)
        at = datetime.fromisoformat(row.raw_payload["trace"]["decidedAt"])
        by_signal[data["signalId"]].append(((at - received).total_seconds() * 1000, row))
        outcomes[row.skipped_reason or row.action] += 1
    assert len(by_signal) == count
    assert all(len(group) == accounts for group in by_signal.values())
    gaps = [max(t for t, _ in group) - min(t for t, _ in group) for group in by_signal.values()]
    disagreements = sum(
        len({(r.action, r.skipped_reason, r.size) for _, r in group}) > 1
        for group in by_signal.values()
    )
    delays = [t for group in by_signal.values() for t, _ in group]
    outcome_hash = digest(
        sorted(
            (r.account_key, r.source_fill_id, r.action, r.skipped_reason, r.size, r.fee_usd)
            for r in rows
        )
    )
    print(" SQL calls/ms", {key: (calls[key], round(ms)) for key, ms in sql_ms.most_common(9)})
    print(
        f" burst={count} accounts={accounts} elapsed={elapsed:.0f}ms sql={statements}"
        f" n={len(delays)} p50={percentile(delays, 0.5)}ms p95={percentile(delays, 0.95)}ms"
        f" p99={percentile(delays, 0.99)}ms"
        f" first={min(first.values())}-{max(first.values())} gap95={percentile(gaps, 0.95)}ms"
        f" different={disagreements} batches={len(batches)} {dict(outcomes)}"
        f" digest={outcome_hash[:16]}"
    )
    assert outcomes["open"] == accounts
    assert max(first.values()) - min(first.values()) <= 1
    assert sum(first.values()) == count
    assert len(batches) == ceil(count / paper.entry_page_size(accounts))
    assert statements <= 3 * count * accounts + 30 * len(batches)
    assert calls["SELECT/paper_account_equity_snapshots"] <= accounts * len(batches)
    assert calls["INSERT/paper_copy_fills"] <= count
    assert reads["load_source_account_states"] == len(batches)
    assert len(batches) <= reads["fetch"] <= 2 * len(batches)
    assert len(batches) <= reads["load_paper_order_books"] <= 2 * len(batches)


async def test_stored_exit_burst(integration_sessionmaker):
    count = 44
    async with integration_sessionmaker() as session:
        await seed(session, *(account(key=f"trial_{i}") for i in range(6)))
        for key in await session.scalars(select(PaperTradingAccount.key)):
            held = position(opened_at=STARTED_AT)
            held.account_key = key
            held.size = Decimal(count)
            held.notional_usd = held.size * held.entry_price
            held.margin_usd = held.notional_usd / held.leverage
            session.add(held)
        await session.commit()
        engine = session.get_bind()
    received = datetime.now(UTC)
    fills = [
        {
            "tid": f"exit-{i:03}",
            "coin": "BTC",
            "side": "A",
            "dir": "Close Long",
            "px": "100",
            "sz": "1",
            "startPosition": str(count - i),
            "time": int(received.timestamp() * 1000),
        }
        for i in range(count)
    ]
    calls = 0

    def capture(*args):
        nonlocal calls
        calls += 1

    event.listen(engine, "before_cursor_execute", capture)
    try:
        async with integration_sessionmaker() as session:
            await store_realtime_fills(
                session, wallet_address=SOURCE, fills=fills, is_snapshot=False
            )
        claim = await claim_next_realtime_execution(
            integration_sessionmaker, owner="burst", claim_timeout_seconds=60, retry_base_seconds=1
        )
        assert claim is not None
        async with integration_sessionmaker() as session:
            outcome = await paper.process_paper_copy_fills(
                session,
                source_wallet=SOURCE,
                fills=claim.stored.rows_for_execution,
                settings=settings(),
                client=object(),
                fee_schedule=NoFees(),
            )
        assert await complete_realtime_execution(
            integration_sessionmaker, inbox_id=claim.inbox_id, owner="burst"
        )
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    async with integration_sessionmaker() as session:
        rows = list(await session.scalars(select(PaperCopyFill)))
        remaining = list(await session.scalars(select(PaperPosition)))
    assert len(rows) == count * 7
    delays = [
        (datetime.fromisoformat(r.raw_payload["trace"]["decidedAt"]) - received).total_seconds()
        * 1000
        for r in rows
    ]
    print(
        f" stored exits n={len(rows)} sql={calls} p50={percentile(delays, 0.5)}ms"
        f" p95={percentile(delays, 0.95)}ms p99={percentile(delays, 0.99)}ms"
        f" pending={outcome.pending_closes} skipped={outcome.skipped_fills}"
    )
    assert not outcome.pending_closes and not outcome.skipped_fills
    assert not remaining
    assert calls <= 6 * count + 50
    assert sum(r.action == "close" for r in rows) == 7
    assert sum(r.size for r in rows) == count * 7


@pytest.mark.parametrize("count", [44, 440])
async def test_mixed_inbox_burst(integration_sessionmaker, monkeypatch, count):
    sessions = integration_sessionmaker
    await concurrent.prepare(sessions, monkeypatch, count)
    async with sessions() as session:
        engine = session.get_bind()
    calls = 0

    def capture(*args):
        nonlocal calls
        calls += 1

    event.listen(engine, "before_cursor_execute", capture)
    start = perf_counter()
    try:
        await concurrent.ingest(sessions, count)
        await concurrent.drain(sessions)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    elapsed = perf_counter() - start
    rows = await concurrent.verify(sessions, count)
    print(f" mixed={count} elapsed={elapsed:.3f}s sql={calls}")
    for kind, group in (
        ("all", rows),
        ("increase", [r for r in rows if r.action == "open"]),
        ("exit", [r for r in rows if r.action in {"close", "reduce"}]),
    ):
        delays = []
        for row in group:
            trace = row.raw_payload["trace"]
            at = datetime.fromisoformat(trace["decidedAt"])
            received = datetime.fromisoformat(trace["firstReceivedAt"])
            delays.append((at - received).total_seconds() * 1000)
        print(
            f" mixed={count} kind={kind} n={len(delays)} p50={percentile(delays, 0.5)}ms"
            f" p95={percentile(delays, 0.95)}ms p99={percentile(delays, 0.99)}ms"
        )
