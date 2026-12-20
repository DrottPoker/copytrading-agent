"""Paper risk limits, market simulation, and shared exit rules on a real database."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.db.models import (
    AuditLog,
    PaperAccountEquitySnapshot,
    PaperCopyAllocation,
    PaperCopyFill,
    PaperFundingHour,
    PaperFundingPayment,
    PaperPosition,
    PaperTradingAccount,
    WalletFill,
    WatchedWallet,
)
from app.services import paper_trading_service
from app.services.copy_decision import SOURCE_FLAT_CLOSE_GRACE_SECONDS
from app.services.copy_policy import copy_policy_fingerprint
from app.services.copy_signal_service import (
    ExecutionMarketPrices,
    SourceAccountState,
    SourceCurrentPosition,
    SourceFillPart,
)
from app.services.copy_types import CopyBatchResult, CopySourceAllocation
from app.services.market_fees import MarketFeeTerms
from app.services.paper_execution_simulator import parse_order_book
from app.services.paper_risk_service import (
    PaperRiskLoopState,
    apply_account_fee,
    paper_entry_risk_reason,
    record_paper_equity_snapshots,
    run_paper_liquidations,
    run_paper_risk_once,
)
from app.services.paper_trading_service import (
    apply_close_part,
    apply_open_part,
    apply_paper_fill_part,
    close_paper_account_positions_manually,
    close_paper_position_manually,
    load_paper_first_observations,
    lock_paper_source_mutation,
    paper_close_failures_detail,
    reconcile_open_paper_positions_for_source,
    reset_paper_trading_account_balance,
    run_paper_hard_stops,
    set_paper_trading_account_enabled,
)

pytestmark = pytest.mark.integration

ACCOUNT = "paper_sim"
SOURCE = "0x" + "5" * 40
NOW = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
PRICES = ExecutionMarketPrices(prices={"BTC": Decimal("100")}, sources={"BTC": "test"})


def settings(**overrides: object) -> Settings:
    values: dict = {
        "_env_file": None,
        "paper_copy_order_book_fills": False,
        "paper_copy_slippage_bps": Decimal("0"),
        "paper_copy_latency_ms": 0,
        "paper_copy_fee_rate": Decimal("0"),
        "trading_copy_max_entry_age_seconds": 0,
        "live_trading_limit_slippage_bps": Decimal("20"),
    }
    values.update(overrides)
    return Settings(**values)


def account(**overrides: object) -> PaperTradingAccount:
    values: dict = {
        "key": ACCOUNT,
        "label": "Paper simulation",
        "starting_balance_usd": Decimal("1000"),
        "cash_balance_usd": Decimal("1000"),
        "equity_usd": Decimal("1000"),
        "realized_pnl_usd": Decimal("0"),
        "fee_usd": Decimal("0"),
        "enabled": True,
    }
    values.update(overrides)
    return PaperTradingAccount(**values)


def allocation() -> CopySourceAllocation:
    return CopySourceAllocation(
        source_wallet=SOURCE,
        source_label="Source",
        rank=1,
        pool_rank=1,
        score=Decimal("90"),
        allocation_pct=Decimal("0.2"),
        active=True,
        has_realtime_slot=True,
        status_reason="copy_candidate",
    )


def position(**overrides: object) -> PaperPosition:
    values: dict = {
        "account_key": ACCOUNT,
        "source_wallet": SOURCE,
        "coin": "BTC",
        "side": "long",
        "size": Decimal("1"),
        "entry_price": Decimal("100"),
        "notional_usd": Decimal("100"),
        "leverage": Decimal("10"),
        "margin_usd": Decimal("10"),
        "margin_mode": "isolated",
        "opened_at": NOW - timedelta(hours=3),
    }
    values.update(overrides)
    return PaperPosition(**values)


def source_fill(fill_id: str, *, timestamp: datetime | None = None) -> dict:
    return {
        "externalFillId": fill_id,
        "coin": "BTC",
        "price": "100",
        "timestampMs": int((timestamp or datetime.now(UTC)).timestamp() * 1000),
    }


def open_part(*, size: str = "100") -> SourceFillPart:
    return SourceFillPart(
        action="open",
        side="long",
        source_size=Decimal(size),
        source_notional_usd=Decimal(size) * Decimal("100"),
        sequence_index=0,
        start_position=Decimal("0"),
    )


def close_part(close_ratio: str | None) -> SourceFillPart:
    return SourceFillPart(
        action="close",
        side="long",
        source_size=Decimal("1"),
        source_notional_usd=Decimal("100"),
        sequence_index=0,
        close_ratio=Decimal(close_ratio) if close_ratio is not None else None,
    )


def source_state(*, holds: bool, margin_mode: str = "isolated") -> SourceAccountState:
    return SourceAccountState(
        dex="",
        account_mode="default",
        collateral_token=0,
        size_decimals={"BTC": 5},
        perp_equity=Decimal("10000"),
        leverage_by_coin={"BTC": Decimal("10")},
        positions_by_coin=(
            {"BTC": SourceCurrentPosition(coin="BTC", side="long", size=Decimal("100"))}
            if holds
            else {}
        ),
        margin_mode_by_coin={"BTC": margin_mode},  # type: ignore[dict-item]
    )


async def seed(session: AsyncSession, *items: object) -> None:
    session.add_all([WatchedWallet(address=SOURCE, enabled=True), account()])
    await session.flush()
    session.add_all(list(items))
    await session.commit()


@pytest.mark.asyncio
async def test_a_restart_after_a_daily_loss_keeps_the_weekly_limit_counting(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    config = settings()
    async with integration_sessionmaker() as session:
        await seed(
            session,
            PaperAccountEquitySnapshot(
                account_key=ACCOUNT,
                equity_usd=Decimal("1000"),
                recorded_at=NOW - timedelta(hours=30),
            ),
            PaperAccountEquitySnapshot(
                account_key=ACCOUNT,
                equity_usd=Decimal("850"),
                recorded_at=NOW - timedelta(minutes=5),
            ),
        )
        paper_account = await session.get(PaperTradingAccount, ACCOUNT)
        assert paper_account is not None

        reason = await paper_entry_risk_reason(
            session,
            account=paper_account,
            source_wallet=SOURCE,
            mark_prices={},
            settings=config,
            now=NOW,
        )
        repeat = await paper_entry_risk_reason(
            session,
            account=paper_account,
            source_wallet=SOURCE,
            mark_prices={},
            settings=config,
            now=NOW,
        )
        await session.commit()
        restarted = await set_paper_trading_account_enabled(
            session,
            account_key=ACCOUNT,
            enabled=True,
            settings=config,
            now=NOW,
        )
        # The reviewed loss must not stop the account again at its next entry.
        after_restart = await paper_entry_risk_reason(
            session,
            account=restarted,
            source_wallet=SOURCE,
            mark_prices={},
            settings=config,
            now=NOW + timedelta(minutes=1),
        )
        session.add_all(
            [
                PaperAccountEquitySnapshot(
                    account_key=ACCOUNT,
                    equity_usd=Decimal("850"),
                    recorded_at=NOW + timedelta(minutes=5),
                ),
                PaperAccountEquitySnapshot(
                    account_key=ACCOUNT,
                    equity_usd=Decimal("760"),
                    recorded_at=NOW + timedelta(minutes=10),
                ),
            ]
        )
        await session.flush()
        # The 24 hour limit measures from the restart, but the 7 day limit still
        # counts the reviewed loss, so losing on stops the account for good.
        new_loss = await paper_entry_risk_reason(
            session,
            account=restarted,
            source_wallet=SOURCE,
            mark_prices={},
            settings=config,
            now=NOW + timedelta(minutes=11),
        )

        latched = await paper_entry_risk_reason(
            session,
            account=restarted,
            source_wallet=SOURCE,
            mark_prices={},
            settings=config,
            now=NOW + timedelta(minutes=12),
        )

    assert reason == "paper_max_daily_loss"
    # The 24 hour limit is a pause, so every blocked entry names it.
    assert repeat == "paper_max_daily_loss"
    assert restarted.daily_loss_reset_at == NOW
    assert restarted.weekly_loss_reset_at is None
    assert restarted.drawdown_reset_at is None
    assert after_restart is None
    assert new_loss == "paper_max_weekly_loss"
    assert restarted.exit_only_reason == "max_weekly_loss"
    assert latched == "paper_account_exit_only"


@pytest.mark.asyncio
async def test_the_daily_loss_pause_lifts_when_the_loss_is_back_inside_the_limit(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    config = settings()
    async with integration_sessionmaker() as session:
        await seed(
            session,
            PaperAccountEquitySnapshot(
                account_key=ACCOUNT,
                equity_usd=Decimal("1000"),
                recorded_at=NOW - timedelta(hours=30),
            ),
            PaperAccountEquitySnapshot(
                account_key=ACCOUNT,
                equity_usd=Decimal("880"),
                recorded_at=NOW - timedelta(minutes=5),
            ),
        )
        paper_account = await session.get(PaperTradingAccount, ACCOUNT)
        assert paper_account is not None

        paused = await paper_entry_risk_reason(
            session,
            account=paper_account,
            source_wallet=SOURCE,
            mark_prices={},
            settings=config,
            now=NOW,
        )
        paused_reason = paper_account.exit_only_reason
        session.add(
            PaperAccountEquitySnapshot(
                account_key=ACCOUNT,
                equity_usd=Decimal("930"),
                recorded_at=NOW + timedelta(minutes=5),
            )
        )
        await session.flush()
        recovered = await paper_entry_risk_reason(
            session,
            account=paper_account,
            source_wallet=SOURCE,
            mark_prices={},
            settings=config,
            now=NOW + timedelta(minutes=6),
        )
        # The window moves on: a day later the low itself is the reference.
        session.add(
            PaperAccountEquitySnapshot(
                account_key=ACCOUNT,
                equity_usd=Decimal("820"),
                recorded_at=NOW + timedelta(minutes=10),
            )
        )
        await session.flush()
        paused_again = await paper_entry_risk_reason(
            session,
            account=paper_account,
            source_wallet=SOURCE,
            mark_prices={},
            settings=config,
            now=NOW + timedelta(minutes=11),
        )
        aged_out = await paper_entry_risk_reason(
            session,
            account=paper_account,
            source_wallet=SOURCE,
            mark_prices={},
            settings=config,
            now=NOW + timedelta(days=1, minutes=11),
        )

    assert paused == "paper_max_daily_loss"
    assert paused_reason == "max_daily_loss"
    assert recovered is None
    assert paused_again == "paper_max_daily_loss"
    assert aged_out is None
    assert paper_account.exit_only_at is None
    # No limit was restarted by the pause.
    assert paper_account.daily_loss_reset_at is None


@pytest.mark.asyncio
async def test_starting_a_paper_account_inside_its_limits_keeps_the_loss_windows(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    config = settings()
    async with integration_sessionmaker() as session:
        await seed(
            session,
            PaperAccountEquitySnapshot(
                account_key=ACCOUNT,
                equity_usd=Decimal("1000"),
                recorded_at=NOW - timedelta(hours=30),
            ),
            PaperAccountEquitySnapshot(
                account_key=ACCOUNT,
                equity_usd=Decimal("950"),
                recorded_at=NOW - timedelta(minutes=5),
            ),
        )
        restarted = await set_paper_trading_account_enabled(
            session,
            account_key=ACCOUNT,
            enabled=True,
            settings=config,
            now=NOW,
        )

    assert restarted.daily_loss_reset_at is None
    assert restarted.weekly_loss_reset_at is None
    assert restarted.drawdown_reset_at is None


@pytest.mark.asyncio
async def test_the_source_loss_limit_blocks_new_entries_from_a_losing_source(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        await seed(session, position(margin_mode="cross", size=Decimal("1")))
        paper_account = await session.get(PaperTradingAccount, ACCOUNT)
        assert paper_account is not None

        # 5% of 1000 USD equity is 50 USD; the open position is 60 USD under water.
        reason = await paper_entry_risk_reason(
            session,
            account=paper_account,
            source_wallet=SOURCE,
            mark_prices={"BTC": Decimal("40")},
            settings=settings(),
            now=NOW,
        )

    assert reason == "source_loss_limit"


@pytest.mark.asyncio
async def test_isolated_positions_are_liquidated_and_lose_at_most_their_margin(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        await seed(session, position())
        liquidated = await run_paper_liquidations(
            session,
            mark_prices={"BTC": Decimal("85")},
            max_leverages={"BTC": 40},
            settings=settings(),
            now=NOW,
        )
        await session.commit()
        paper_account = await session.get(PaperTradingAccount, ACCOUNT)
        remaining = await session.scalar(select(func.count()).select_from(PaperPosition))
        record = await session.scalar(
            select(PaperCopyFill).where(PaperCopyFill.action == "liquidation")
        )

    assert liquidated == 1
    assert remaining == 0
    assert record is not None
    assert record.realized_pnl_usd == Decimal("-10")
    assert record.policy_fingerprint == copy_policy_fingerprint(settings())
    assert record.app_version == settings().app_version
    assert paper_account is not None
    assert paper_account.cash_balance_usd == Decimal("990")


@pytest.mark.asyncio
async def test_cross_positions_liquidate_only_when_the_account_runs_out(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        await seed(session, position(margin_mode="cross"))
        survived = await run_paper_liquidations(
            session,
            mark_prices={"BTC": Decimal("85")},
            max_leverages={"BTC": 40},
            settings=settings(),
            now=NOW,
        )
        await session.commit()

    assert survived == 0


@pytest.mark.asyncio
async def test_liquidation_refreshes_both_balance_and_inventory_under_lock(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as risk:
        held = position()
        await seed(risk, held)
        cached = await risk.get(PaperTradingAccount, ACCOUNT)
        assert cached is not None
        async with integration_sessionmaker() as writer:
            row = await writer.get(PaperTradingAccount, ACCOUNT, with_for_update=True)
            reduced = await writer.get(PaperPosition, held.id, with_for_update=True)
            assert row is not None and reduced is not None
            apply_account_fee(row, Decimal("4"))
            reduced.size = Decimal("0.5")
            reduced.notional_usd = Decimal("50")
            reduced.margin_usd = Decimal("5")
            await writer.commit()

        assert (
            await run_paper_liquidations(
                risk,
                mark_prices={"BTC": Decimal("85")},
                max_leverages={"BTC": 40},
                settings=settings(),
                now=NOW,
            )
            == 1
        )
        await risk.commit()

    async with integration_sessionmaker() as reader:
        saved = await reader.get(PaperTradingAccount, ACCOUNT)
        assert saved is not None
        assert saved.cash_balance_usd == 991
        assert saved.fee_usd == 4
        assert saved.realized_pnl_usd == -5
        assert await reader.scalar(select(PaperCopyFill.size)) == Decimal("0.5")


@pytest.mark.asyncio
async def test_funding_is_charged_once_per_position_and_hour(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    class FundingClient:
        async def meta_and_asset_ctxs(self, *, dex: str | None, timing=None) -> list:
            return [{"universe": [{"name": "BTC", "maxLeverage": 20}]}, [{"markPx": "100"}]]

        async def funding_history(self, *, coin: str, start_time_ms: int) -> list[dict]:
            # A different worker can write the account while history is in flight.
            async with integration_sessionmaker() as writer:
                row = await writer.scalar(select(PaperTradingAccount).with_for_update(nowait=True))
                assert row is not None
                if row.fee_usd == 0:
                    apply_account_fee(row, Decimal("4"))
                await writer.commit()
            return [
                {
                    "coin": coin,
                    "fundingRate": "0.0001",
                    "time": int((NOW - timedelta(hours=hours)).timestamp() * 1000) + 40,
                }
                for hours in (2, 1)
            ]

    async with integration_sessionmaker() as session:
        held = position(
            margin_mode="cross", size=Decimal("2"), funding_through=NOW - timedelta(hours=3)
        )
        await seed(
            session,
            held,
            *[
                PaperFundingHour(
                    coin="BTC",
                    boundary=NOW - timedelta(hours=h),
                    oracle=Decimal("100"),
                    observed_at=NOW - timedelta(hours=h),
                )
                for h in (1, 2)
            ],
        )

    async def risk_after_restart() -> int:
        result = await run_paper_risk_once(
            integration_sessionmaker,
            client=FundingClient(),  # type: ignore[arg-type]
            settings=settings(paper_copy_liquidation_enabled=False),
            state=PaperRiskLoopState(),
            now=NOW + timedelta(minutes=2),
        )
        return result.funding_payments

    first = await risk_after_restart()
    second = await risk_after_restart()
    async with integration_sessionmaker() as session:
        paper_account = await session.get(PaperTradingAccount, ACCOUNT)
        payments = await session.scalar(select(func.count()).select_from(PaperFundingPayment))

    assert (first, second, payments) == (2, 0, 2)
    assert paper_account is not None
    # A long pays 2 * 100 * 0.0001 = 0.02 USD each hour.
    assert paper_account.funding_usd == Decimal("-0.04")
    assert paper_account.cash_balance_usd == Decimal("995.96")


@pytest.mark.asyncio
async def test_the_snapshot_pass_starts_and_lifts_the_daily_loss_pause(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    config = settings()
    async with integration_sessionmaker() as session:
        await seed(
            session,
            PaperAccountEquitySnapshot(
                account_key=ACCOUNT,
                equity_usd=Decimal("1150"),
                recorded_at=NOW - timedelta(hours=30),
            ),
        )
        # The account is flat, so the snapshot is its 1000 USD of cash: 13% down.
        await record_paper_equity_snapshots(session, mark_prices={}, now=NOW, settings=config)
        paper_account = await session.get(PaperTradingAccount, ACCOUNT)
        assert paper_account is not None
        paused_reason = paper_account.exit_only_reason
        paper_account.cash_balance_usd = Decimal("1100")
        await record_paper_equity_snapshots(
            session,
            mark_prices={},
            now=NOW + timedelta(minutes=5),
            settings=config,
        )
        actions = list(
            (await session.scalars(select(AuditLog.action).order_by(AuditLog.created_at))).all()
        )

    assert paused_reason == "max_daily_loss"
    assert paper_account.exit_only_at is None
    # The unjournaled cash change clears daily loss but still blocks entries.
    assert paper_account.ledger_blocked_at is not None
    assert sorted(actions) == [
        "paper_account.entries_resumed",
        "paper_account.exit_only",
        "paper_cash.mismatch",
    ]


@pytest.mark.asyncio
async def test_equity_snapshots_mark_positions_to_market_and_reset_clears_them(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    config = settings()
    async with integration_sessionmaker() as session:
        await seed(session)
        recorded = await record_paper_equity_snapshots(session, mark_prices={}, now=NOW)
        await session.commit()
        await set_paper_trading_account_enabled(
            session,
            account_key=ACCOUNT,
            enabled=False,
            settings=config,
        )
        snapshotted = await session.get(PaperTradingAccount, ACCOUNT)
        assert snapshotted is not None
        peak_before_reset = snapshotted.peak_equity_usd
        await reset_paper_trading_account_balance(session, account_key=ACCOUNT, settings=config)
        await session.commit()
        left = await session.scalar(select(func.count()).select_from(PaperAccountEquitySnapshot))
        reset_account = await session.get(PaperTradingAccount, ACCOUNT)

    assert recorded == 1
    assert peak_before_reset == Decimal("1000")
    assert left == 0
    assert reset_account is not None
    assert reset_account.peak_equity_usd is None


@pytest.mark.asyncio
async def test_the_drawdown_peak_outlives_pruned_equity_snapshots(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        session.add_all(
            [WatchedWallet(address=SOURCE, enabled=True), account(peak_equity_usd=Decimal("1400"))]
        )
        await session.flush()
        # Only recent snapshots remain; the 1400 peak was recorded before the retention.
        session.add(
            PaperAccountEquitySnapshot(
                account_key=ACCOUNT,
                equity_usd=Decimal("1000"),
                recorded_at=NOW - timedelta(minutes=5),
            )
        )
        await session.commit()
        paper_account = await session.get(PaperTradingAccount, ACCOUNT)
        assert paper_account is not None

        reason = await paper_entry_risk_reason(
            session,
            account=paper_account,
            source_wallet=SOURCE,
            mark_prices={},
            settings=settings(),
            now=NOW,
        )

    # 1000 is 28.6% below the 1400 peak, past the 25% drawdown limit.
    assert reason == "paper_max_drawdown"


@pytest.mark.asyncio
async def test_paper_entries_fill_against_the_order_book_like_an_ioc_order(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    thin_book = parse_order_book(
        {
            "time": int(datetime.now(UTC).timestamp() * 1000) - 1,
            "levels": [
                [{"px": "99", "sz": "5"}],
                [{"px": "100", "sz": "0.5"}, {"px": "105", "sz": "9"}],
            ],
        }
    )
    empty_book = parse_order_book(
        {
            "time": int(datetime.now(UTC).timestamp() * 1000),
            "levels": [[{"px": "99", "sz": "5"}], [{"px": "110", "sz": "9"}]],
        }
    )
    async with integration_sessionmaker() as session:
        await seed(session)
        paper_account = await session.get(PaperTradingAccount, ACCOUNT)
        assert paper_account is not None
        partial = await apply_open_part(
            session,
            account=paper_account,
            allocation=allocation(),
            fill=source_fill("partial"),
            part=open_part(),
            source_perp_equity=Decimal("10000"),
            source_leverages={"BTC": Decimal("10")},
            market_prices=PRICES,
            settings=settings(paper_copy_order_book_fills=True),
            first_observed_at=datetime.now(UTC),
            source_account_state=source_state(holds=True),
            order_book=thin_book,
        )
        await session.flush()
        held = await session.scalar(select(PaperPosition))
        unfilled = await apply_open_part(
            session,
            account=paper_account,
            allocation=allocation(),
            fill=source_fill("unfilled"),
            part=SourceFillPart(
                action="open",
                side="long",
                source_size=Decimal("100"),
                source_notional_usd=Decimal("10000"),
                sequence_index=1,
                start_position=Decimal("100"),
            ),
            source_perp_equity=Decimal("10000"),
            source_leverages={"BTC": Decimal("10")},
            market_prices=PRICES,
            settings=settings(paper_copy_order_book_fills=True),
            first_observed_at=datetime.now(UTC),
            source_account_state=source_state(holds=True),
            order_book=empty_book,
            mark_prices=PRICES.prices,
        )

    # The 2 BTC target order only finds 0.5 BTC within the 20 bps IOC limit.
    assert partial.processed_fills == 1
    assert held is not None
    assert held.size == Decimal("0.5")
    assert held.margin_mode == "isolated"
    assert unfilled.skip_reasons == {"paper_ioc_unfilled": 1}


@pytest.mark.asyncio
async def test_paper_judges_an_entry_by_its_first_observation_like_live(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    filled_at = datetime.now(UTC) - timedelta(minutes=5)
    aged = settings(trading_copy_max_entry_age_seconds=20)

    async def enter(fill_id: str, first_observed_at: datetime | None) -> object:
        async with integration_sessionmaker() as session:
            paper_account = await session.get(PaperTradingAccount, ACCOUNT)
            assert paper_account is not None
            result = await apply_open_part(
                session,
                account=paper_account,
                allocation=allocation(),
                fill=source_fill(fill_id, timestamp=filled_at),
                part=open_part(),
                source_perp_equity=Decimal("10000"),
                source_leverages={"BTC": Decimal("10")},
                market_prices=PRICES,
                settings=aged,
                first_observed_at=first_observed_at,
                source_account_state=source_state(holds=True),
            )
            await session.rollback()
            return result

    async with integration_sessionmaker() as session:
        await seed(session)

    # Replayed five minutes later, a fill first stored on time still enters.
    on_time = await enter("on-time", filled_at + timedelta(seconds=2))
    late = await enter("late", filled_at + timedelta(seconds=30))
    unobserved = await enter("unobserved", None)

    assert on_time.processed_fills == 1  # type: ignore[attr-defined]
    assert late.skip_reasons == {"source_fill_too_old": 1}  # type: ignore[attr-defined]
    assert unobserved.skip_reasons == {  # type: ignore[attr-defined]
        "source_fill_first_observation_missing": 1
    }


@pytest.mark.asyncio
async def test_paper_fills_record_the_policy_and_app_version_that_decided_them(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    config = settings(app_version="2026-12-03 abc1234")
    async with integration_sessionmaker() as session:
        await seed(session)
        paper_account = await session.get(PaperTradingAccount, ACCOUNT)
        assert paper_account is not None
        result = await apply_open_part(
            session,
            account=paper_account,
            allocation=allocation(),
            fill=source_fill("stamped"),
            part=open_part(),
            source_perp_equity=Decimal("10000"),
            source_leverages={"BTC": Decimal("10")},
            market_prices=PRICES,
            settings=config,
            first_observed_at=datetime.now(UTC),
            source_account_state=source_state(holds=True),
        )
        await session.commit()
        record = await session.scalar(
            select(PaperCopyFill).where(PaperCopyFill.source_fill_id == "stamped")
        )

    assert result.processed_fills == 1
    assert record is not None
    assert record.action == "open"
    assert record.app_version == "2026-12-03 abc1234"
    assert record.policy_fingerprint == copy_policy_fingerprint(config)


@pytest.mark.asyncio
async def test_paper_reads_the_first_observation_from_the_stored_source_fill(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    stored_at = datetime(2026, 10, 1, 12, 0, 3, tzinfo=UTC)
    async with integration_sessionmaker() as session:
        await seed(
            session,
            WalletFill(
                wallet_address=SOURCE,
                external_fill_id="stored",
                coin="BTC",
                side="buy",
                price=Decimal("100"),
                size=Decimal("1"),
                timestamp_ms=int(NOW.timestamp() * 1000),
                received_at=stored_at,
                raw_json={},
            ),
        )
        first_observed_at = await load_paper_first_observations(
            session,
            source_wallet=SOURCE,
            fills=[source_fill("stored"), source_fill("unstored")],
            overrides={"stored": NOW, "unstored": NOW},
        )

    # The stored observation wins; an override only stands in for an unstored fill.
    assert first_observed_at == {"stored": stored_at, "unstored": NOW}


@pytest.mark.asyncio
async def test_a_retained_paper_source_is_reduce_only(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        await seed(session, position(opened_at=datetime.now(UTC)))
        paper_account = await session.get(PaperTradingAccount, ACCOUNT)
        assert paper_account is not None
        result = await apply_open_part(
            session,
            account=paper_account,
            allocation=replace(allocation(), active=False, status_reason="existing_exposure_only"),
            fill=source_fill("retained-add"),
            part=SourceFillPart(
                action="open",
                side="long",
                source_size=Decimal("100"),
                source_notional_usd=Decimal("10000"),
                sequence_index=0,
                start_position=Decimal("100"),
            ),
            source_perp_equity=Decimal("10000"),
            source_leverages={"BTC": Decimal("10")},
            market_prices=PRICES,
            settings=settings(),
            first_observed_at=datetime.now(UTC),
            source_account_state=source_state(holds=True),
        )
        await session.flush()
        held = await session.scalar(select(PaperPosition))
        skipped = await session.scalar(
            select(PaperCopyFill).where(PaperCopyFill.source_fill_id == "retained-add")
        )

    assert result.skip_reasons == {"retained_source_add_blocked": 1}
    assert held is not None
    assert held.size == Decimal("1")
    # The skip keeps what the engine planned, so analytics count it as an entry.
    assert skipped is not None
    assert skipped.planned_action == "open"


@pytest.mark.asyncio
async def test_paper_exits_close_fully_on_a_final_source_close_and_combine_small_closes(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        await seed(session, position(margin_mode="cross", opened_at=datetime.now(UTC)))
        paper_account = await session.get(PaperTradingAccount, ACCOUNT)
        assert paper_account is not None

        async def close(fill_id: str, ratio: str | None, *, holds: bool) -> object:
            result = await apply_close_part(
                session,
                account=paper_account,
                allocation=allocation(),
                fill=source_fill(fill_id),
                part=close_part(ratio),
                source_perp_equity=Decimal("10000"),
                source_leverages={"BTC": Decimal("10")},
                market_prices=PRICES,
                settings=settings(),
                source_account_state=source_state(holds=holds, margin_mode="cross"),
            )
            await session.flush()
            return result

        small = await close("small-1", "0.05", holds=True)
        combined = await close("small-2", "0.06", holds=True)
        held = await session.scalar(select(PaperPosition))
        final = await close("final", None, holds=False)
        remaining = await session.scalar(select(func.count()).select_from(PaperPosition))
        aggregated = await session.scalar(
            select(PaperCopyFill).where(PaperCopyFill.source_fill_id == "small-1")
        )

    assert small.skip_reasons == {"close_below_min_order_notional": 1}  # type: ignore[attr-defined]
    assert combined.processed_fills == 1  # type: ignore[attr-defined]
    assert held is not None
    assert held.size == Decimal("0.89")
    assert final.processed_fills == 1  # type: ignore[attr-defined]
    assert remaining == 0
    assert aggregated is not None
    assert aggregated.skipped_reason == "close_aggregated"
    assert aggregated.planned_action == "close"


@pytest.mark.asyncio
async def test_an_exit_the_book_cannot_fill_is_retried_like_a_live_ioc_exit(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    no_bids = parse_order_book(
        {
            "time": int(datetime.now(UTC).timestamp() * 1000) - 1,
            "levels": [[{"px": "90", "sz": "5"}], [{"px": "101", "sz": "5"}]],
        }
    )
    bids = parse_order_book(
        {
            "time": int(datetime.now(UTC).timestamp() * 1000),
            "levels": [[{"px": "100", "sz": "5"}], [{"px": "101", "sz": "5"}]],
        }
    )
    async with integration_sessionmaker() as session:
        await seed(session, position(margin_mode="cross", opened_at=datetime.now(UTC)))
        paper_account = await session.get(PaperTradingAccount, ACCOUNT)
        assert paper_account is not None

        async def exit_with(book: object) -> object:
            result = await apply_paper_fill_part(
                session,
                account=paper_account,
                allocation=allocation(),
                fill=source_fill("exit"),
                part=close_part("0.5"),
                source_perp_equity=Decimal("10000"),
                source_leverages={"BTC": Decimal("10")},
                market_prices=PRICES,
                settings=settings(paper_copy_order_book_fills=True),
                # Exits are never judged by their age.
                first_observed_at=None,
                source_account_state=source_state(holds=True, margin_mode="cross"),
                order_book=book,  # type: ignore[arg-type]
            )
            await session.flush()
            return result

        unfilled = await exit_with(no_bids)
        retried = await exit_with(bids)
        held = await session.scalar(select(PaperPosition))
        exit_rows = (
            await session.scalars(
                select(PaperCopyFill).where(PaperCopyFill.source_fill_id == "exit")
            )
        ).all()

    assert unfilled.skip_reasons == {"paper_ioc_unfilled": 1}  # type: ignore[attr-defined]
    assert retried.processed_fills == 1  # type: ignore[attr-defined]
    assert held is not None
    assert held.size == Decimal("0.5")
    assert [row.action for row in exit_rows] == ["reduce"]


class MidsClient:
    async def all_mids(self) -> dict[str, str]:
        return {"BTC": "110"}


@pytest.mark.asyncio
async def test_a_manual_close_locks_the_account_and_realizes_the_result(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    held = position(margin_mode="cross")
    async with integration_sessionmaker() as session:
        await seed(session, held)
        result = await close_paper_position_manually(
            session,
            position_id=held.id,
            settings=settings(),
            client=MidsClient(),  # type: ignore[arg-type]
        )
        await session.commit()
        paper_account = await session.get(PaperTradingAccount, ACCOUNT)
        remaining = await session.scalar(select(func.count()).select_from(PaperPosition))

    assert result.processed_fills == 1
    assert remaining == 0
    assert paper_account is not None
    assert paper_account.realized_pnl_usd > Decimal("0")


@pytest.mark.asyncio
async def test_paper_closes_a_copy_its_source_left_after_the_same_grace_period_as_live(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = position(margin_mode="cross")
    async with integration_sessionmaker() as session:
        await seed(
            session,
            held,
            PaperCopyAllocation(
                account_key=ACCOUNT,
                source_wallet=SOURCE,
                rank=1,
                allocation_pct=Decimal("0.2"),
                allocation_usd=Decimal("200"),
                max_total_allocation_pct=Decimal("1"),
                active=True,
            ),
        )
    states = {"": source_state(holds=False)}

    async def keep_allocations(*_: object, **__: object) -> dict:
        return {}

    async def source_states(**_: object) -> dict[str, SourceAccountState]:
        return dict(states)

    monkeypatch.setattr(paper_trading_service, "refresh_copy_allocations", keep_allocations)
    monkeypatch.setattr(
        paper_trading_service, "load_source_account_states_for_positions", source_states
    )

    class ReconciliationClient(MidsClient):
        exchange_time = int(datetime.now(UTC).timestamp() * 1000) - 10

        async def l2_book(self, *, coin: str) -> dict:
            return {
                "coin": coin,
                "time": self.exchange_time,
                "levels": [[{"px": "110", "sz": "0.6"}], [{"px": "111", "sz": "2"}]],
            }

    client = ReconciliationClient()

    async def reconcile(at: datetime) -> tuple[int, PaperPosition | None]:
        async with integration_sessionmaker() as session:
            result = await reconcile_open_paper_positions_for_source(
                session,
                source_wallet=SOURCE,
                settings=settings(paper_copy_order_book_fills=True),
                client=client,  # type: ignore[arg-type]
                now=at,
            )
        async with integration_sessionmaker() as session:
            return result.processed_fills, await session.scalar(select(PaperPosition))

    grace = timedelta(seconds=SOURCE_FLAT_CLOSE_GRACE_SECONDS)
    # The first flat observation only marks the copy, and it stays open inside the grace.
    closed, marked = await reconcile(NOW)
    assert closed == 0
    assert marked is not None
    assert marked.source_flat_observed_at == NOW
    closed, marked = await reconcile(NOW + grace - timedelta(seconds=1))
    assert closed == 0
    assert marked is not None

    # The source holding the position again clears the mark.
    states[""] = source_state(holds=True)
    closed, cleared = await reconcile(NOW + grace)
    assert closed == 0
    assert cleared is not None
    assert cleared.source_flat_observed_at is None

    states[""] = source_state(holds=False)
    restarted = NOW + timedelta(minutes=5)
    await reconcile(restarted)
    reduced, partial = await reconcile(restarted + grace)
    assert reduced == 1 and partial and partial.size == Decimal("0.4")
    unchanged, partial = await reconcile(restarted + grace)
    assert unchanged == 0 and partial and partial.size == Decimal("0.4")
    client.exchange_time += 1
    closed, remaining = await reconcile(restarted + grace)
    async with integration_sessionmaker() as session:
        close_row = await session.scalar(
            select(PaperCopyFill).where(PaperCopyFill.action == "close")
        )

    assert closed == 1
    assert remaining is None
    assert close_row is not None
    assert close_row.source_fill_id == f"reconcile-close:{held.id}"
    assert close_row.sequence_index == 1 and close_row.size == Decimal("0.4")


@pytest.mark.asyncio
async def test_reconcile_does_not_mark_a_replacement_with_an_earlier_flat_observation(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = position()
    replacement = position(opened_at=NOW)

    async def keep_allocations(*_: object, **__: object) -> dict:
        return {}

    async def source_states(**_: object) -> dict[str, SourceAccountState]:
        assert not session.in_transaction()
        async with integration_sessionmaker() as writer:
            previous = await writer.get(PaperPosition, original.id, with_for_update=True)
            assert previous is not None
            await writer.delete(previous)
            await writer.flush()
            writer.add(replacement)
            await writer.commit()
        return {"": source_state(holds=False)}

    monkeypatch.setattr(paper_trading_service, "refresh_copy_allocations", keep_allocations)
    monkeypatch.setattr(
        paper_trading_service, "load_source_account_states_for_positions", source_states
    )
    async with integration_sessionmaker() as session:
        await seed(session, original)
        await reconcile_open_paper_positions_for_source(
            session,
            source_wallet=SOURCE,
            settings=settings(),
            client=MidsClient(),  # type: ignore[arg-type]
            now=NOW,
        )
        assert not session.in_transaction()
    async with integration_sessionmaker() as reader:
        remaining = await reader.scalar(select(PaperPosition))
        assert remaining is not None and remaining.id == replacement.id
        assert remaining.source_flat_observed_at is None


@pytest.mark.asyncio
async def test_reconcile_releases_its_locks_when_the_source_still_holds_the_position(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with integration_sessionmaker() as session:
        await seed(session, position(margin_mode="cross"))

    async def keep_allocations(*_: object, **__: object) -> dict:
        return {}

    async def source_states(**_: object) -> dict[str, SourceAccountState]:
        return {"": source_state(holds=True)}

    monkeypatch.setattr(paper_trading_service, "refresh_copy_allocations", keep_allocations)
    monkeypatch.setattr(
        paper_trading_service, "load_source_account_states_for_positions", source_states
    )

    # A recovery pass keeps using the session for the next source, so the locks
    # of this one must be gone while the session is still open.
    async with integration_sessionmaker() as session:
        result = await reconcile_open_paper_positions_for_source(
            session,
            source_wallet=SOURCE,
            settings=settings(),
            client=MidsClient(),  # type: ignore[arg-type]
            now=NOW,
        )
        assert not session.in_transaction()
        async with integration_sessionmaker() as other:
            locked = await other.scalar(
                select(PaperTradingAccount.key).with_for_update(nowait=True)
            )

    assert result.processed_fills == 0
    assert locked == ACCOUNT


def drawdown_snapshots(*, latest: str) -> list[PaperAccountEquitySnapshot]:
    return [
        PaperAccountEquitySnapshot(
            account_key=ACCOUNT,
            equity_usd=Decimal("1000"),
            recorded_at=NOW - timedelta(hours=30),
        ),
        PaperAccountEquitySnapshot(
            account_key=ACCOUNT,
            equity_usd=Decimal(latest),
            recorded_at=NOW - timedelta(minutes=5),
        ),
    ]


@pytest.mark.asyncio
async def test_the_hard_stop_closes_every_position_and_stops_the_paper_account(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    config = settings(live_trading_hard_stop_drawdown_pct=Decimal("0.35"))
    async with integration_sessionmaker() as session:
        await seed(session, position(margin_mode="cross"), *drawdown_snapshots(latest="640"))

    acted = await run_paper_hard_stops(
        integration_sessionmaker,
        client=MidsClient(),  # type: ignore[arg-type]
        settings=config,
        now=NOW,
    )
    repeat = await run_paper_hard_stops(
        integration_sessionmaker,
        client=MidsClient(),  # type: ignore[arg-type]
        settings=config,
        now=NOW,
    )

    async with integration_sessionmaker() as session:
        paper_account = await session.get(PaperTradingAccount, ACCOUNT)
        remaining = await session.scalar(select(func.count()).select_from(PaperPosition))

    assert acted == 1
    # Nothing is left to close, so the next pass does nothing.
    assert repeat == 0
    assert remaining == 0
    assert paper_account is not None
    assert paper_account.enabled is False
    assert paper_account.exit_only_reason == "hard_stop_drawdown"


@pytest.mark.parametrize(
    ("hard_stop", "latest_equity"),
    [
        # Off by default.
        ("0", "640"),
        # A 30% drawdown is past the entry limit but short of the 35% hard stop.
        ("0.35", "700"),
    ],
)
@pytest.mark.asyncio
async def test_the_hard_stop_leaves_positions_alone_until_it_is_reached(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
    hard_stop: str,
    latest_equity: str,
) -> None:
    config = settings(live_trading_hard_stop_drawdown_pct=Decimal(hard_stop))
    async with integration_sessionmaker() as session:
        await seed(
            session,
            position(margin_mode="cross"),
            *drawdown_snapshots(latest=latest_equity),
        )

    acted = await run_paper_hard_stops(
        integration_sessionmaker,
        client=MidsClient(),  # type: ignore[arg-type]
        settings=config,
        now=NOW,
    )

    async with integration_sessionmaker() as session:
        paper_account = await session.get(PaperTradingAccount, ACCOUNT)
        remaining = await session.scalar(select(func.count()).select_from(PaperPosition))

    assert acted == 0
    assert remaining == 1
    assert paper_account is not None
    assert paper_account.enabled is True


SECOND_SOURCE = "0x" + "6" * 40
WAITING_ADVISORY_LOCKS = text(
    "select count(*) from pg_locks where locktype = 'advisory' and not granted"
)


async def seed_two_sources(session: AsyncSession, *, second_coin: str) -> None:
    session.add(WatchedWallet(address=SECOND_SOURCE, enabled=True))
    await seed(
        session,
        position(margin_mode="cross"),
        position(margin_mode="cross", source_wallet=SECOND_SOURCE, coin=second_coin),
    )


@pytest.mark.asyncio
async def test_close_all_closes_what_it_can_and_reports_the_rest(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        # MidsClient has no ETH price, so only the BTC position can close.
        await seed_two_sources(session, second_coin="ETH")
        result = await close_paper_account_positions_manually(
            session,
            account_key=ACCOUNT,
            settings=settings(),
            client=MidsClient(),  # type: ignore[arg-type]
        )
    async with integration_sessionmaker() as session:
        remaining = (await session.scalars(select(PaperPosition.coin))).all()

    assert result.requested == 2
    assert result.closed.processed_fills == 1
    assert [(failure.coin, failure.detail) for failure in result.failures] == [
        ("ETH", "Execution price is unavailable.")
    ]
    assert remaining == ["ETH"]
    assert "Closed 1 of 2 positions. Could not close: ETH" in paper_close_failures_detail(result)


@pytest.mark.asyncio
async def test_close_all_does_not_hold_the_account_while_waiting_for_the_next_source(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        await seed_two_sources(session, second_coin="BTC")

    async with integration_sessionmaker() as copier:
        # A copy of the second source holds its source lock, then needs the account.
        await lock_paper_source_mutation(copier, source_wallet=SECOND_SOURCE)

        async def close_all() -> object:
            async with integration_sessionmaker() as session:
                return await close_paper_account_positions_manually(
                    session,
                    account_key=ACCOUNT,
                    settings=settings(),
                    client=MidsClient(),  # type: ignore[arg-type]
                )

        closing = asyncio.create_task(close_all())
        async with integration_sessionmaker() as observer:
            for _ in range(100):
                waiting = await observer.scalar(WAITING_ADVISORY_LOCKS)
                await observer.rollback()
                if waiting:
                    break
                await asyncio.sleep(0.05)
        assert waiting == 1

        # Close-all waits for the second source without holding the account row.
        await asyncio.wait_for(
            copier.execute(
                select(PaperTradingAccount.key)
                .where(PaperTradingAccount.key == ACCOUNT)
                .with_for_update()
            ),
            timeout=5,
        )
        await copier.commit()
        result = await asyncio.wait_for(closing, timeout=10)

    async with integration_sessionmaker() as session:
        remaining = await session.scalar(select(func.count()).select_from(PaperPosition))

    assert result.closed.processed_fills == 2  # type: ignore[attr-defined]
    assert result.failures == ()  # type: ignore[attr-defined]
    assert remaining == 0


def second_source_eth(*, side: str, size: str) -> PaperPosition:
    """Another source's cross position in ETH, opened at 100."""

    return position(
        source_wallet=SECOND_SOURCE,
        coin="ETH",
        side=side,
        size=Decimal(size),
        notional_usd=Decimal(size) * Decimal("100"),
        margin_mode="cross",
    )


