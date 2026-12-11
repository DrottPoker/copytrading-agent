"""Live-equivalent risk and market handling for paper accounts.

Paper accounts follow the same account and source loss limits as live accounts,
pay or receive hourly funding, and are liquidated when margin runs out, so
paper results include the outcomes live trading would have had.

The risk loop fetches market data before locking rows. It locks accounts in
key order before positions and refreshes both, as the copy engine does.
"""

import asyncio
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.db.models import (
    AuditLog,
    PaperAccountEquitySnapshot,
    PaperCopyFill,
    PaperFundingPayment,
    PaperPosition,
    PaperTradingAccount,
)
from app.integrations.hyperliquid_client import HyperliquidClient
from app.services.copy_policy import copy_policy_stamp
from app.services.copy_risk_rules import (
    DAILY_LOSS_RULE,
    DRAWDOWN_RULE,
    AccountLossBreach,
    AccountLossState,
    LossLimitWindows,
    account_loss_breach,
    loss_limit_windows,
    loss_state_from_series,
    restart_breached_loss_limits,
    source_loss_limit_usd,
)
from app.services.copy_signal_service import dex_from_coin, load_mark_prices
from app.services.market_fees import (
    MARKET_FEE_SCHEDULE,
    MarketFeeSchedule,
    MarketFeeTerms,
    paper_fee_usd,
)
from app.services.market_price_cache import MarketPriceCache
from app.services.paper_execution_simulator import (
    SimulatedPosition,
    cross_liquidation_due,
    funding_payment,
    isolated_liquidation_due,
    liquidation_realized_pnl,
    maintenance_margin_usd,
    position_pnl,
)
from app.services.paper_experiments import account_experiment_rules
from app.services.paper_ledger import reconcile_paper_cash
from app.services.trading_core import EntryExposure, side_sign

logger = logging.getLogger(__name__)
ZERO = Decimal("0")
# Same window as the live per-source loss limit.
PAPER_SOURCE_LOSS_WINDOW = timedelta(days=7)
PAPER_EQUITY_SNAPSHOT_RETENTION = timedelta(days=35)
# Missed funding is backfilled at most this far after a worker outage.
PAPER_FUNDING_LOOKBACK = timedelta(hours=24)
PAPER_MAX_LEVERAGE_REFRESH = timedelta(hours=1)
# Equity snapshots keep this market's price, to set net exposure against it.
BENCHMARK_COIN = "BTC"


def apply_account_fee(account: PaperTradingAccount, fee: Decimal) -> None:
    account.fee_usd += fee
    account.cash_balance_usd -= fee
    account.equity_usd = account.cash_balance_usd


def apply_account_realized_result(
    account: PaperTradingAccount,
    *,
    pnl_usd: Decimal,
    fee_usd: Decimal,
) -> None:
    account.realized_pnl_usd += pnl_usd
    account.fee_usd += fee_usd
    account.cash_balance_usd += pnl_usd - fee_usd
    account.equity_usd = account.cash_balance_usd


def apply_account_funding(account: PaperTradingAccount, amount_usd: Decimal) -> None:
    account.funding_usd += amount_usd
    account.cash_balance_usd += amount_usd
    account.equity_usd = account.cash_balance_usd


def clear_paper_account_exit_only(account: PaperTradingAccount) -> None:
    account.exit_only_at = None
    account.exit_only_reason = None


async def restart_breached_paper_loss_limits(
    session: AsyncSession,
    *,
    account: PaperTradingAccount,
    settings: Settings,
    now: datetime,
) -> list[dict[str, str]]:
    """Restart the breached loss limits when a paper account is started again.

    Mirrors live: the start is the review of the breach, so each breached limit
    measures from it instead of stopping the account again at its first new
    entry. A limit inside its bound keeps its window, and the drawdown peak
    restarts only with the drawdown limit.
    """

    if not settings.paper_copy_loss_limits_enabled:
        return []
    restarted = restart_breached_loss_limits(
        account,
        await paper_account_loss_state(
            session,
            account_key=account.key,
            now=now,
            peak_equity_usd=account.peak_equity_usd,
            windows=loss_limit_windows(account),
        ),
        settings=settings,
        now=now,
    )
    if any(entry["rule"] == DRAWDOWN_RULE for entry in restarted):
        # The next snapshot sets the new peak.
        account.peak_equity_usd = None
    if restarted:
        session.add(
            AuditLog(
                actor="dashboard",
                action="paper_account.loss_limits_restarted",
                payload={"accountKey": account.key, "restarted": restarted},
            )
        )
    return restarted


