"""Exposure, loss guards, and target-position sizing against a real database."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.db.models import (
    PaperCopyFill,
    PaperPosition,
    PaperTradingAccount,
    TradingAccount,
    TradingAccountPerformanceSnapshot,
    TradingFill,
    TradingOrder,
    TradingPosition,
    WatchedWallet,
)
from app.services.copy_risk_rules import AccountLossState, LossLimitWindows
from app.services.copy_signal_service import (
    ExecutionMarketPrices,
    SourceAccountState,
    SourceFillPart,
)
from app.services.copy_types import CopySourceAllocation
from app.services.live_order_submission import live_source_net_loss_usd, load_live_copy_exposure
from app.services.live_performance_service import (
    live_account_loss_state,
    restart_breached_live_loss_limits,
    thin_live_account_performance_snapshots,
)
from app.services.live_trading_constants import LIVE_EXCHANGE_SOURCE
from app.services.paper_execution_simulator import parse_order_book
from app.services.paper_trading_service import apply_open_part

pytestmark = pytest.mark.integration

ACCOUNT_KEY = "live_sizing"
SOURCE = "0xsizing-source"
OTHER_SOURCE = "0xsizing-other"
THIRD_SOURCE = "0xsizing-third"


def live_account() -> TradingAccount:
    return TradingAccount(
        key=ACCOUNT_KEY,
        account_type="live",
        label="Sizing account",
        status="enabled",
        network="testnet",
        equity_usd=Decimal("1000"),
        config_payload={"lastReconciliation": {"unifiedEquityUsd": "1000"}},
    )


def watched(address: str) -> WatchedWallet:
    return WatchedWallet(address=address, enabled=True)


def snapshot(*, index: str, recorded_at: datetime, started_at: datetime):
    return TradingAccountPerformanceSnapshot(
        account_key=ACCOUNT_KEY,
        account_type="live",
        equity_usd=Decimal("1000") * Decimal(index),
        performance_index=Decimal(index),
        time_weighted_return_pct=Decimal(index) - Decimal("1"),
        tracking_started_at=started_at,
        recorded_at=recorded_at,
        is_baseline=recorded_at == started_at,
    )


def position(*, source_wallet: str, notional: str, unrealized: str | None = None):
    return TradingPosition(
        account_key=ACCOUNT_KEY,
        account_type="live",
        source_wallet=source_wallet,
        coin="ETH" if source_wallet == OTHER_SOURCE else "BTC",
        side="long",
        size=Decimal("1"),
        entry_price=Decimal(notional),
        notional_usd=Decimal(notional),
        leverage=Decimal("2"),
        margin_mode="cross",
        margin_usd=Decimal(notional) / Decimal("2"),
        realized_pnl_usd=Decimal("0"),
        fee_usd=Decimal("0"),
        raw_payload=({"position": {"unrealizedPnl": unrealized}} if unrealized is not None else {}),
        opened_at=datetime.now(UTC),
    )


def fill(*, fill_id: str, realized: str, fee: str, filled_at: datetime) -> TradingFill:
    return TradingFill(
        account_key=ACCOUNT_KEY,
        account_type="live",
        source_wallet=SOURCE,
        source_fill_id=fill_id,
        sequence_index=0,
        exchange_fill_id=f"exchange-{fill_id}",
        coin="BTC",
        action="close",
        side="long",
        price=Decimal("100"),
        size=Decimal("1"),
        notional_usd=Decimal("100"),
        fee_usd=Decimal(fee),
        realized_pnl_usd=Decimal(realized),
        filled_at=filled_at,
    )


@pytest.mark.asyncio
async def test_loss_state_uses_the_rolling_performance_index(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    now = datetime.now(UTC)
    started = now - timedelta(days=8)
    async with integration_sessionmaker() as session:
        session.add(live_account())
        await session.flush()
        session.add_all(
            [
                snapshot(index="1.0", recorded_at=started, started_at=started),
                snapshot(index="1.2", recorded_at=now - timedelta(days=3), started_at=started),
                snapshot(index="1.1", recorded_at=now - timedelta(hours=23), started_at=started),
                snapshot(index="0.99", recorded_at=now, started_at=started),
            ]
        )
        await session.flush()

        state = await live_account_loss_state(session, account_key=ACCOUNT_KEY, now=now)

    assert state is not None
    # 24 hours ago the index was 1.2; seven days ago it was the 1.0 baseline.
    assert state.daily_loss_pct == Decimal("1") - Decimal("0.99") / Decimal("1.2")
    assert state.weekly_loss_pct == Decimal("0.01")
    assert state.drawdown_pct == Decimal("1") - Decimal("0.99") / Decimal("1.2")


@pytest.mark.asyncio
async def test_loss_state_measures_from_the_loss_limit_restart(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    now = datetime.now(UTC)
    started = now - timedelta(days=8)
    restarted = now - timedelta(hours=2)
    async with integration_sessionmaker() as session:
        session.add(live_account())
        await session.flush()
        session.add_all(
            [
                snapshot(index="1.0", recorded_at=started, started_at=started),
                snapshot(index="1.2", recorded_at=now - timedelta(days=3), started_at=started),
                snapshot(index="0.8", recorded_at=now - timedelta(hours=3), started_at=started),
                snapshot(index="0.8", recorded_at=now - timedelta(hours=1), started_at=started),
                snapshot(index="0.76", recorded_at=now, started_at=started),
            ]
        )
        await session.flush()

        whole_history = await live_account_loss_state(session, account_key=ACCOUNT_KEY, now=now)
        since_restart = await live_account_loss_state(
            session,
            account_key=ACCOUNT_KEY,
            now=now,
            windows=LossLimitWindows(restarted, restarted, restarted),
        )
        daily_restart_only = await live_account_loss_state(
            session,
            account_key=ACCOUNT_KEY,
            now=now,
            windows=LossLimitWindows(daily_since=restarted),
        )
        later = now + timedelta(seconds=1)
        before_first_snapshot = await live_account_loss_state(
            session,
            account_key=ACCOUNT_KEY,
            now=now,
            windows=LossLimitWindows(later, later, later),
        )

    assert whole_history is not None
    assert whole_history.drawdown_pct == Decimal("1") - Decimal("0.76") / Decimal("1.2")
    assert since_restart is not None
    # Only the 5% lost after the restart counts in every window.
    assert since_restart.daily_loss_pct == Decimal("0.05")
    assert since_restart.weekly_loss_pct == Decimal("0.05")
    assert since_restart.drawdown_pct == Decimal("0.05")
    assert daily_restart_only is not None
    # A restart of the 24 hour limit hides nothing from the other two limits.
    assert daily_restart_only.daily_loss_pct == Decimal("0.05")
    assert daily_restart_only.weekly_loss_pct == Decimal("0.24")
    assert daily_restart_only.drawdown_pct == whole_history.drawdown_pct
    # Nothing was recorded since the restart, so nothing was lost since it.
    assert before_first_snapshot == AccountLossState(Decimal("0"), Decimal("0"), Decimal("0"))


@pytest.mark.asyncio
async def test_starting_a_breached_live_account_restarts_its_loss_limits(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    now = datetime.now(UTC)
    started = now - timedelta(days=8)
    settings = Settings()
    async with integration_sessionmaker() as session:
        account = live_account()
        session.add(account)
        await session.flush()
        session.add_all(
            [
                snapshot(index="1.0", recorded_at=started, started_at=started),
                snapshot(index="0.7", recorded_at=now - timedelta(minutes=1), started_at=started),
            ]
        )
        await session.flush()

        restart = await restart_breached_live_loss_limits(
            session,
            account=account,
            settings=settings,
            now=now,
        )
        repeat = await restart_breached_live_loss_limits(
            session,
            account=account,
            settings=settings,
            now=now + timedelta(minutes=1),
        )

    # The 30% loss breaches every limit, so every limit restarts.
    assert [entry["rule"] for entry in restart] == [
        "max_weekly_loss",
        "max_drawdown",
        "max_daily_loss",
    ]
    assert account.daily_loss_reset_at == now
    assert account.weekly_loss_reset_at == now
    assert account.drawdown_reset_at == now
    # Nothing has been lost since the restart, so a second start changes nothing.
    assert repeat == []


@pytest.mark.asyncio
async def test_starting_a_live_account_inside_its_limits_keeps_the_loss_windows(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    now = datetime.now(UTC)
    started = now - timedelta(days=8)
    async with integration_sessionmaker() as session:
        account = live_account()
        session.add(account)
        await session.flush()
        session.add_all(
            [
                snapshot(index="1.0", recorded_at=started, started_at=started),
                snapshot(index="0.97", recorded_at=now - timedelta(minutes=1), started_at=started),
            ]
        )
        await session.flush()

        restart = await restart_breached_live_loss_limits(
            session,
            account=account,
            settings=Settings(),
            now=now,
        )

    assert restart == []
    assert account.daily_loss_reset_at is None
    assert account.weekly_loss_reset_at is None
    assert account.drawdown_reset_at is None


@pytest.mark.asyncio
async def test_old_performance_snapshots_are_thinned_without_losing_the_peak(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    now = datetime(2026, 6, 20, 12, 0, tzinfo=UTC)
    started = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
    old_hour = datetime(2026, 6, 2, 10, 0, tzinfo=UTC)
    recent_hour = now - timedelta(days=2)
    async with integration_sessionmaker() as session:
        session.add(live_account())
        await session.flush()
        session.add_all(
            [
                snapshot(index="1.0", recorded_at=started, started_at=started),
                # An old hour: its peak and its last snapshot survive.
                snapshot(index="1.10", recorded_at=old_hour, started_at=started),
                snapshot(
                    index="1.30",
                    recorded_at=old_hour + timedelta(minutes=10),
                    started_at=started,
                ),
                snapshot(
                    index="1.20",
                    recorded_at=old_hour + timedelta(minutes=20),
                    started_at=started,
                ),
                snapshot(
                    index="1.15",
                    recorded_at=old_hour + timedelta(minutes=50),
                    started_at=started,
                ),
                # Inside the loss limit windows nothing is removed.
                snapshot(index="1.05", recorded_at=recent_hour, started_at=started),
                snapshot(
                    index="1.04",
                    recorded_at=recent_hour + timedelta(minutes=1),
                    started_at=started,
                ),
                snapshot(
                    index="1.03",
                    recorded_at=recent_hour + timedelta(minutes=2),
                    started_at=started,
                ),
            ]
        )
        await session.flush()
        before = await live_account_loss_state(session, account_key=ACCOUNT_KEY, now=now)

        await thin_live_account_performance_snapshots(session, account_key=ACCOUNT_KEY, now=now)
        await thin_live_account_performance_snapshots(session, account_key=ACCOUNT_KEY, now=now)

        remaining = (
            await session.scalars(
                select(TradingAccountPerformanceSnapshot.performance_index)
                .where(TradingAccountPerformanceSnapshot.account_key == ACCOUNT_KEY)
                .order_by(TradingAccountPerformanceSnapshot.recorded_at.asc())
            )
        ).all()
        after = await live_account_loss_state(session, account_key=ACCOUNT_KEY, now=now)

    assert [str(index) for index in remaining] == ["1.0", "1.30", "1.15", "1.05", "1.04", "1.03"]
    assert after == before


@pytest.mark.asyncio
async def test_loss_state_is_unknown_without_performance_history(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        session.add(live_account())
        await session.flush()

        state = await live_account_loss_state(
            session,
            account_key=ACCOUNT_KEY,
            now=datetime.now(UTC),
        )

    assert state is None


@pytest.mark.asyncio
async def test_source_loss_combines_recent_realized_and_open_unrealized_losses(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    now = datetime.now(UTC)
    async with integration_sessionmaker() as session:
        session.add_all([live_account(), watched(SOURCE)])
        await session.flush()
        session.add_all(
            [
                fill(fill_id="recent", realized="-30", fee="2", filled_at=now - timedelta(days=1)),
                fill(fill_id="old", realized="-100", fee="1", filled_at=now - timedelta(days=8)),
                position(source_wallet=SOURCE, notional="100", unrealized="-20"),
            ]
        )
        await session.flush()

        loss = await live_source_net_loss_usd(
            session,
            account_key=ACCOUNT_KEY,
            source_wallet=SOURCE,
            now=now,
        )

    assert loss == Decimal("52")


@pytest.mark.asyncio
async def test_exposure_counts_positions_and_unfilled_entry_orders(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with integration_sessionmaker() as session:
        session.add_all([live_account(), watched(SOURCE), watched(OTHER_SOURCE)])
        await session.flush()
        session.add_all(
            [
                position(source_wallet=SOURCE, notional="100"),
                position(source_wallet=OTHER_SOURCE, notional="200"),
                position(source_wallet=LIVE_EXCHANGE_SOURCE, notional="250"),
                TradingOrder(
                    account_key=ACCOUNT_KEY,
                    account_type="live",
                    source_wallet=SOURCE,
                    source_fill_id="pending",
                    sequence_index=0,
                    client_order_id="pending-entry",
                    coin="BTC",
                    action="add",
                    side="long",
                    is_buy=True,
                    reduce_only=False,
                    order_type="ioc",
                    status="ready",
                    requested_size=Decimal("1"),
                    requested_notional_usd=Decimal("50"),
                    filled_size=Decimal("0"),
                    filled_notional_usd=Decimal("0"),
                    fee_usd=Decimal("0"),
                ),
            ]
        )
        await session.flush()
        account = await session.get(TradingAccount, ACCOUNT_KEY)
        assert account is not None

        exposure = await load_live_copy_exposure(
            session,
            account=account,
            source_wallet=SOURCE,
            coin="BTC",
            side="long",
            settings=Settings(),
        )
        excluding_pending = await load_live_copy_exposure(
            session,
            account=account,
            source_wallet=SOURCE,
            coin="BTC",
            side="long",
            settings=Settings(),
            exclude_client_order_id="pending-entry",
        )
        short_entry = await load_live_copy_exposure(
            session,
            account=account,
            source_wallet=SOURCE,
            coin="BTC",
            side="short",
            settings=Settings(),
        )

    assert exposure.source_usd == Decimal("150")
    # Attributed positions (300) exceed the exchange snapshot (250); plus the open order.
    assert exposure.account_usd == Decimal("350")
    # Everything is long, so a long entry meets the whole lean.
    assert exposure.side_net_usd == Decimal("350")
    # BTC: the exchange holds 250 against 100 attributed, plus the open BTC order.
    assert exposure.coin_usd == Decimal("300")
    assert excluding_pending.source_usd == Decimal("100")
    assert excluding_pending.account_usd == Decimal("300")
    # A short entry leans against the long book and the long order.
    assert short_entry.side_net_usd == Decimal("-300")


PAPER_ACCOUNT_KEY = "paper_sizing"


def paper_account() -> PaperTradingAccount:
    return PaperTradingAccount(
        key=PAPER_ACCOUNT_KEY,
        label="Paper sizing",
        starting_balance_usd=Decimal("1000"),
        cash_balance_usd=Decimal("1000"),
        equity_usd=Decimal("1000"),
        realized_pnl_usd=Decimal("0"),
        fee_usd=Decimal("0"),
        enabled=True,
    )


def paper_allocation(source_wallet: str = SOURCE) -> CopySourceAllocation:
    return CopySourceAllocation(
        source_wallet=source_wallet,
        source_label="Sizing source",
        rank=1,
        pool_rank=1,
        score=Decimal("90"),
        allocation_pct=Decimal("0.2"),
        active=True,
        has_realtime_slot=True,
        status_reason="copy_candidate",
    )


def paper_fill(*, fill_id: str, coin: str = "HYPE") -> dict:
    return {
        "externalFillId": fill_id,
        "coin": coin,
        "price": "100",
        "timestampMs": int(datetime.now(UTC).timestamp() * 1000),
    }


def paper_part(*, start_position: str, size: str, side: str = "long") -> SourceFillPart:
    return SourceFillPart(
        action="open",
        side=side,
        source_size=Decimal(size),
        source_notional_usd=Decimal(size) * Decimal("100"),
        sequence_index=0,
        start_position=Decimal(start_position),
    )


@pytest.mark.asyncio
async def test_paper_copy_rounds_the_opening_and_then_tracks_the_target(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    settings = Settings(paper_copy_slippage_bps=Decimal("0"))
    allocation = paper_allocation()
    prices = ExecutionMarketPrices(prices={"HYPE": Decimal("100")}, sources={"HYPE": "test"})

    async def copy(session: AsyncSession, *, fill_id: str, start: str, size: str) -> None:
        account = await session.get(PaperTradingAccount, PAPER_ACCOUNT_KEY)
        assert account is not None
        await apply_open_part(
            session,
            account=account,
            allocation=allocation,
            fill=paper_fill(fill_id=fill_id),
            part=paper_part(start_position=start, size=size),
            source_perp_equity=Decimal("1000000"),
            source_leverages={"HYPE": Decimal("3")},
            source_account_state=SourceAccountState(
                dex="",
                perp_equity=Decimal("1000000"),
                leverage_by_coin={"HYPE": Decimal("3")},
                margin_mode_by_coin={"HYPE": "cross"},
                positions_by_coin={},
                account_mode="default",
                collateral_token=0,
                size_decimals={"HYPE": 4},
            ),
            market_prices=prices,
            mark_prices=prices.prices,
            settings=settings,
            order_book=parse_order_book(
                {
                    "time": int(datetime.now(UTC).timestamp() * 1000),
                    "levels": [[{"px": "99.99", "sz": "1000"}], [{"px": "100", "sz": "1000"}]],
                }
            ),
            first_observed_at=datetime.now(UTC),
        )
        await session.flush()

    async with integration_sessionmaker() as session:
        session.add_all([watched(SOURCE), paper_account()])
        await session.flush()

        # Copy ratio 200 / 1,000,000: one source coin is $0.02 of target at price 100.
        # At a 100.2 limit the buffered minimum requires 0.1008 units.
        # The first add is covered. The second leaves more than half a minimum.
        await copy(session, fill_id="open", start="0", size="10")
        await copy(session, fill_id="small-add", start="10", size="200")
        await copy(session, fill_id="crossing-add", start="210", size="550")

        held = await session.scalar(
            select(PaperPosition).where(PaperPosition.account_key == PAPER_ACCOUNT_KEY)
        )
        fills = list(
            (
                await session.scalars(
                    select(PaperCopyFill)
                    .where(PaperCopyFill.account_key == PAPER_ACCOUNT_KEY)
                    .order_by(PaperCopyFill.source_fill_id)
                )
            ).all()
        )

    assert held is not None
    # Both orders execute at the better book price of 100.
    assert held.notional_usd == Decimal("20.16")
    by_fill = {item.source_fill_id: item for item in fills}
    assert by_fill["open"].notional_usd == Decimal("10.08")
    assert by_fill["small-add"].skipped_reason == "target_position_reached"
    assert by_fill["crossing-add"].notional_usd == Decimal("10.08")


@pytest.mark.asyncio
async def test_sharing_experiment_lets_sources_share_a_coin_only_on_one_side_in_cross_margin(
    integration_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    settings = Settings(paper_copy_slippage_bps=Decimal("0"))
    prices = ExecutionMarketPrices(
        prices={"HYPE": Decimal("100"), "ETH": Decimal("100")},
        sources={"HYPE": "test", "ETH": "test"},
    )

    async def copy(
        session: AsyncSession,
        *,
        source_wallet: str,
        fill_id: str,
        coin: str,
        side: str = "long",
        leverage: str = "3",
        margin_mode: str = "cross",
    ) -> None:
        account = await session.get(PaperTradingAccount, PAPER_ACCOUNT_KEY)
        assert account is not None
        await apply_open_part(
            session,
            account=account,
            allocation=paper_allocation(source_wallet),
            fill=paper_fill(fill_id=fill_id, coin=coin),
            part=paper_part(start_position="0", size="10", side=side),
            source_perp_equity=Decimal("1000000"),
            source_leverages={coin: Decimal(leverage)},
            market_prices=prices,
            mark_prices=prices.prices,
            settings=settings,
            order_book=parse_order_book(
                {
                    "time": int(datetime.now(UTC).timestamp() * 1000),
                    "levels": [[{"px": "99.99", "sz": "1000"}], [{"px": "100", "sz": "1000"}]],
                }
            ),
            first_observed_at=datetime.now(UTC),
            source_account_state=SourceAccountState(
                dex="",
                account_mode="default",
                collateral_token=0,
                size_decimals={coin: 4},
                perp_equity=Decimal("1000000"),
                leverage_by_coin={coin: Decimal(leverage)},
                positions_by_coin={},
                margin_mode_by_coin={coin: margin_mode},
            ),
        )
        await session.flush()

    async with integration_sessionmaker() as session:
        experiment = paper_account()
        experiment.experiment_rules = {"share_cross_market": True}
        session.add_all([watched(SOURCE), watched(OTHER_SOURCE), watched(THIRD_SOURCE), experiment])
        await session.flush()

        await copy(session, source_wallet=SOURCE, fill_id="owner-hype", coin="HYPE")
        # Same side in cross: the joining source uses the owner's leverage setting.
        await copy(
            session,
            source_wallet=OTHER_SOURCE,
            fill_id="joining-hype",
            coin="HYPE",
            leverage="5",
        )
        await copy(
            session,
            source_wallet=THIRD_SOURCE,
            fill_id="third-short",
            coin="HYPE",
            side="short",
        )
        await copy(
            session,
            source_wallet=THIRD_SOURCE,
            fill_id="third-isolated",
            coin="HYPE",
            margin_mode="isolated",
        )
        # An isolated position keeps its coin to itself.
        await copy(
            session,
            source_wallet=SOURCE,
            fill_id="owner-eth",
            coin="ETH",
            leverage="2",
            margin_mode="isolated",
        )
        await copy(session, source_wallet=OTHER_SOURCE, fill_id="other-eth", coin="ETH")
        joined = await session.scalar(
            select(PaperCopyFill).where(PaperCopyFill.source_fill_id == "joining-hype")
        )
        shared = joined.raw_payload["sharedMarket"]

        positions = (
            await session.scalars(
                select(PaperPosition).where(PaperPosition.account_key == PAPER_ACCOUNT_KEY)
            )
        ).all()
        skips = (
            await session.scalars(
                select(PaperCopyFill).where(
                    PaperCopyFill.account_key == PAPER_ACCOUNT_KEY,
                    PaperCopyFill.action == "skip",
                )
            )
        ).all()

    assert {
        (item.source_wallet, item.coin): (item.side, item.leverage, item.margin_mode)
        for item in positions
    } == {
        (SOURCE, "HYPE"): ("long", Decimal("3"), "cross"),
        (OTHER_SOURCE, "HYPE"): ("long", Decimal("3"), "cross"),
        (SOURCE, "ETH"): ("long", Decimal("2"), "isolated"),
    }
    hype = [p for p in positions if p.coin == "HYPE"]
    assert Decimal(shared["grossUsd"]) == sum(p.size for p in hype) * 100
    assert Decimal(shared["marginUsd"]) == sum(p.margin_usd for p in hype)
    assert {item.source_fill_id: item.skipped_reason for item in skips} == {
        "third-short": "paper_market_held_on_opposite_side",
        "third-isolated": "paper_shared_market_requires_cross",
        "other-eth": "paper_shared_market_requires_cross",
    }
