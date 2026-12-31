"""Equity history, archiving, re-admission, snapshots, and backtests on a real database."""

from argparse import Namespace
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.cli import decision_study as study_cli
from app.core.config import Settings
from app.db.models import (
    DiscoveryImportRun,
    DiscoveryWalletCandidate,
    PaperPosition,
    PaperTradingAccount,
    ScoreRun,
    ScoreRunMember,
    SelectionFrame,
    SourceTrade,
    TradingAccount,
    WalletEquityMetric,
    WalletFill,
    WalletScore,
    WalletScoreSnapshot,
    WatchedWallet,
)
from app.services import wallet_score_service
from app.services.decision_study import freeze_study
from app.services.discovery_service import (
    DiscoveryCandidate,
    readmit_archived_wallets,
    upsert_discovery_candidates,
)
from app.services.paper_trading_service import (
    load_copy_source_allocations,
    refresh_copy_allocations,
)
from app.services.research_evidence import evidence
from app.services.score_backtest_service import BacktestConfig, run_score_backtest
from app.services.source_trade_reconstruction_service import load_source_trade_refresh_candidates
from app.services.wallet_cleanup_service import prune_min_closed_trades_wallets
from app.services.wallet_equity_service import (
    load_wallet_equity_metrics,
    refresh_wallet_equity_metrics,
)
from app.services.wallet_score_service import (
    load_wallet_score_metrics,
    recalculate_wallet_scores,
    resolve_copy_reference_equity,
    upsert_score_snapshots,
)
from app.services.wallet_service import list_wallets

pytestmark = pytest.mark.integration

WALLET = "0x" + "1" * 40
OTHER_WALLET = "0x" + "2" * 40
PROTECTED_WALLET = "0x" + "3" * 40
DAY_MS = 86_400_000


def polled_wallet(address: str, **overrides: object) -> WatchedWallet:
    values: dict = {
        "address": address,
        "enabled": True,
        "last_polled_at": datetime.now(UTC) - timedelta(hours=1),
    }
    values.update(overrides)
    return WatchedWallet(**values)


def closed_trade(address: str, index: int, *, closed_at_ms: int, net_pnl: str) -> SourceTrade:
    return SourceTrade(
        trade_key=f"{address}:BTC:long:{index}",
        wallet_address=address,
        coin="BTC",
        side="long",
        status="closed",
        opened_at_ms=closed_at_ms - 3_600_000,
        closed_at_ms=closed_at_ms,
        duration_ms=3_600_000,
        entry_size=Decimal("1"),
        closed_size=Decimal("1"),
        remaining_size=Decimal("0"),
        entry_notional_usd=Decimal("1000"),
        close_notional_usd=Decimal("1000") + Decimal(net_pnl),
        average_entry_price=Decimal("1000"),
        average_exit_price=Decimal("1000") + Decimal(net_pnl),
        realized_pnl_usd=Decimal(net_pnl),
        fee_usd=Decimal("0"),
        net_pnl_usd=Decimal(net_pnl),
        entry_fill_count=1,
        close_fill_count=1,
    )


class FakePortfolioClient:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def portfolio(self, *, user: str) -> list:
        self.calls.append(user)
        start = 1_780_000_000_000
        points = [(start + index * DAY_MS, 1000 + 10 * index, 10 * index) for index in range(10)]
        history = {
            "accountValueHistory": [[time_ms, str(value)] for time_ms, value, _ in points],
            "pnlHistory": [[time_ms, str(pnl)] for time_ms, _, pnl in points],
        }
        return [["perpMonth", history]]