def trip_paper_account_exit_only(
    session: AsyncSession,
    account: PaperTradingAccount,
    *,
    rule: str,
    observed: Decimal,
    limit: Decimal,
    now: datetime,
) -> None:
    """Stop new paper entries after a loss limit, as a live account goes exit-only."""

    account.exit_only_at = now
    account.exit_only_reason = rule
    session.add(
        AuditLog(
            actor="paper_risk",
            action="paper_account.exit_only",
            payload={
                "accountKey": account.key,
                "rule": rule,
                "observed": str(observed),
                "limit": str(limit),
            },
        )
    )


async def paper_account_loss_state(
    session: AsyncSession,
    *,
    account_key: str,
    now: datetime,
    peak_equity_usd: Decimal | None = None,
    windows: LossLimitWindows | None = None,
) -> AccountLossState | None:
    """Rolling losses and drawdown from marked-to-market paper equity snapshots.

    Paper accounts have no deposits or withdrawals, so equity itself is the
    performance index. The drawdown peak is the account's stored peak, because
    snapshots older than the retention are pruned while live keeps its whole
    history. A balance reset clears the snapshots and the peak. ``windows``
    holds the restart of each limit.
    """

    snapshot = PaperAccountEquitySnapshot
    return await loss_state_from_series(
        session,
        value_column=snapshot.equity_usd,
        recorded_at_column=snapshot.recorded_at,
        scope=[snapshot.account_key == account_key],
        now=now,
        windows=windows or LossLimitWindows(),
        stored_peak=peak_equity_usd,
    )


async def refresh_paper_loss_limits(
    session: AsyncSession,
    account: PaperTradingAccount,
    *,
    settings: Settings,
    now: datetime,
) -> AccountLossBreach | None:
    """Bring the account's entry stop in line with its loss limits.

    The rolling 7 day limit and the drawdown limit latch: the account stays
    exit-only until it is started again. The rolling 24 hour limit only pauses
    entries and lifts here once the loss is back inside it, as the window
    moves on or the positions recover. Returns the breach that blocks entries.
    """

    if account.exit_only_at is not None and account.exit_only_reason != DAILY_LOSS_RULE:
        return None
    breach = account_loss_breach(
        await paper_account_loss_state(
            session,
            account_key=account.key,
            now=now,
            peak_equity_usd=account.peak_equity_usd,
            windows=loss_limit_windows(account),
        ),
        settings=settings,
    )
    if breach is None:
        if account.exit_only_at is not None:
            clear_paper_account_exit_only(account)
            session.add(
                AuditLog(
                    actor="paper_risk",
                    action="paper_account.entries_resumed",
                    payload={"accountKey": account.key, "rule": DAILY_LOSS_RULE},
                )
            )
        return None
    if account.exit_only_reason != breach.rule:
        trip_paper_account_exit_only(
            session,
            account,
            rule=breach.rule,
            observed=breach.observed,
            limit=breach.limit,
            now=now,
        )
    return breach


async def paper_source_net_loss_usd(
    session: AsyncSession,
    *,
    account_key: str,
    source_wallet: str,
    now: datetime,
    mark_prices: dict[str, Decimal],
) -> Decimal:
    """Realized net loss on a source over the rolling window plus its unrealized loss."""

    realized = await session.scalar(
        select(
            func.coalesce(func.sum(PaperCopyFill.realized_pnl_usd - PaperCopyFill.fee_usd), ZERO)
        ).where(
            PaperCopyFill.account_key == account_key,
            PaperCopyFill.source_wallet == source_wallet,
            PaperCopyFill.action != "skip",
            PaperCopyFill.filled_at >= now - PAPER_SOURCE_LOSS_WINDOW,
        )
    )
    positions = await session.scalars(
        select(PaperPosition)
        .execution_options(populate_existing=True)
        .where(
            PaperPosition.account_key == account_key,
            PaperPosition.source_wallet == source_wallet,
        )
    )
    unrealized = sum(
        (
            position_pnl(
                side=position.side,
                entry_price=position.entry_price,
                exit_price=mark_prices[position.coin],
                size=position.size,
            )
            for position in positions.all()
            if mark_prices.get(position.coin)
        ),
        ZERO,
    )
    return max(-(Decimal(realized or ZERO) + unrealized), ZERO)