async def enter_btc_beside(
    sessionmaker: async_sessionmaker[AsyncSession],
    held: PaperPosition,
    *,
    eth_mark: str,
) -> tuple[CopyBatchResult, Decimal | None]:
    """Copy a 100 BTC source entry next to ``held``; returns the result and the copied size."""

    async with sessionmaker() as session:
        await seed(session, held)
        paper_account = await session.get(PaperTradingAccount, ACCOUNT)
        assert paper_account is not None
        result = await apply_open_part(
            session,
            account=paper_account,
            allocation=allocation(),
            fill=source_fill("beside"),
            part=open_part(),
            source_perp_equity=Decimal("10000"),
            source_leverages={"BTC": Decimal("10")},
            market_prices=PRICES,
            settings=settings(),
            first_observed_at=datetime.now(UTC),
            source_account_state=source_state(holds=True),
            mark_prices={"BTC": Decimal("100"), "ETH": Decimal(eth_mark)},
        )
        await session.commit()
        copied = await session.scalar(
            select(PaperPosition.size).where(PaperPosition.source_wallet == SOURCE)
        )
    return result, copied


@pytest.mark.asyncio
async def test_paper_sizes_an_entry_against_equity_at_mark_like_live(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    # 10 ETH bought at 100 trade at 150: the account is worth 1,500 at mark, not its
    # 1,000 cash, so the 20% allocation is 300 and copies 3% of the 100 BTC source position.
    result, copied = await enter_btc_beside(
        integration_sessionmaker,
        second_source_eth(side="long", size="10"),
        eth_mark="150",
    )

    assert result.processed_fills == 1
    assert copied == Decimal("3")


@pytest.mark.asyncio
async def test_the_net_cap_holds_back_entries_the_way_the_account_leans(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    # 15 ETH long at mark is 1.5x the 1,000 equity: no room for another long.
    blocked, _ = await enter_btc_beside(
        integration_sessionmaker,
        second_source_eth(side="long", size="15"),
        eth_mark="100",
    )

    assert blocked.skip_reasons == {"net_exposure_cap_reached": 1}


@pytest.mark.asyncio
async def test_the_net_cap_lets_an_entry_against_the_lean_through(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    result, copied = await enter_btc_beside(
        integration_sessionmaker,
        second_source_eth(side="short", size="15"),
        eth_mark="100",
    )

    assert result.processed_fills == 1
    assert copied == Decimal("2")


@pytest.mark.asyncio
async def test_a_hip3_entry_pays_its_market_fee(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    coin = "xyz:TSLA"
    state = replace(
        source_state(holds=True),
        dex="xyz",
        size_decimals={coin: 4},
        fee_terms={coin: MarketFeeTerms(deployer_fee_scale=Decimal("1"), growth_mode=True)},
        leverage_by_coin={coin: Decimal("10")},
        positions_by_coin={
            coin: SourceCurrentPosition(coin=coin, side="long", size=Decimal("100")),
        },
        margin_mode_by_coin={coin: "isolated"},  # type: ignore[dict-item]
    )
    async with integration_sessionmaker() as session:
        await seed(session)
        paper_account = await session.get(PaperTradingAccount, ACCOUNT)
        assert paper_account is not None
        result = await apply_open_part(
            session,
            account=paper_account,
            allocation=allocation(),
            fill={**source_fill("hip3"), "coin": coin},
            part=open_part(),
            source_perp_equity=Decimal("10000"),
            source_leverages={coin: Decimal("10")},
            market_prices=ExecutionMarketPrices(
                prices={coin: Decimal("100")},
                sources={coin: "test"},
            ),
            settings=settings(paper_copy_fee_rate=Decimal("0.00045")),
            first_observed_at=datetime.now(UTC),
            source_account_state=state,
            fee_terms={coin: MarketFeeTerms(deployer_fee_scale=Decimal("1"), growth_mode=True)},
        )
        await session.commit()
        copied = await session.scalar(select(PaperCopyFill).where(PaperCopyFill.coin == coin))

    # A growth mode market with scale 1 charges 0.2x the base rate: 200 * 0.045% * 0.2.
    assert result.processed_fills == 1
    assert copied is not None
    assert copied.notional_usd == Decimal("200")
    assert copied.fee_usd == Decimal("0.018")


@pytest.mark.asyncio
async def test_equity_snapshots_keep_exposure_at_mark_and_the_btc_price(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        await seed(
            session,
            position(margin_mode="cross"),
            second_source_eth(side="short", size="3"),
        )
        await record_paper_equity_snapshots(
            session,
            mark_prices={"BTC": Decimal("110"), "ETH": Decimal("90")},
            now=NOW,
        )
        await session.commit()
        snapshot = await session.scalar(select(PaperAccountEquitySnapshot))

    assert snapshot is not None
    # 1 BTC long at 110 gains 10 and 3 ETH short at 90 gain 30 on 1,000 cash.
    assert snapshot.equity_usd == Decimal("1040")
    assert snapshot.long_notional_usd == Decimal("110")
    assert snapshot.short_notional_usd == Decimal("270")
    assert snapshot.btc_price == Decimal("110")