@pytest.mark.asyncio
async def test_equity_history_is_stored_and_reused_until_stale(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    settings = Settings(_env_file=None)
    client = FakePortfolioClient()
    now = datetime.now(UTC)
    async with integration_sessionmaker() as session:
        session.add(polled_wallet(WALLET))
        await session.commit()

        first = await refresh_wallet_equity_metrics(
            session,
            addresses_by_priority=[WALLET],
            settings=settings,
            now=now,
            client=client,  # type: ignore[arg-type]
        )
        second = await refresh_wallet_equity_metrics(
            session,
            addresses_by_priority=[WALLET],
            settings=settings,
            now=now + timedelta(hours=1),
            client=client,  # type: ignore[arg-type]
        )
        stored = await load_wallet_equity_metrics(session, addresses=[WALLET])

    assert (first, second) == (1, 0)
    assert client.calls == [WALLET]
    metrics, _fetched_at = stored[WALLET]
    assert metrics.status == "ok"
    assert metrics.return_pct is not None
    assert metrics.return_pct > Decimal("0")


@pytest.mark.asyncio
async def test_prune_archives_wallets_and_keeps_their_history(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        session.add_all(
            [
                polled_wallet(WALLET),
                polled_wallet(PROTECTED_WALLET, copy_enabled=True),
                WalletScore(wallet_address=WALLET, score=Decimal("10"), trade_count=3),
                WalletScore(wallet_address=PROTECTED_WALLET, score=Decimal("10"), trade_count=3),
                closed_trade(WALLET, 1, closed_at_ms=1_780_000_000_000, net_pnl="-20"),
                WalletScoreSnapshot(
                    wallet_address=WALLET,
                    snapshot_date=date(2026, 10, 1),
                    score=Decimal("10"),
                    score_payload={},
                ),
                WalletEquityMetric(wallet_address=WALLET, status="ok", point_count=10),
            ]
        )
        await session.commit()

        result = await prune_min_closed_trades_wallets(
            session,
            dry_run=False,
            min_closed_trades=20,
            use_lock=False,
        )
        repeat = await prune_min_closed_trades_wallets(
            session,
            dry_run=False,
            min_closed_trades=20,
            use_lock=False,
        )
        archived = await session.scalar(
            select(WatchedWallet).where(WatchedWallet.address == WALLET)
        )
        protected = await session.scalar(
            select(WatchedWallet).where(WatchedWallet.address == PROTECTED_WALLET)
        )
        kept_trades = await session.scalar(
            select(func.count())
            .select_from(SourceTrade)
            .where(SourceTrade.wallet_address == WALLET)
        )
        kept_snapshots = await session.scalar(
            select(func.count())
            .select_from(WalletScoreSnapshot)
            .where(WalletScoreSnapshot.wallet_address == WALLET)
        )
        kept_equity = await session.scalar(
            select(func.count())
            .select_from(WalletEquityMetric)
            .where(WalletEquityMetric.wallet_address == WALLET)
        )
        remaining_score = await session.scalar(
            select(WalletScore).where(WalletScore.wallet_address == WALLET)
        )
        active_wallets, _ = await list_wallets(session)
        archived_wallets, _ = await list_wallets(session, archived=True)
        refresh_candidates = await load_source_trade_refresh_candidates(
            session,
            include_disabled=True,
            wallet_address=None,
        )

    assert result.archived_wallets == 1
    assert result.deleted_wallets == 0
    assert repeat.candidate_wallets == 0
    assert archived is not None
    assert archived.archived_at is not None
    assert archived.archive_reason == "min_closed_trades_prune"
    assert archived.enabled is False
    assert protected is not None
    assert protected.archived_at is None
    assert (kept_trades, kept_snapshots, kept_equity) == (1, 1, 1)
    assert remaining_score is None
    assert [wallet.address for wallet in active_wallets] == [PROTECTED_WALLET]
    assert [wallet.address for wallet in archived_wallets] == [WALLET]
    assert WALLET not in {str(row["wallet_address"]) for row in refresh_candidates}


@pytest.mark.asyncio
async def test_archived_wallets_reenter_discovery_only_after_the_cooldown(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    now = datetime.now(UTC)
    async with integration_sessionmaker() as session:
        run = DiscoveryImportRun(source="hyperliquid_leaderboard_week", requested_limit=10)
        session.add_all(
            [
                run,
                polled_wallet(
                    WALLET,
                    enabled=False,
                    archived_at=now - timedelta(days=40),
                    archive_reason="low_score_prune",
                ),
                polled_wallet(
                    OTHER_WALLET,
                    enabled=False,
                    archived_at=now - timedelta(days=5),
                    archive_reason="low_score_prune",
                ),
            ]
        )
        await session.flush()

        result = await upsert_discovery_candidates(
            session,
            run_id=run.id,
            candidates=[
                DiscoveryCandidate(wallet_address=WALLET, source="hyperliquid_leaderboard_week"),
                DiscoveryCandidate(
                    wallet_address=OTHER_WALLET,
                    source="hyperliquid_leaderboard_week",
                ),
            ],
            readmit_archived_after_days=30,
        )
        readmitted = await readmit_archived_wallets(session, addresses=[WALLET])
        restored = await session.scalar(
            select(WatchedWallet).where(WatchedWallet.address == WALLET)
        )
        await session.commit()

    assert result.inserted == 1
    assert result.skip_reasons.get("archived_cooldown") == 1
    assert readmitted == {WALLET}
    assert restored is not None
    assert restored.archived_at is None
    assert restored.enabled is True


def rejected_candidate(address: str, *, days_ago: int, **overrides: object) -> object:
    values: dict = {
        "wallet_address": address,
        "source": "hyperdash_cohorts",
        "status": "rejected",
        "fail_reason": "too_few_closed_trades",
        "updated_at": datetime.now(UTC) - timedelta(days=days_ago),
    }
    values.update(overrides)
    return DiscoveryWalletCandidate(**values)


@pytest.mark.asyncio
async def test_rejected_candidates_are_evaluated_again_after_the_retry_interval(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        run = DiscoveryImportRun(source="hyperliquid_leaderboard_week", requested_limit=10)
        session.add_all(
            [
                run,
                rejected_candidate(WALLET, days_ago=20),
                rejected_candidate(OTHER_WALLET, days_ago=3),
                # Old, but not a rejection: a promoted candidate is never retried.
                rejected_candidate(
                    PROTECTED_WALLET,
                    days_ago=20,
                    status="promoted",
                    fail_reason=None,
                ),
            ]
        )
        await session.flush()

        candidates = [
            DiscoveryCandidate(wallet_address=address, source="hyperliquid_leaderboard_week")
            for address in (WALLET, OTHER_WALLET, PROTECTED_WALLET)
        ]
        permanent = await upsert_discovery_candidates(
            session,
            run_id=run.id,
            candidates=candidates,
            retry_rejected_after_days=0,
        )
        result = await upsert_discovery_candidates(
            session,
            run_id=run.id,
            candidates=candidates,
            retry_rejected_after_days=14,
        )
        rows = (
            (
                await session.execute(
                    select(DiscoveryWalletCandidate).order_by(
                        DiscoveryWalletCandidate.wallet_address
                    )
                )
            )
            .scalars()
            .all()
        )
        await session.commit()

    assert (permanent.inserted, permanent.retried) == (0, 0)
    assert (result.inserted, result.retried) == (1, 1)
    assert result.skip_reasons.get("already_in_candidates") == 2
    assert [(row.wallet_address, row.status, row.source) for row in rows] == [
        (WALLET, "discovered", "hyperliquid_leaderboard_week"),
        (OTHER_WALLET, "rejected", "hyperdash_cohorts"),
        (PROTECTED_WALLET, "promoted", "hyperdash_cohorts"),
    ]
    assert rows[0].fail_reason is None


@pytest.mark.parametrize(
    ("row", "recheck_hours", "evaluated"),
    [
        pytest.param({"hours_ago": 6}, 24, False, id="rejected-today"),
        pytest.param({"hours_ago": 25}, 24, True, id="rejected-yesterday"),
        pytest.param({"hours_ago": 6}, 0, True, id="recheck-disabled"),
        pytest.param({"hours_ago": 0, "status": "discovered"}, 24, False, id="queued"),
        pytest.param({"hours_ago": 6, "status": "promoted"}, 24, True, id="promoted-before"),
        pytest.param(
            {"hours_ago": 6, "status": "accepted", "backfill_status": "failed"},
            24,
            True,
            id="backfill-failed",
        ),
    ],
)
@pytest.mark.asyncio
async def test_an_archived_wallet_is_evaluated_once_per_recheck_interval(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    row: dict,
    recheck_hours: int,
    evaluated: bool,
) -> None:
    now = datetime.now(UTC)
    values = {"fail_reason": None, **row}
    updated_at = now - timedelta(hours=values.pop("hours_ago"))
    async with integration_sessionmaker() as session:
        run = DiscoveryImportRun(source="hyperliquid_leaderboard_week", requested_limit=10)
        session.add_all(
            [
                run,
                polled_wallet(
                    WALLET,
                    enabled=False,
                    archived_at=now - timedelta(days=40),
                    archive_reason="low_score_prune",
                ),
                rejected_candidate(WALLET, days_ago=0, updated_at=updated_at, **values),
            ]
        )
        await session.flush()

        result = await upsert_discovery_candidates(
            session,
            run_id=run.id,
            candidates=[
                DiscoveryCandidate(wallet_address=WALLET, source="hyperliquid_leaderboard_week")
            ],
            readmit_archived_after_days=30,
            readmit_recheck_hours=recheck_hours,
            retry_rejected_after_days=14,
        )
        rows = (await session.execute(select(DiscoveryWalletCandidate))).scalars().all()
        await session.commit()

    assert result.inserted == int(evaluated)
    assert result.skip_reasons == ({} if evaluated else {"archived_recently_checked": 1})
    assert result.skipped == int(not evaluated)
    assert [(candidate.source, candidate.status) for candidate in rows] == [
        ("hyperliquid_leaderboard_week", "discovered")
        if evaluated
        else ("hyperdash_cohorts", values.get("status", "rejected"))
    ]


@pytest.mark.asyncio
async def test_an_archived_wallet_in_several_sources_is_queued_once_per_import(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    sources = ("hyperliquid_leaderboard_day", "hyperliquid_leaderboard_week")
    async with integration_sessionmaker() as session:
        runs = [DiscoveryImportRun(source=source, requested_limit=10) for source in sources]
        session.add_all(
            [
                *runs,
                polled_wallet(
                    WALLET,
                    enabled=False,
                    archived_at=datetime.now(UTC) - timedelta(days=40),
                    archive_reason="low_score_prune",
                ),
            ]
        )
        await session.flush()

        results = [
            await upsert_discovery_candidates(
                session,
                run_id=run.id,
                candidates=[DiscoveryCandidate(wallet_address=WALLET, source=run.source)],
                readmit_recheck_hours=24,
            )
            for run in runs
        ]
        rows = (await session.execute(select(DiscoveryWalletCandidate))).scalars().all()
        await session.commit()

    assert [result.inserted for result in results] == [1, 0]
    assert [row.source for row in rows] == [sources[0]]


@pytest.mark.asyncio
async def test_a_new_candidate_limit_takes_the_first_ranked_and_leaves_the_rest(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        run = DiscoveryImportRun(source="hyperliquid_leaderboard_screen", requested_limit=2)
        # Ranked third, so its retry has to wait for a later run.
        session.add_all([run, rejected_candidate(PROTECTED_WALLET, days_ago=20)])
        await session.flush()

        result = await upsert_discovery_candidates(
            session,
            run_id=run.id,
            candidates=[
                DiscoveryCandidate(wallet_address=address, source="hyperliquid_leaderboard_screen")
                for address in (WALLET, OTHER_WALLET, PROTECTED_WALLET, "0x" + "4" * 40)
            ],
            retry_rejected_after_days=14,
            max_new=2,
        )
        statuses = dict(
            (
                await session.execute(
                    select(
                        DiscoveryWalletCandidate.wallet_address,
                        DiscoveryWalletCandidate.status,
                    )
                )
            ).all()
        )
        await session.commit()

    assert (result.inserted, result.retried) == (2, 0)
    assert result.skip_reasons.get("over_new_candidate_limit") == 1
    assert result.skip_reasons.get("already_in_candidates") == 1
    assert statuses == {
        WALLET: "discovered",
        OTHER_WALLET: "discovered",
        PROTECTED_WALLET: "rejected",
    }


@pytest.mark.asyncio
async def test_score_snapshots_keep_one_row_per_wallet_and_day(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    day = date(2026, 10, 10)
    async with integration_sessionmaker() as session:
        for score in ("40", "55"):
            await upsert_score_snapshots(
                session,
                records=[
                    {
                        "wallet_address": WALLET,
                        "snapshot_date": day,
                        "score": Decimal(score),
                        "score_payload": {"tradeCount": 25},
                    }
                ],
            )
            await session.commit()
        rows = (await session.execute(select(WalletScoreSnapshot))).scalars().all()

    assert len(rows) == 1
    assert rows[0].score == Decimal("55")


@pytest.mark.asyncio
async def test_copy_reference_equity_follows_the_live_account(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        session.add(
            TradingAccount(
                key="live_reference",
                account_type="live",
                label="Live",
                status="enabled",
                network="testnet",
                equity_usd=Decimal("2500"),
                config_payload={"lastReconciliation": {"unifiedEquityUsd": "2500"}},
            )
        )
        await session.commit()

        # Environment variables win over init arguments, so toggle live mode on a copy.
        base = Settings(_env_file=None)
        live = await resolve_copy_reference_equity(
            session,
            settings=base.model_copy(update={"live_trading_enabled": True}),
        )
        paper = await resolve_copy_reference_equity(
            session,
            settings=base.model_copy(update={"live_trading_enabled": False}),
        )

    assert live == Decimal("2500")
    assert paper == Decimal("1000")


@pytest.mark.asyncio
async def test_backtest_recomputes_scores_without_lookahead(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    start_ms = int(datetime(2026, 6, 1, tzinfo=UTC).timestamp() * 1000)
    trades: list[SourceTrade] = []
    for index in range(100):
        closed_at_ms = start_ms + index * DAY_MS
        trades.append(closed_trade(WALLET, index, closed_at_ms=closed_at_ms, net_pnl="30"))
        trades.append(closed_trade(OTHER_WALLET, index, closed_at_ms=closed_at_ms, net_pnl="-30"))
    async with integration_sessionmaker() as session:
        session.add_all(
            [
                polled_wallet(WALLET),
                polled_wallet(OTHER_WALLET),
                WalletEquityMetric(
                    wallet_address=WALLET,
                    status="ok",
                    average_account_value_usd=Decimal("10000"),
                    point_count=10,
                ),
                WalletEquityMetric(
                    wallet_address=OTHER_WALLET,
                    status="ok",
                    average_account_value_usd=Decimal("10000"),
                    point_count=10,
                ),
                *trades,
            ]
        )
        await session.commit()

        report = await run_score_backtest(
            session,
            settings=Settings(_env_file=None),
            config=BacktestConfig(
                horizon_days=14,
                step_days=7,
                top_k=1,
                random_samples=50,
                source="recompute",
            ),
        )

    assert report.cutoffs
    assert all(cutoff.source == "recompute" for cutoff in report.cutoffs)
    assert all(cutoff.top_wallets == [WALLET] for cutoff in report.cutoffs)
    # Current equity is unavailable to a historical decision.
    assert report.mean_top_return is None
    assert all(
        c.missing_top == [WALLET] and "missing_start_equity" in c.censored[WALLET]
        for c in report.cutoffs
    )


def wallet_fill(
    address: str,
    index: int,
    *,
    direction: str,
    price: str,
    timestamp_ms: int,
) -> WalletFill:
    closing = direction.startswith("Close")
    return WalletFill(
        wallet_address=address,
        external_fill_id=f"{address}-{index}",
        coin="BTC",
        side="sell" if closing else "buy",
        price=Decimal(price),
        size=Decimal("1"),
        notional_usd=Decimal(price),
        fee_usd=Decimal("0"),
        pnl_usd=Decimal(price) - Decimal("1000") if closing else Decimal("0"),
        timestamp_ms=timestamp_ms,
        raw_json={"dir": direction, "startPosition": "1" if closing else "0"},
    )


@pytest.mark.asyncio
async def test_scoring_run_persists_scores_snapshots_and_new_columns(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    fills = []
    for index in range(25):
        opened_at = now_ms - (30 - index) * DAY_MS
        fills.append(
            wallet_fill(
                WALLET, 2 * index, direction="Open Long", price="1000", timestamp_ms=opened_at
            )
        )
        fills.append(
            wallet_fill(
                WALLET,
                2 * index + 1,
                direction="Close Long",
                price="1010",
                timestamp_ms=opened_at + 3_600_000,
            )
        )
    settings = Settings(
        _env_file=None,
        scoring_equity_enabled=False,
        scoring_current_drawdown_enabled=False,
    )
    async with integration_sessionmaker() as session:
        session.add_all(
            [
                polled_wallet(WALLET),
                polled_wallet(OTHER_WALLET, enabled=False, archived_at=datetime.now(UTC)),
                *fills,
            ]
        )
        await session.commit()

        result = await recalculate_wallet_scores(session, settings=settings, use_lock=False)
        score = await session.scalar(
            select(WalletScore).where(WalletScore.wallet_address == WALLET)
        )
        snapshots = (await session.execute(select(WalletScoreSnapshot))).scalars().all()

        assert await session.scalar(select(func.count()).select_from(ScoreRun)) == 0
    assert result.scored_wallets == 1
    assert score is not None
    assert score.trade_count == 25
    assert score.realized_drawdown_pct is not None
    assert score.max_drawdown_pct is None
    assert score.underwater_add_ratio == Decimal("0")
    assert score.typical_hold_hours == Decimal("1")
    # 250 USD gross on 50,250 USD traded against a 0.095% copy cost per traded dollar.
    assert score.cost_coverage_ratio == Decimal("5.2370")
    assert [snapshot.wallet_address for snapshot in snapshots] == [WALLET]
    assert snapshots[0].score_payload["tradeCount"] == 25
    assert snapshots[0].score_payload["equityStatus"] == "missing"
    assert snapshots[0].score_payload["costCoverageRatio"] == "5.2370"
    assert snapshots[0].score_payload["typicalHoldHours"] == "1.0000"


@pytest.mark.asyncio
async def test_scoring_metrics_mark_the_active_copy_sources(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    settings = Settings(
        _env_file=None,
        scoring_equity_enabled=False,
        scoring_current_drawdown_enabled=False,
    )
    async with integration_sessionmaker() as session:
        session.add_all(
            [
                polled_wallet(WALLET, copy_eligibility_started_at=datetime.now(UTC)),
                polled_wallet(OTHER_WALLET),
            ]
        )
        await session.commit()

        metrics = await load_wallet_score_metrics(
            session,
            settings=settings,
            now=datetime.now(UTC),
            include_disabled=False,
        )

    # The cost coverage cap is lower for a wallet that is already copied.
    assert {metric.wallet_address: metric.copy_source for metric in metrics} == {
        WALLET: True,
        OTHER_WALLET: False,
    }


def ranked_wallet(rank: int) -> str:
    return "0x" + f"{rank:040x}"


async def seed_ranked_pool(
    session: AsyncSession,
    *,
    scores: dict[int, str],
    copied: set[int],
) -> None:
    """Wallets keyed by rank, best score first; `copied` are the active copy sources."""

    now = datetime.now(UTC)
    for rank in scores:
        session.add(
            WatchedWallet(
                address=ranked_wallet(rank),
                enabled=True,
                polling_tier="pool",
                copy_eligibility_started_at=now if rank in copied else None,
            )
        )
    await session.flush()
    for rank, score in scores.items():
        session.add(
            WalletScore(
                wallet_address=ranked_wallet(rank),
                score=Decimal(score),
                current_drawdown_status="ok",
            )
        )
    await session.flush()


@pytest.mark.asyncio
async def test_copied_source_keeps_its_place_near_the_cut_off(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    settings = Settings(
        trading_copy_top_wallet_count=3,
        trading_copy_source_retain_rank=4,
        trading_copy_min_source_score=Decimal("50"),
        live_trading_enabled=False,
    )
    async with integration_sessionmaker() as session:
        await seed_ranked_pool(
            session,
            # Rank 4 was copied before rank 3 passed it; rank 6 is below the minimum.
            scores={1: "90", 2: "80", 3: "70", 4: "69", 5: "60", 6: "45"},
            copied={1, 2, 4},
        )
        await session.execute(
            update(WalletScore)
            .where(WalletScore.wallet_address == ranked_wallet(4))
            .values(typical_hold_hours=Decimal("2.5"))
        )

        allocations = await load_copy_source_allocations(session, settings=settings)

    holds = {allocation.source_wallet: allocation.typical_hold_hours for allocation in allocations}
    assert holds == {
        ranked_wallet(1): None,
        ranked_wallet(2): None,
        ranked_wallet(4): Decimal("2.5"),
    }
    selected = sorted(allocation.source_wallet for allocation in allocations)
    assert selected == sorted(ranked_wallet(rank) for rank in (1, 2, 4))


@pytest.mark.asyncio
async def test_copied_source_below_the_retain_rank_is_replaced(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    settings = Settings(
        trading_copy_top_wallet_count=3,
        trading_copy_source_retain_rank=4,
        trading_copy_min_source_score=Decimal("50"),
        live_trading_enabled=False,
    )
    async with integration_sessionmaker() as session:
        await seed_ranked_pool(
            session,
            scores={1: "90", 2: "80", 3: "70", 4: "69", 5: "60"},
            copied={1, 2, 5},
        )

        allocations = await load_copy_source_allocations(session, settings=settings)

    selected = sorted(allocation.source_wallet for allocation in allocations)
    assert selected == sorted(ranked_wallet(rank) for rank in (1, 2, 3))


@pytest.mark.asyncio
async def test_wallets_below_the_minimum_score_are_never_copy_sources(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    settings = Settings(
        trading_copy_top_wallet_count=3,
        trading_copy_source_retain_rank=4,
        trading_copy_min_source_score=Decimal("50"),
        live_trading_enabled=False,
    )
    async with integration_sessionmaker() as session:
        await seed_ranked_pool(
            session,
            # Even a copied wallet loses its place when its score falls below the minimum.
            scores={1: "90", 2: "49.9", 3: "30"},
            copied={1, 2},
        )

        allocations = await load_copy_source_allocations(session, settings=settings)

    assert [allocation.source_wallet for allocation in allocations] == [ranked_wallet(1)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode_check_runs", "expected"),
    [
        (True, (1, 3, 4)),
        # Nothing refreshes the stored mode then, so it must not shut a wallet out for good.
        (False, (1, 2, 3)),
    ],
)
async def test_a_wallet_that_cannot_be_copied_takes_no_place(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    mode_check_runs: bool,
    expected: tuple[int, ...],
) -> None:
    settings = Settings(
        trading_copy_top_wallet_count=3,
        trading_copy_source_retain_rank=4,
        trading_copy_min_source_score=Decimal("50"),
        scoring_current_drawdown_enabled=mode_check_runs,
        live_trading_enabled=False,
    )
    async with integration_sessionmaker() as session:
        await seed_ranked_pool(
            session,
            scores={1: "90", 2: "80", 3: "70", 4: "69", 5: "60"},
            copied={1, 2},
        )
        # The mode of rank 4 has never been read. The entry check reads it.
        for rank, mode in {1: "default", 2: "portfolioMargin", 3: "unifiedAccount"}.items():
            await session.execute(
                update(WatchedWallet)
                .where(WatchedWallet.address == ranked_wallet(rank))
                .values(user_abstraction=mode)
            )

        allocations = await load_copy_source_allocations(session, settings=settings)

    assert [allocation.source_wallet for allocation in allocations if allocation.active] == [
        ranked_wallet(rank) for rank in expected
    ]


@pytest.mark.asyncio
async def test_an_open_copy_is_followed_out_after_the_account_type_changed(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    settings = Settings(
        trading_copy_top_wallet_count=2,
        trading_copy_source_retain_rank=2,
        trading_copy_min_source_score=Decimal("50"),
        live_trading_enabled=False,
    )
    async with integration_sessionmaker() as session:
        await seed_ranked_pool(session, scores={1: "90", 2: "80", 3: "70"}, copied={1, 2})
        await session.execute(
            update(WatchedWallet)
            .where(WatchedWallet.address == ranked_wallet(1))
            .values(user_abstraction="portfolioMargin")
        )
        session.add(
            PaperTradingAccount(
                key="paper",
                label="Paper",
                starting_balance_usd=Decimal("1000"),
                cash_balance_usd=Decimal("1000"),
                equity_usd=Decimal("1000"),
                enabled=True,
            )
        )
        await session.flush()
        session.add(
            PaperPosition(
                account_key="paper",
                source_wallet=ranked_wallet(1),
                coin="BTC",
                side="long",
                size=Decimal("1"),
                entry_price=Decimal("100"),
                notional_usd=Decimal("100"),
                opened_at=datetime.now(UTC),
            )
        )
        await session.flush()

        allocations = await load_copy_source_allocations(session, settings=settings)

    assert {
        allocation.source_wallet: (
            allocation.active,
            allocation.has_realtime_slot,
            allocation.status_reason,
        )
        for allocation in allocations
    } == {
        ranked_wallet(2): (True, True, "copy_candidate"),
        ranked_wallet(3): (True, True, "copy_candidate"),
        ranked_wallet(1): (False, True, "source_account_mode_unsupported"),
    }


async def test_history_records_exact_generations_and_preserves_selection(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    settings = Settings(
        _env_file=None,
        scoring_equity_enabled=False,
        scoring_current_drawdown_enabled=False,
        decision_history_enabled=True,
        pool_fill_import_enabled=True,
        pool_fill_import_interval_seconds=3600,
        trading_copy_top_wallet_count=1,
        trading_copy_source_retain_rank=1,
        trading_copy_min_source_score=Decimal("1"),
    )
    calculate = wallet_score_service.calculate_wallet_score

    def fixed_score(metric, **kwargs):
        return replace(
            calculate(metric, **kwargs),
            score=Decimal("91" if metric.wallet_address == WALLET else "82"),
        )

    monkeypatch.setattr(wallet_score_service, "calculate_wallet_score", fixed_score)
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    async with integration_sessionmaker() as session:
        session.add(polled_wallet(PROTECTED_WALLET, enabled=False))
        for address in (WALLET, OTHER_WALLET):
            session.add_all(
                [
                    polled_wallet(address),
                    wallet_fill(
                        address, 1, direction="Open Long", price="1000", timestamp_ms=now_ms - 50000
                    ),
                    wallet_fill(
                        address,
                        2,
                        direction="Close Long",
                        price="1010",
                        timestamp_ms=now_ms - 10000,
                    ),
                ]
            )
        await session.commit()
        for _ in range(2):
            await recalculate_wallet_scores(session, settings=settings, use_lock=False)
            await session.commit()
        assert await session.scalar(select(func.count()).select_from(ScoreRun)) == 2
        assert await session.scalar(select(func.count()).select_from(WalletScoreSnapshot)) == 2
        assert (
            await session.scalar(
                select(func.count())
                .select_from(ScoreRunMember)
                .where(ScoreRunMember.admission == "disabled")
            )
            == 2
        )
        baseline = await load_copy_source_allocations(session, settings=settings)
        actual = await refresh_copy_allocations(session, settings=settings)
        await session.commit()
        assert (
            [x.source_wallet for x in baseline if x.active]
            == [w for w, a in actual.items() if a.active]
            == [WALLET]
        )
        frame = await session.scalar(select(SelectionFrame))
        assert frame and frame.state["eligible"][WALLET]["slotReason"] == "admitted"
        summary = await evidence(session, settings)
        assert summary["issues"] == []
        assert summary["members"] == 3
        assert summary["linked"] == summary["selected"] == summary["activated"] == 1
        assert summary["historyBytes"] > 0 and WALLET not in str(summary)
        snapshot = summary["selection"]
        assert snapshot["eligible"] == 2 and snapshot["slots"] == 1
        assert snapshot["churn"] is None
        for side in ("active", "unselected"):
            group = snapshot[side]
            assert group["covered"] == group["timed"] == group["wallets"] == 1
            assert group["within10s"] == 0 and group["positiveShare"] == 0
        kwargs = dict(horizon=timedelta(days=1), interval=300, controls=1, seed=13)
        with pytest.raises(ValueError, match="earlier selection"):
            await freeze_study(session, start=frame.observed_at, **kwargs)
        start = frame.observed_at + timedelta(milliseconds=2)
        frozen = await freeze_study(session, start=start, **kwargs)
        assert frozen["selected"] == [WALLET]
        assert frozen["controls"] == [OTHER_WALLET]
        assert len(frozen["runs"]) == 1
        assert frozen["members"][WALLET]["inputs"]["features"]["trade_count"] == 1
        # Scores follow the pool import, so one round later they are still current.
        for minutes, expected in ((75, []), (125, ["stale_score"])):
            later = frame.observed_at + timedelta(minutes=minutes)
            aged = await freeze_study(session, start=later, **kwargs)
            assert aged["members"][WALLET]["issues"] == expected
        await refresh_copy_allocations(session, settings=settings)
        await session.commit()
        assert await freeze_study(session, start=start, **kwargs) == frozen
        path = tmp_path / "history.study.jsonl"
        monkeypatch.setattr(study_cli, "get_sessionmaker", lambda _: integration_sessionmaker)
        monkeypatch.setattr(study_cli, "get_settings", lambda: settings)
        await study_cli.run(
            Namespace(
                command="freeze",
                file=path,
                horizon_days=1,
                controls=1,
                seed=13,
                interval_seconds=300,
            )
        )
        await session.execute(
            update(WatchedWallet).where(WatchedWallet.address == WALLET).values(enabled=False)
        )
        await refresh_copy_allocations(session, settings=settings)
        await session.commit()
        latest = await session.scalar(select(SelectionFrame).order_by(SelectionFrame.id.desc()))
        assert latest.state["endedSources"] == {WALLET: "disabled"}
        changed = (await evidence(session, settings))["selection"]
        assert changed["churn"]["entered"] == changed["churn"]["left"] == 1
        assert changed["unselected"]["positiveShare"] is None
        assert await freeze_study(session, start=start, **kwargs) == frozen

        async def sample(client, header, since, coins):
            return {"since": since, "through": study_cli.clock(), "wallets": {}, "marks": {}}

        monkeypatch.setattr(study_cli, "observe", sample)
        monkeypatch.setattr(study_cli, "HyperliquidClient", lambda _: nullcontext())
        await study_cli.run(Namespace(command="observe", file=path, once=True))
        header, batches, _ = study_cli.load(path)
        assert header["selected"] == [WALLET]
        assert batches[0]["inactive"] == {WALLET: "disabled"}
        assert batches[0]["paperOrders"] == []
        await study_cli.run(Namespace(command="replay", file=path, as_of=None))
        for statement in (
            delete(ScoreRunMember),
            update(ScoreRun).values(policy="x"),
            delete(SelectionFrame),
        ):
            with pytest.raises(DBAPIError, match="append-only"):
                await session.execute(statement)
            await session.rollback()


@pytest.mark.parametrize(
    ("pool_import", "age_minutes", "stale"),
    [(True, 75, False), (True, 125, True), (False, 15, False), (False, 25, True)],
)
async def test_research_evidence_ages_scores_by_the_interval_in_use(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    pool_import: bool,
    age_minutes: int,
    stale: bool,
) -> None:
    settings = Settings(
        _env_file=None,
        pool_fill_import_enabled=pool_import,
        pool_fill_import_interval_seconds=3600,
        scoring_interval_seconds=600,
    )
    completed = datetime.now(UTC) - timedelta(minutes=age_minutes)
    async with integration_sessionmaker() as session:
        session.add(
            ScoreRun(
                id=uuid4(),
                operation_id="aged",
                cutoff_at=completed - timedelta(minutes=5),
                completed_at=completed,
                policy="fixed",
                inputs={},
            )
        )
        await session.commit()

        issues = (await evidence(session, settings))["issues"]

    assert ("Score generation stale or out of order" in issues) is stale


async def test_cutoff_day_and_late_daily_rewrites_cannot_change_selection(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    cutoff = date(2026, 6, 3)
    midnight = datetime(2026, 6, 3, tzinfo=UTC)
    async with integration_sessionmaker() as session:
        for wallet, offset, score, seen in (
            (WALLET, -1, 50, -1),
            (OTHER_WALLET, -1, 100, 0),
            (OTHER_WALLET, 0, 100, 3600),
            (WALLET, 15, 90, 15 * 86400),
        ):
            session.add(
                WalletScoreSnapshot(
                    wallet_address=wallet,
                    snapshot_date=cutoff + timedelta(days=offset),
                    score=Decimal(score),
                    score_payload={"currentAccountValueUsd": "1000"},
                    updated_at=midnight + timedelta(seconds=seen),
                )
            )
        await session.commit()
        report = await run_score_backtest(
            session,
            settings=Settings(_env_file=None),
            config=BacktestConfig(start=cutoff, end=cutoff, horizon_days=14, top_k=1),
        )
        assert report.cutoffs[0].top_wallets == [WALLET]
        assert report.cutoffs[0].eligible_wallets == 1
        assert report.cutoffs[0].missing_top == [WALLET]