async def paper_entry_risk_reason(
    session: AsyncSession,
    *,
    account: PaperTradingAccount,
    source_wallet: str,
    mark_prices: dict[str, Decimal],
    settings: Settings,
    now: datetime | None = None,
    equity_usd: Decimal | None = None,
) -> str | None:
    """Skip reason when a live loss limit would block this entry, tripping the account.

    ``equity_usd`` is the equity the source loss limit is a share of; entries pass
    the equity at mark, the account value live measures it against.
    """

    if not settings.paper_copy_loss_limits_enabled:
        return None
    if account.exit_only_at is not None and account.exit_only_reason != DAILY_LOSS_RULE:
        return "paper_account_exit_only"
    resolved_now = now or datetime.now(UTC)
    breach = await refresh_paper_loss_limits(
        session,
        account,
        settings=settings,
        now=resolved_now,
    )
    if breach is not None:
        return f"paper_{breach.rule}"
    limit = source_loss_limit_usd(
        equity_usd=max(account.equity_usd if equity_usd is None else equity_usd, ZERO),
        settings=settings,
    )
    if limit is not None:
        loss = await paper_source_net_loss_usd(
            session,
            account_key=account.key,
            source_wallet=source_wallet,
            now=resolved_now,
            mark_prices=mark_prices,
        )
        if loss >= limit:
            return "source_loss_limit"
    return None


def paper_position_mark_notional(
    position: PaperPosition,
    mark_prices: Mapping[str, Decimal],
) -> Decimal:
    """Position value at mark, or at entry when its market has no price."""

    price = mark_prices.get(position.coin)
    if price is None or price <= ZERO:
        return position.notional_usd
    return position.size * price


def paper_entry_equity(
    account: PaperTradingAccount,
    positions: Iterable[PaperPosition],
    mark_prices: Mapping[str, Decimal],
) -> Decimal:
    """Cash plus unrealized PnL at mark, the account value live sizes entries against.

    A position whose market has no price counts at its entry price, adding no PnL.
    Unlike ``paper_marked_equity`` for snapshots, a missing price never voids the
    value, since an entry must still be sized.
    """

    unrealized = ZERO
    for position in positions:
        price = mark_prices.get(position.coin)
        if price is None or price <= ZERO:
            continue
        unrealized += position_pnl(
            side=position.side,
            entry_price=position.entry_price,
            exit_price=price,
            size=position.size,
        )
    return account.cash_balance_usd + unrealized


def paper_entry_exposure(
    positions: Iterable[PaperPosition],
    *,
    source_wallet: str,
    coin: str,
    side: str,
    mark_prices: Mapping[str, Decimal],
) -> EntryExposure:
    """An account's exposure at mark for an entry on ``side``, as live counts it.

    Paper fills at once, so unlike live there are no open entry orders to add.
    """

    direction = side_sign(side)
    source_usd = account_usd = side_net_usd = coin_usd = ZERO
    for position in positions:
        notional = paper_position_mark_notional(position, mark_prices)
        account_usd += notional
        side_net_usd += direction * side_sign(position.side) * notional
        if position.source_wallet == source_wallet:
            source_usd += notional
        if position.coin == coin:
            coin_usd += notional
    return EntryExposure(
        source_usd=source_usd,
        account_usd=account_usd,
        side_net_usd=side_net_usd,
        coin_usd=coin_usd,
    )


def paper_marked_equity(
    account: PaperTradingAccount,
    positions: Iterable[PaperPosition],
    mark_prices: dict[str, Decimal],
) -> Decimal | None:
    """Cash plus unrealized PnL; None when a position has no price."""

    unrealized = ZERO
    for position in positions:
        price = mark_prices.get(position.coin)
        if not price:
            return None
        unrealized += position_pnl(
            side=position.side,
            entry_price=position.entry_price,
            exit_price=price,
            size=position.size,
        )
    return account.cash_balance_usd + unrealized


