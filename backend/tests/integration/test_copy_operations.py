"""Count SQL on the same deterministic page before and after a reconnect."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import perf_counter

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import (
    PaperCopyAllocation,
    PaperCopyFill,
    PaperPosition,
    PaperTradingAccount,
    TradingAccount,
)
from app.services import paper_trading_service as paper
from app.services.copy_health import load_copy_health
from app.services.paper_execution_simulator import parse_order_book
from app.services.realtime_execution_inbox_service import (
    claim_next_realtime_execution,
    complete_realtime_execution,
)
from app.services.realtime_fill_service import store_realtime_fills
from app.services.realtime_subscription_state_service import (
    mark_exit_watch_state,
    mark_realtime_subscription_state,
)

from . import test_paper_simulation as sim
from .test_paper_copy_activation import (  # noqa: F401
    SOURCE,
    STARTED_AT,
    NoFees,
    account,
    copy_market,
    position,
    seed,
    settings,
    source_fill,
)
from .test_paper_liquidity import process, reduction

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
type Sessions = async_sessionmaker[AsyncSession]


async def lookup_calls(session: AsyncSession) -> int | None:
    if "pg_stat_statements" not in await session.scalar(text("show shared_preload_libraries")):
        return None
    return await session.scalar(
        text("""
        SELECT coalesce(sum(calls), 0)::bigint FROM pg_stat_statements
        WHERE dbid = (SELECT oid FROM pg_database WHERE datname=current_database())
        AND query LIKE 'SELECT %FROM paper_copy_fills %'
        AND query LIKE '%paper_copy_fills.source_fill_id %'
        AND query NOT LIKE '%pg_stat_statements%'
    """)
    )


@pytest.mark.usefixtures("copy_market")
@pytest.mark.parametrize("closed", [False, True])
async def test_seven_accounts_from_ingestion_through_claim_and_paper_commit(
    integration_sessionmaker: Sessions, closed: bool
) -> None:
    now = datetime.now(UTC)
    entry = {
        "tid": "entry",
        "coin": "BTC",
        "side": "B",
        "dir": "Open Long",
        "px": "100",
        "sz": "1",
        "startPosition": "0",
        "time": int(now.timestamp() * 1000) - 2000,
    }
    async with integration_sessionmaker() as session:
        await seed(session, *(account(key=f"trial_{i}") for i in range(6)))
        await store_realtime_fills(session, wallet_address=SOURCE, fills=[entry], is_snapshot=False)
    claim = await claim_next_realtime_execution(
        integration_sessionmaker, owner="worker", claim_timeout_seconds=60, retry_base_seconds=1
    )
    assert claim is not None
    if closed:
        exit_fill = dict(
            entry,
            tid="exit",
            side="A",
            dir="Close Long",
            startPosition="1",
            time=entry["time"] + 1200,
        )
        async with integration_sessionmaker() as writer:
            await store_realtime_fills(
                writer, wallet_address=SOURCE, fills=[exit_fill], is_snapshot=False
            )
    for _ in range(2):
        async with integration_sessionmaker() as session:
            await paper.process_paper_copy_fills(
                session,
                source_wallet=SOURCE,
                fills=claim.stored.rows_for_execution,
                settings=settings(),
                client=object(),
                fee_schedule=NoFees(),
            )
    async with integration_sessionmaker() as session:
        rows = list(await session.scalars(select(PaperCopyFill)))
        assert len(rows) == len({row.account_key for row in rows}) == 7
        for row in rows:
            assert row.raw_payload["trace"]["claimedAt"]
            assert row.raw_payload["diagnostics"]["batch"]["attempt"] == 1
            if closed:
                assert row.skipped_reason == "source_position_already_closed"
            else:
                assert row.action == "open"
    assert await complete_realtime_execution(
        integration_sessionmaker, inbox_id=claim.inbox_id, owner="worker"
    )


@pytest.mark.usefixtures("copy_market")
@pytest.mark.parametrize("count", [100, 1000])
async def test_burst_and_reconnect(integration_sessionmaker: Sessions, count: int) -> None:
    fills = [reduction(str(i)) for i in range(count)]
    async with integration_sessionmaker() as session:
        await seed(session, account(key="experiment_a"), account(key="experiment_b"))
        before = await lookup_calls(session)
        engine = session.get_bind()
    statements: list[str] = []

    def capture(conn, cursor, statement, params, context, many):
        if "FROM paper_copy_fills" in statement and "paper_copy_fills.source_fill_id " in statement:
            statements.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    start = perf_counter()
    try:
        for _ in range(2):
            async with integration_sessionmaker() as session:
                received = datetime.now(UTC)
                await paper.process_paper_copy_fills(
                    session,
                    source_wallet=SOURCE,
                    fills=fills,
                    first_observed_at_by_fill_id={f["externalFillId"]: received for f in fills},
                    settings=settings(),
                    client=object(),  # type: ignore[arg-type]
                    fee_schedule=NoFees(),  # type: ignore[arg-type]
                )
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    elapsed = perf_counter() - start
    async with integration_sessionmaker() as session:
        after = await lookup_calls(session)
        rows = list(await session.scalars(select(PaperCopyFill)))
        assert (
            len(rows) == len({(row.account_key, row.source_fill_id) for row in rows}) == 3 * count
        )
        assert {row.action for row in rows} == {"skip"}
        health = await load_copy_health(session, settings(), datetime.now(UTC))
        assert health.realtime.samples == min(3 * count, 1000)
        assert health.event_limit_reached == (3 * count > 1000)
        assert health.realtime.invalid == health.unclassified == 0
    traces = [row.raw_payload["trace"] for row in rows]
    delays = sorted(
        (
            datetime.fromisoformat(t["decidedAt"]) - datetime.fromisoformat(t["firstReceivedAt"])
        ).total_seconds()
        for t in traces
    )
    print(f"receipt to decision p95: {delays[int(len(delays) * 0.95) - 1]:.3f}s")
    # Before the inputs are requested and again under the locks. The replay stops at the first.
    assert len(statements) == 3
    delta = after - before if before is not None and after is not None else None
    print(f"{count} + replay: {elapsed:.3f}s, {len(statements)} lookups, pg delta {delta}")


async def test_refresh_writes_only_changes(
    integration_sessionmaker: Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    sources = [replace(sim.allocation(), source_wallet=SOURCE), sim.allocation()]

    async def allocations(*args, **kwargs):
        return sources

    monkeypatch.setattr(paper, "load_copy_source_allocations", allocations)
    config = settings(
        paper_copy_accounts=[dict(key="configured", label="Configured", starting_balance_usd=1000)]
    )

    async def refresh(session):
        await paper.refresh_copy_allocations(session, settings=config)
        await session.commit()

    async def versions(session):
        return (
            await session.execute(
                text("""
            SELECT 'allocation', account_key || source_wallet, xmin::text
            FROM paper_copy_allocations
            UNION ALL SELECT 'mirror', key, xmin::text FROM trading_accounts
            UNION ALL SELECT 'paper', key, xmin::text FROM paper_trading_accounts
            ORDER BY 1, 2
        """)
            )
        ).all()

    async with integration_sessionmaker() as session:
        await seed(session)
        await refresh(session)
        before = await versions(session)
        assert len(before) == 8
        await refresh(session)
        assert await versions(session) == before
        configured = await session.get(PaperTradingAccount, "configured")
        configured.enabled = False
        await session.commit()
        sources.pop()
        sources[0] = replace(sources[0], score=None)
        await refresh(session)
        assert (await session.get(TradingAccount, "configured")).status == "exit_only"
        rows = list(await session.scalars(select(PaperCopyAllocation)))
        assert [row.source_wallet for row in rows if row.active] == [SOURCE]
        assert all(row.score is None for row in rows if row.source_wallet == SOURCE)
        changed = await versions(session)
        await refresh(session)
        assert await versions(session) == changed


@pytest.mark.usefixtures("copy_market")
async def test_concurrent_refresh_and_repeated_delivery(
    integration_sessionmaker: Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def allocations(*args, **kwargs):
        return [replace(sim.allocation(), source_wallet=SOURCE)]

    monkeypatch.setattr(paper, "load_copy_source_allocations", allocations)
    async with integration_sessionmaker() as session:
        await seed(
            session,
            account(key="experiment_a"),
            account(key="experiment_b"),
            position(opened_at=STARTED_AT),
        )

    async def deliver():
        async with integration_sessionmaker() as session:
            await process(session, reduction("repeat"), reduction("repeat"))

    async def refresh():
        async with integration_sessionmaker() as session:
            await paper.refresh_copy_allocations(session, settings=settings())
            await session.commit()

    async with asyncio.timeout(15):
        await asyncio.gather(deliver(), refresh(), deliver(), refresh())
    async with integration_sessionmaker() as session:
        fills = list(await session.scalars(select(PaperCopyFill)))
        assert sorted(row.action for row in fills) == ["reduce", "skip", "skip"]
        assert len(list(await session.scalars(select(PaperCopyAllocation)))) == 3


async def test_exit_coverage_and_staleness(integration_sessionmaker: Sessions) -> None:
    now = datetime.now(UTC)
    held = position(opened_at=STARTED_AT)
    held.manual_close_requested_at = now - timedelta(seconds=10)
    async with integration_sessionmaker() as session:
        await seed(session, held)
        await mark_realtime_subscription_state(
            session,
            status="connected",
            desired_wallets=[SOURCE],
            monitored_wallets=[SOURCE],
            worker_role="trading",
            worker_instance_id="worker",
            observed_at=now,
            recovery_seconds=1.5,
            reconnect_reason="heartbeat_timeout",
        )
        health = await load_copy_health(session, settings(), now)
        assert health.notes == []
        assert health.connected_sources == 1
        assert health.pending_exits == 1
        assert health.recovery_seconds == 1.5 and health.reconnect_reason == "heartbeat_timeout"
        later = now + timedelta(minutes=5)
        health = await load_copy_health(session, settings(), later)
        assert health.uncovered_sources == 1 and health.connected_sources == 0
        assert health.oldest_exit_seconds == 310
        assert any("10 seconds" in note for note in health.notes)
        await mark_exit_watch_state(
            session,
            watched_wallets=[SOURCE],
            worker_instance_id="worker",
            poll_interval_seconds=5,
            observed_at=later,
        )
        health = await load_copy_health(session, settings(), later)
        assert health.uncovered_sources == 0 and health.polled_sources == 1


async def test_deployment_requires_new_workers_completed_recovery_and_fresh_marks(
    integration_sessionmaker: Sessions,
) -> None:
    from app.db.models import PaperRiskQuote
    from app.services.deploy_readiness import deployment_issues
    from app.services.worker_heartbeat_service import mark_worker_heartbeat
    from app.services.worker_runtime import WorkerRuntimeState

    config = settings(worker_run_in_api_process=False)
    now = datetime.now(UTC)
    since = now - timedelta(seconds=5)
    runtime = WorkerRuntimeState(role="trading", capabilities=("trading",))
    runtime.mark_running("paper-copy-recovery")
    async with integration_sessionmaker() as session:

        async def heartbeat(role, when):
            await mark_worker_heartbeat(
                session,
                role=role,
                started_at=when,
                trading_loops=role == "trading",
                maintenance_loops=role == "maintenance",
                runtime_payload=runtime.payload() if role == "trading" else {},
            )
            await session.commit()

        async def issues():
            return await deployment_issues(session, config, since, datetime.now(UTC))

        await heartbeat("maintenance", since - timedelta(seconds=10))
        await heartbeat("trading", now)
        assert "maintenance heartbeat" in await issues()
        await heartbeat("maintenance", now)
        assert "paper-copy-recovery" in await issues()
        runtime.loop("paper-copy-recovery").last_success_at = now
        await heartbeat("trading", now)
        quote = PaperRiskQuote(
            coin="BTC", dex="", mark=100, received_at=since - timedelta(seconds=1), tiers=[]
        )
        session.add(quote)
        await session.commit()
        assert await issues() == ["1 markets without fresh risk marks"]
        quote.received_at = now
        await session.commit()
        assert not await issues()


@pytest.mark.usefixtures("copy_market")
async def test_partial_recovery_is_not_a_success(
    integration_sessionmaker: Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(*args, **kwargs):
        raise RuntimeError("unavailable")

    async def sources(*args, **kwargs):
        return [SOURCE]

    async def refresh(*args, **kwargs):
        return {}

    monkeypatch.setattr(paper, "refresh_copy_allocations", refresh)
    monkeypatch.setattr(paper, "recovery_sources", sources)
    monkeypatch.setattr(paper, "process_paper_copy_recovery_for_source", fail)
    monkeypatch.setattr(paper, "reconcile_open_paper_positions_for_source", fail)
    async with integration_sessionmaker() as session:
        await seed(session)
        result = await paper.process_paper_copy_recovery(
            session, settings=settings(), client=object()
        )
        assert result.recovery_failures == 1


async def test_paper_dashboard_keeps_positions_without_a_simulation_clock(
    integration_sessionmaker: Sessions,
) -> None:
    legacy = position(opened_at=STARTED_AT)
    measured = position(opened_at=STARTED_AT)
    measured.coin = "ETH"
    measured.simulated_open_at = STARTED_AT + timedelta(milliseconds=450)
    async with integration_sessionmaker() as session:
        await seed(session, legacy, measured)
        await session.execute(text("SET TRANSACTION READ ONLY"))
        summary = await paper.get_paper_trading_summary(
            session, settings=settings(), include_market_prices=False, refresh_allocations=False
        )
        payload = summary.model_dump(mode="json", by_alias=True)
        assert {item["coin"]: item["entryExecutionDelayMs"] for item in payload["positions"]} == {
            "BTC": None,
            "ETH": 450,
        }
        assert len(payload["accounts"]) == 1


@pytest.mark.usefixtures("copy_market")
async def test_entry_page_shares_exact_depth_and_keeps_the_ledger_balanced(
    integration_sessionmaker: Sessions, monkeypatch
):
    now = datetime.now(UTC)
    size = Decimal("0.12")

    async def limited(*args, **kwargs):
        return {
            "BTC": parse_order_book(
                {
                    "time": int(now.timestamp() * 1000),
                    "levels": [[{"px": "99", "sz": "1000"}], [{"px": "100", "sz": str(size)}]],
                }
            )
        }

    monkeypatch.setattr(paper, "load_paper_order_books", limited)
    fills = [source_fill(str(i), at=now, start_position=str(i)) for i in range(20)]
    async with integration_sessionmaker() as session:
        await seed(session, account(key="second"))
        await paper.process_paper_copy_fills(
            session,
            source_wallet=SOURCE,
            fills=fills,
            client=object(),
            fee_schedule=NoFees(),
            settings=settings(paper_copy_fee_rate=Decimal("0.001")),
            first_observed_at_by_fill_id={f["externalFillId"]: now for f in fills},
        )
    async with integration_sessionmaker() as session:
        accounts = list(await session.scalars(select(PaperTradingAccount).with_for_update()))
        positions = list(await session.scalars(select(PaperPosition)))
        assert len(positions) == 2 and all(p.size == size for p in positions)
        await paper.reconcile_paper_cash(session, accounts, verify_events=True)
        rows = list(await session.scalars(select(PaperCopyFill)))
        for owner in accounts:
            assert owner.ledger_blocked_at is None
            decisions = [r for r in rows if r.account_key == owner.key]
            assert len(decisions) == 20
            assert sum(r.size or 0 for r in decisions) == size
            assert any(r.skipped_reason == "paper_ioc_unfilled" for r in decisions)
            assert owner.fee_usd == sum(r.fee_usd for r in decisions) > 0


@pytest.mark.usefixtures("copy_market")
async def test_paid_entry_blocks_the_next_signal_at_the_source_loss_limit(
    integration_sessionmaker: Sessions,
):
    async with integration_sessionmaker() as session:
        await seed(session)
        now = datetime.now(UTC)
        fills = [source_fill(str(i), at=now, start_position=str(i)) for i in range(2)]
        await paper.process_paper_copy_fills(
            session,
            source_wallet=SOURCE,
            fills=fills,
            client=object(),
            fee_schedule=NoFees(),
            settings=settings(
                paper_copy_fee_rate=Decimal("0.01"),
                live_trading_max_source_loss_pct=Decimal("0.000001"),
            ),
            first_observed_at_by_fill_id={"0": now, "1": now},
        )
        first, second = await session.scalars(
            select(PaperCopyFill).order_by(PaperCopyFill.source_fill_id)
        )
        assert first.action == "open" and first.fee_usd > 0
        assert second.skipped_reason == "source_loss_limit"


@pytest.mark.usefixtures("copy_market")
async def test_entry_pages_survive_interruption_without_double_booking(
    integration_sessionmaker: Sessions, monkeypatch
):
    async with integration_sessionmaker() as session:
        await seed(session, account(key="trial_b"), account(key="trial_a"))
    monkeypatch.setattr(paper, "ENTRY_PAGE_DECISIONS", 6)
    now = datetime.now(UTC)
    fills = [source_fill(str(i), at=now, start_position=str(i)) for i in reversed(range(7))]
    original = paper.QuoteCache.fetch
    calls = 0

    async def interrupted(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("interrupted")
        return await original(*args, **kwargs)

    async def run():
        async with integration_sessionmaker() as session:
            return await paper.process_paper_copy_fills(
                session,
                source_wallet=SOURCE,
                fills=fills,
                first_observed_at_by_fill_id={f["externalFillId"]: now for f in fills},
                settings=settings(),
                client=object(),
                fee_schedule=NoFees(),
            )

    monkeypatch.setattr(paper.QuoteCache, "fetch", interrupted)
    with pytest.raises(RuntimeError, match="interrupted"):
        await run()
    async with integration_sessionmaker() as session:
        ids = list(await session.scalars(select(PaperCopyFill.source_fill_id)))
        assert sorted(ids) == ["0"] * 3 + ["1"] * 3

    result = await run()
    assert result.processed_fills + result.skipped_fills == 15
    assert result.accounts_updated <= 3
    assert (await run()).processed_fills == 0
    async with integration_sessionmaker() as session:
        rows = list(await session.scalars(select(PaperCopyFill)))
        assert len(rows) == len({(r.account_key, r.source_fill_id) for r in rows}) == 21
        assert sum(r.action == "open" for r in rows) == 3
        first = []
        for i in range(7):
            group = [r for r in rows if r.source_fill_id == str(i)]
            assert len({(r.action, r.skipped_reason, r.size) for r in group}) == 1
            traces = [r.raw_payload["diagnostics"] for r in group]
            assert len({t["batch"]["id"] for t in traces}) == 1
            assert sorted(t["accountTurn"] for t in traces) == [0, 1, 2]
            first.append(
                next(
                    r.account_key
                    for r, t in zip(group, traces, strict=True)
                    if not t["accountTurn"]
                )
            )
        assert len(set(first[:3])) == 3
        assert first[:4] == first[3:]


@pytest.mark.usefixtures("copy_market")
async def test_mark_refresh_includes_inventory_opened_during_pricing(
    integration_sessionmaker: Sessions, monkeypatch
):
    async with integration_sessionmaker() as session:
        await seed(session)
        original = paper.QuoteCache.fetch
        requests = []

        async def changed(cache, client, coins, ttl):
            assert not session.in_transaction()
            requests.append(coins)
            if len(requests) == 1:
                new_position = position(opened_at=STARTED_AT)
                new_position.coin = "ETH"
                async with integration_sessionmaker.begin() as writer:
                    writer.add(new_position)
            data = await original(cache, client, coins, ttl)
            return {coin: data[coin] for coin in coins}

        monkeypatch.setattr(paper.QuoteCache, "fetch", changed)
        now = datetime.now(UTC)
        await paper.process_paper_copy_fills(
            session,
            source_wallet=SOURCE,
            fills=[source_fill("1", at=now)],
            first_observed_at_by_fill_id={"1": now},
            settings=settings(),
            client=object(),
            fee_schedule=NoFees(),
        )
        assert requests == [{"BTC"}, {"ETH"}]
        assert await session.scalar(select(PaperCopyFill.action)) == "open"


@pytest.mark.usefixtures("copy_market")
@pytest.mark.parametrize("available", [True, False])
@pytest.mark.parametrize("issue", ["stale_mark", "missing_mark", "missing_quote"])
async def test_expired_mark_refreshes_once_outside_locks(
    integration_sessionmaker: Sessions, monkeypatch, available, issue
):
    async with integration_sessionmaker() as session:
        await seed(session)
        original = paper.QuoteCache.fetch
        calls = 0

        async def stale(*args, **kwargs):
            nonlocal calls
            calls += 1
            assert not session.in_transaction()
            quotes = await original(*args, **kwargs)
            if calls == 1:
                if issue == "missing_quote":
                    return {}
                if issue == "missing_mark":
                    return {"BTC": replace(quotes["BTC"], mark=None)}
                return {
                    "BTC": replace(
                        quotes["BTC"], requested_at=datetime.now(UTC) - timedelta(minutes=1)
                    )
                }
            return quotes if available else {}

        monkeypatch.setattr(paper.QuoteCache, "fetch", stale)
        now = datetime.now(UTC)
        await paper.process_paper_copy_fills(
            session,
            source_wallet=SOURCE,
            fills=[source_fill("1", at=now)],
            first_observed_at_by_fill_id={"1": now},
            settings=settings(),
            client=object(),
            fee_schedule=NoFees(),
        )
        assert calls == 2
        row = await session.scalar(select(PaperCopyFill))
        if available:
            assert row.action == "open"
        else:
            assert row.skipped_reason == "paper_valuation_unavailable"
            assert row.raw_payload["diagnostics"]["valuation"]["reason"] == issue