async def record_paper_equity_snapshots(
    session: AsyncSession,
    *,
    mark_prices: dict[str, Decimal],
    now: datetime,
    settings: Settings | None = None,
) -> int:
    """Record marked equity per account; with ``settings``, refresh the loss limits on it."""

    # Accounts are updated (peak equity), so lock them in key order like every risk pass.
    accounts = await lock_paper_accounts(session)
    await reconcile_paper_cash(session, accounts, verify_events=True)
    positions = list(
        (
            await session.scalars(select(PaperPosition).execution_options(populate_existing=True))
        ).all()
    )
    btc_price = mark_prices.get(BENCHMARK_COIN)
    recorded = 0
    for account in accounts:
        account_positions = [item for item in positions if item.account_key == account.key]
        equity = paper_marked_equity(account, account_positions, mark_prices)
        if equity is None:
            continue
        equity = max(equity, ZERO)
        session.add(
            PaperAccountEquitySnapshot(
                account_key=account.key,
                equity_usd=equity,
                long_notional_usd=sum(
                    (
                        paper_position_mark_notional(position, mark_prices)
                        for position in account_positions
                        if position.side == "long"
                    ),
                    ZERO,
                ),
                short_notional_usd=sum(
                    (
                        paper_position_mark_notional(position, mark_prices)
                        for position in account_positions
                        if position.side == "short"
                    ),
                    ZERO,
                ),
                btc_price=btc_price if btc_price is not None and btc_price > ZERO else None,
                recorded_at=now,
            )
        )
        if account.peak_equity_usd is None or equity > account.peak_equity_usd:
            account.peak_equity_usd = equity
        recorded += 1
    if settings is not None and settings.paper_copy_loss_limits_enabled:
        # The limits read the snapshots just added. A stopped account is left
        # alone: its start restarts whatever is breached.
        await session.flush()
        for account in accounts:
            if account.enabled:
                await refresh_paper_loss_limits(session, account, settings=settings, now=now)
    await session.execute(
        delete(PaperAccountEquitySnapshot).where(
            PaperAccountEquitySnapshot.recorded_at < now - PAPER_EQUITY_SNAPSHOT_RETENTION
        )
    )
    return recorded


def simulated_position(
    position: PaperPosition,
    *,
    max_leverages: dict[str, int],
) -> SimulatedPosition:
    return SimulatedPosition(
        key=position.coin,
        side=position.side,
        size=position.size,
        entry_price=position.entry_price,
        margin_usd=position.margin_usd,
        margin_mode=position.margin_mode,
        funding_usd=position.funding_usd,
        max_leverage=max_leverages.get(position.coin),
    )


async def lock_paper_accounts(session: AsyncSession) -> list[PaperTradingAccount]:
    result = await session.scalars(
        select(PaperTradingAccount)
        .where(PaperTradingAccount.archived_at.is_(None))
        .order_by(PaperTradingAccount.key.asc())
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return list(result.all())


async def lock_paper_positions(session: AsyncSession) -> list[PaperPosition]:
    """Lock after accounts and refresh any inventory retained by the session."""

    result = await session.scalars(
        select(PaperPosition)
        .order_by(PaperPosition.account_key, PaperPosition.coin, PaperPosition.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return list(result.all())


async def run_paper_liquidations(
    session: AsyncSession,
    *,
    mark_prices: dict[str, Decimal],
    max_leverages: dict[str, int],
    settings: Settings,
    now: datetime,
    fee_terms: Mapping[str, MarketFeeTerms] | None = None,
) -> int:
    """Liquidate isolated positions and cross accounts that ran out of margin."""

    accounts = await lock_paper_accounts(session)
    positions = await lock_paper_positions(session)
    liquidated = 0
    for account in accounts:
        open_positions = [position for position in positions if position.account_key == account.key]
        if not open_positions:
            continue
        for position in [item for item in open_positions if item.margin_mode == "isolated"]:
            price = mark_prices.get(position.coin)
            if not price:
                continue
            simulated = simulated_position(position, max_leverages=max_leverages)
            if isolated_liquidation_due(simulated, mark_price=price):
                await liquidate_paper_position(
                    session,
                    account=account,
                    position=position,
                    simulated=simulated,
                    mark_price=price,
                    settings=settings,
                    now=now,
                    fee_terms=fee_terms,
                )
                open_positions.remove(position)
                liquidated += 1
        cross_positions = [item for item in open_positions if item.margin_mode != "isolated"]
        if cross_positions and cross_liquidation_due(
            [simulated_position(item, max_leverages=max_leverages) for item in open_positions],
            cash_balance_usd=account.cash_balance_usd,
            mark_prices=mark_prices,
        ):
            for position in cross_positions:
                await liquidate_paper_position(
                    session,
                    account=account,
                    position=position,
                    simulated=simulated_position(position, max_leverages=max_leverages),
                    mark_price=mark_prices[position.coin],
                    settings=settings,
                    now=now,
                    fee_terms=fee_terms,
                )
                liquidated += 1
    return liquidated


async def liquidate_paper_position(
    session: AsyncSession,
    *,
    account: PaperTradingAccount,
    position: PaperPosition,
    simulated: SimulatedPosition,
    mark_price: Decimal,
    settings: Settings,
    now: datetime,
    fee_terms: Mapping[str, MarketFeeTerms] | None = None,
) -> None:
    notional_usd = position.size * mark_price
    realized_pnl = liquidation_realized_pnl(simulated, mark_price=mark_price)
    fee = paper_fee_usd(
        notional_usd,
        coin=position.coin,
        fee_terms=fee_terms or {},
        settings=settings,
    )
    apply_account_realized_result(account, pnl_usd=realized_pnl, fee_usd=fee)
    stamp = copy_policy_stamp(settings, account_experiment_rules(account))
    session.add(
        PaperCopyFill(
            account_key=account.key,
            source_wallet=position.source_wallet,
            source_fill_id=f"liquidation:{position.id}",
            sequence_index=0,
            coin=position.coin,
            action="liquidation",
            side=position.side,
            price=mark_price,
            size=position.size,
            notional_usd=notional_usd,
            leverage=position.leverage,
            margin_usd=position.margin_usd,
            fee_usd=fee,
            realized_pnl_usd=realized_pnl,
            filled_at=now,
            raw_payload={
                "liquidation": {
                    "marginMode": position.margin_mode,
                    "markPrice": str(mark_price),
                    "entryPrice": str(position.entry_price),
                    "maintenanceMarginUsd": str(
                        maintenance_margin_usd(simulated, mark_price=mark_price)
                    ),
                    "fundingUsd": str(position.funding_usd),
                },
                "paper": {
                    "openedAt": position.opened_at.isoformat(),
                    "durationMs": int((now - position.opened_at).total_seconds() * 1000),
                    "leverage": str(position.leverage),
                    "marginUsd": str(position.margin_usd),
                },
            },
            app_version=stamp.app_version,
            policy_fingerprint=stamp.fingerprint,
        )
    )
    logger.warning(
        "paper position liquidated account=%s source=%s coin=%s mode=%s pnl=%s",
        account.key,
        position.source_wallet,
        position.coin,
        position.margin_mode,
        realized_pnl,
    )
    await session.delete(position)


async def apply_paper_funding(
    session: AsyncSession,
    *,
    rates_by_coin: Mapping[str, list[tuple[datetime, Decimal]]],
    mark_prices: dict[str, Decimal],
    now: datetime,
) -> int:
    """Charge or credit hourly funding to open paper positions, once per position and hour."""

    accounts = {account.key: account for account in await lock_paper_accounts(session)}
    positions = await lock_paper_positions(session)
    applied = 0
    for position in positions:
        account = accounts.get(position.account_key)
        price = mark_prices.get(position.coin)
        if account is None or not price:
            continue
        for funding_time, rate in rates_by_coin.get(position.coin, []):
            if not position.opened_at < funding_time <= now:
                continue
            amount = funding_payment(side=position.side, size=position.size, price=price, rate=rate)
            inserted = await session.scalar(
                insert(PaperFundingPayment)
                .values(
                    position_id=position.id,
                    account_key=position.account_key,
                    source_wallet=position.source_wallet,
                    coin=position.coin,
                    side=position.side,
                    funding_time=funding_time,
                    funding_rate=rate,
                    size=position.size,
                    price=price,
                    amount_usd=amount,
                )
                .on_conflict_do_nothing(constraint="ux_paper_funding_payments_position_time")
                .returning(PaperFundingPayment.id)
            )
            if inserted is None:
                continue
            position.funding_usd += amount
            apply_account_funding(account, amount)
            applied += 1
    return applied


async def funding_history(
    client: HyperliquidClient,
    *,
    coin: str,
    start_time_ms: int,
) -> list[tuple[datetime, Decimal]]:
    try:
        rows = await client.funding_history(coin=coin, start_time_ms=start_time_ms)
    except Exception as exc:
        logger.warning("paper funding history fetch failed coin=%s error=%s", coin, exc)
        return []
    rates: list[tuple[datetime, Decimal]] = []
    for row in rows:
        try:
            funding_time = datetime.fromtimestamp(int(row["time"]) / 1000, tz=UTC).replace(
                second=0,
                microsecond=0,
            )
            rate = Decimal(str(row["fundingRate"]))
        except KeyError, TypeError, ValueError, ArithmeticError:
            continue
        rates.append((funding_time, rate))
    return rates


async def load_max_leverages(client: HyperliquidClient, *, dexes: Iterable[str]) -> dict[str, int]:
    """Maximum leverage per coin from exchange metadata, for maintenance margin."""

    leverages: dict[str, int] = {}
    for dex in sorted(set(dexes)):
        try:
            meta = await client.meta(dex=dex or None)
        except Exception as exc:
            logger.warning("paper max leverage fetch failed dex=%s error=%s", dex or "default", exc)
            continue
        universe = meta.get("universe")
        if not isinstance(universe, list):
            continue
        for asset in universe:
            if not isinstance(asset, dict):
                continue
            name = asset.get("name")
            max_leverage = asset.get("maxLeverage")
            if isinstance(name, str) and isinstance(max_leverage, int) and max_leverage > 0:
                leverages[name] = max_leverage
    return leverages


@dataclass
class PaperRiskLoopState:
    last_snapshot_at: datetime | None = None
    last_funding_hour: datetime | None = None
    max_leverages: dict[str, int] = field(default_factory=dict)
    max_leverages_loaded_at: datetime | None = None


@dataclass(frozen=True)
class PaperRiskRunResult:
    liquidated: int = 0
    funding_payments: int = 0
    snapshots: int = 0


async def run_paper_risk_once(
    sessionmaker: Any,
    *,
    client: HyperliquidClient,
    settings: Settings,
    state: PaperRiskLoopState,
    price_cache: MarketPriceCache | None = None,
    now: datetime | None = None,
    fee_schedule: MarketFeeSchedule | None = None,
) -> PaperRiskRunResult:
    """One pass of liquidation checks, hourly funding, and equity snapshots."""

    resolved_now = now or datetime.now(UTC)
    async with sessionmaker() as session:
        coins = set((await session.scalars(select(PaperPosition.coin).distinct())).all())
        await session.commit()
    # The benchmark is priced even without a position in it, for the snapshots.
    mark_prices = await load_mark_prices(
        client=client,
        coins=coins | {BENCHMARK_COIN},
        price_cache=price_cache,
    )
    if coins and (
        state.max_leverages_loaded_at is None
        or resolved_now - state.max_leverages_loaded_at >= PAPER_MAX_LEVERAGE_REFRESH
    ):
        state.max_leverages = await load_max_leverages(
            client,
            dexes={"", *(dex_from_coin(coin) for coin in coins)},
        )
        state.max_leverages_loaded_at = resolved_now

    liquidated = 0
    if settings.paper_copy_liquidation_enabled and coins:
        fee_terms = await (fee_schedule or MARKET_FEE_SCHEDULE).terms_for(client, coins)
        async with sessionmaker() as session:
            liquidated = await run_paper_liquidations(
                session,
                mark_prices=mark_prices,
                max_leverages=state.max_leverages,
                settings=settings,
                now=resolved_now,
                fee_terms=fee_terms,
            )
            await session.commit()

    funding_payments = 0
    current_hour = resolved_now.replace(minute=0, second=0, microsecond=0)
    # Funding settles on the hour; read it once the hour's rate is published.
    if (
        settings.paper_copy_funding_enabled
        and coins
        and state.last_funding_hour != current_hour
        and resolved_now - current_hour >= timedelta(minutes=1)
    ):
        # Network requests must finish before the account and position locks.
        start_ms = int((resolved_now - PAPER_FUNDING_LOOKBACK).timestamp() * 1000)
        markets = sorted(coins)
        histories = await asyncio.gather(
            *(funding_history(client, coin=coin, start_time_ms=start_ms) for coin in markets)
        )
        async with sessionmaker() as session:
            funding_payments = await apply_paper_funding(
                session,
                rates_by_coin=dict(zip(markets, histories, strict=True)),
                mark_prices=mark_prices,
                now=resolved_now,
            )
            await session.commit()
        state.last_funding_hour = current_hour

    snapshots = 0
    if state.last_snapshot_at is None or resolved_now - state.last_snapshot_at >= timedelta(
        seconds=settings.paper_copy_equity_snapshot_seconds
    ):
        async with sessionmaker() as session:
            snapshots = await record_paper_equity_snapshots(
                session,
                mark_prices=mark_prices,
                now=resolved_now,
                settings=settings,
            )
            await session.commit()
        state.last_snapshot_at = resolved_now
    return PaperRiskRunResult(
        liquidated=liquidated,
        funding_payments=funding_payments,
        snapshots=snapshots,
    )
