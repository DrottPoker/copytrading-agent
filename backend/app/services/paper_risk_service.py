"""Live-equivalent risk and market handling for paper accounts.

Paper accounts follow the same account and source loss limits as live accounts,
pay or receive hourly funding, and are liquidated when margin runs out, so
paper results include the outcomes live trading would have had.

The risk loop fetches market data before locking rows. It locks accounts in
key order before positions and refreshes both, as the copy engine does.
"""

import asyncio
import logging
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import monotonic_ns
from typing import Any

from sqlalchemy import delete, func, select, true
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.db.models import (
    AuditLog,
    PaperAccountEquitySnapshot,
    PaperBookDepth,
    PaperCopyAllocation,
    PaperCopyFill,
    PaperFundingExposure,
    PaperFundingHour,
    PaperFundingPayment,
    PaperPosition,
    PaperTradingAccount,
    WatchedWallet,
)
from app.integrations.hyperliquid_client import HyperliquidClient
from app.integrations.hyperliquid_info_budget import info_priority
from app.services.copy_policy import COPY_ENGINE_VERSION, copy_policy_stamp
from app.services.copy_risk_rules import (
    DAILY_LOSS_RULE,
    DRAWDOWN_RULE,
    HARD_STOP_RULE,
    AccountLossBreach,
    AccountLossState,
    LossLimitWindows,
    LossReferences,
    account_loss_breach,
    hard_stop_breached,
    load_loss_references,
    loss_limit_windows,
    loss_state_from_series,
    restart_breached_loss_limits,
    source_loss_limit_usd,
)
from app.services.market_fees import (
    MARKET_FEE_SCHEDULE,
    MarketFeeSchedule,
    MarketFeeTerms,
    paper_fee_usd,
)
from app.services.market_price_cache import MarketPriceCache, dex_from_coin
from app.services.paper_attribution import sample
from app.services.paper_execution_simulator import (
    OrderBook,
    SimulatedPosition,
    cross_liquidation_due,
    funding_payment,
    isolated_liquidation_due,
    liquidation_realized_pnl,
    maintenance_margin_usd,
    position_pnl,
)
from app.services.paper_experiments import account_experiment_rules
from app.services.paper_funding import fetch_rates, record_rates, stage_hours, store_quotes
from app.services.paper_ledger import reconcile_paper_cash
from app.services.paper_liquidity import (
    consume_paper_book,
    load_paper_order_books,
    reduce_paper_position,
)
from app.services.risk_quotes import QuoteCache, RiskQuote, Tiers, fresh_marks
from app.services.trading_core import EntryExposure, side_sign

logger = logging.getLogger(__name__)
ZERO = Decimal("0")
# Same window as the live per-source loss limit.
PAPER_SOURCE_LOSS_WINDOW = timedelta(days=7)
PAPER_EQUITY_SNAPSHOT_RETENTION = timedelta(days=35)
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
            current_value=account.last_marked_equity_usd,
        ),
        settings=settings,
        now=now,
    )
    if any(entry["rule"] == DRAWDOWN_RULE for entry in restarted):
        # The next mark sets the new peak.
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
    current_value: Decimal | None = None,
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
        current_value=current_value,
    )


@dataclass(frozen=True)
class SourceAmounts:
    realized: Decimal
    funding: Decimal
    as_of: datetime
    valid_until: datetime | None


@dataclass
class LockedEntryInputs:
    """Local to one locked account, source and entry-only transaction."""

    positions: list[PaperPosition] | None = None
    references: LossReferences | None = None
    amounts: SourceAmounts | None = None
    depth: dict[tuple[str, str], PaperBookDepth] = field(default_factory=dict)


async def refresh_paper_loss_limits(
    session: AsyncSession,
    account: PaperTradingAccount,
    *,
    settings: Settings,
    now: datetime,
    current_value: Decimal | None = None,
    inputs: LockedEntryInputs | None = None,
) -> AccountLossBreach | None:
    """Bring the account's entry stop in line with its loss limits.

    The rolling 7 day limit and the drawdown limit latch: the account stays
    exit-only until it is started again. The rolling 24 hour limit only pauses
    entries and lifts here once the loss is back inside it, as the window
    moves on or the positions recover. Returns the breach that blocks entries.
    """

    if account.exit_only_reason == HARD_STOP_RULE:
        return None
    state: AccountLossState | None
    if inputs is not None and current_value is not None:
        refs = inputs.references
        if refs is None or now < refs.as_of or (refs.valid_until and now >= refs.valid_until):
            snapshot = PaperAccountEquitySnapshot
            refs = inputs.references = await load_loss_references(
                session,
                value_column=snapshot.equity_usd,
                recorded_at_column=snapshot.recorded_at,
                scope=[snapshot.account_key == account.key],
                now=now,
                windows=loss_limit_windows(account),
                track_boundaries=True,
            )
        state = refs.at(current_value, account.peak_equity_usd)
    else:
        state = await paper_account_loss_state(
            session,
            account_key=account.key,
            now=now,
            peak_equity_usd=account.peak_equity_usd,
            windows=loss_limit_windows(account),
            current_value=current_value,
        )
    if state is not None and hard_stop_breached(state, settings=settings):
        trip_paper_account_exit_only(
            session,
            account,
            rule=HARD_STOP_RULE,
            observed=state.drawdown_pct,
            limit=settings.live_trading_hard_stop_drawdown_pct,
            now=now,
        )
        return AccountLossBreach(
            HARD_STOP_RULE,
            "hard stop",
            state.drawdown_pct,
            settings.live_trading_hard_stop_drawdown_pct,
        )
    if account.exit_only_at is not None and account.exit_only_reason != DAILY_LOSS_RULE:
        return None
    breach = account_loss_breach(state, settings=settings)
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


async def load_source_amounts(
    session: AsyncSession,
    account_key: str,
    source_wallet: str,
    since: datetime,
    now: datetime,
    *,
    track_boundaries: bool,
) -> SourceAmounts:
    """Include new dated rows and expire old ones at their rolling window edges."""
    fills = PaperCopyFill
    payments = PaperFundingPayment

    def totals(stamp: Any, value: Any, *conditions: Any) -> Any:
        if not track_boundaries:
            return select(func.sum(value)).where(*conditions, stamp.between(since, now)).subquery()
        return (
            select(
                func.sum(value).filter(stamp <= now),
                func.min(stamp).filter(stamp <= now),
                func.min(stamp).filter(stamp > now),
            )
            .where(*conditions, stamp >= since)
            .subquery()
        )

    trades = totals(
        fills.filled_at,
        fills.realized_pnl_usd - fills.fee_usd,
        fills.account_key == account_key,
        fills.source_wallet == source_wallet,
        fills.action != "skip",
    )
    paid = totals(
        payments.funding_time,
        payments.amount_usd,
        payments.account_key == account_key,
        payments.source_wallet == source_wallet,
    )
    row = (await session.execute(select(trades, paid).join_from(trades, paid, true()))).one()
    until = None
    if track_boundaries:
        realized, oldest_trade, next_trade, funding, oldest_payment, next_payment = row
        expiries = [t + PAPER_SOURCE_LOSS_WINDOW for t in (oldest_trade, oldest_payment) if t]
        until = min((t for t in (*expiries, next_trade, next_payment) if t), default=None)
    else:
        realized, funding = row
    return SourceAmounts(realized or ZERO, funding or ZERO, now, until)


async def paper_source_net_loss_usd(
    session: AsyncSession,
    *,
    account_key: str,
    source_wallet: str,
    now: datetime,
    mark_prices: dict[str, Decimal],
    missing: list[str] | None = None,
    locked_account: PaperTradingAccount | None = None,
    account_positions: list[PaperPosition] | None = None,
    inputs: LockedEntryInputs | None = None,
) -> Decimal | None:
    """Realized net loss on a source over the rolling window plus its unrealized loss."""

    reset_at = (
        locked_account.balance_reset_at
        if locked_account is not None
        else await session.scalar(
            select(PaperTradingAccount.balance_reset_at).where(
                PaperTradingAccount.key == account_key
            )
        )
    )
    since = max(now - PAPER_SOURCE_LOSS_WINDOW, reset_at or now - PAPER_SOURCE_LOSS_WINDOW)
    amounts = inputs.amounts if inputs else None
    if (
        amounts is None
        or now < amounts.as_of
        or (amounts.valid_until and now >= amounts.valid_until)
    ):
        amounts = await load_source_amounts(
            session, account_key, source_wallet, since, now, track_boundaries=inputs is not None
        )
        if inputs is not None:
            inputs.amounts = amounts
    if account_positions is None:
        held = list(
            await session.scalars(
                select(PaperPosition)
                .execution_options(populate_existing=True)
                .where(
                    PaperPosition.account_key == account_key,
                    PaperPosition.source_wallet == source_wallet,
                )
            )
        )
    else:
        held = [p for p in account_positions if p.source_wallet == source_wallet]
    for position in held:
        if not mark_prices.get(position.coin):
            if missing is not None:
                missing.append(position.coin)
            return None
    unrealized = sum(
        (
            position_pnl(
                side=position.side,
                entry_price=position.entry_price,
                exit_price=mark_prices[position.coin],
                size=position.size,
            )
            for position in held
        ),
        ZERO,
    )
    return max(-(amounts.realized + unrealized + amounts.funding), ZERO)


async def paper_entry_risk_reason(
    session: AsyncSession,
    *,
    account: PaperTradingAccount,
    source_wallet: str,
    mark_prices: dict[str, Decimal],
    settings: Settings,
    now: datetime | None = None,
    equity_usd: Decimal | None = None,
    missing: list[str] | None = None,
    account_positions: list[PaperPosition] | None = None,
    inputs: LockedEntryInputs | None = None,
) -> str | None:
    """Skip reason when a live loss limit would block this entry, tripping the account.

    ``equity_usd`` is the equity the source loss limit is a share of; entries pass
    the equity at mark, the account value live measures it against.
    """

    resolved_now = now or datetime.now(UTC)
    if equity_usd is not None:
        record_marked_value(account, equity_usd, resolved_now)
    if not settings.paper_copy_loss_limits_enabled:
        return None
    breach = await refresh_paper_loss_limits(
        session,
        account,
        settings=settings,
        now=resolved_now,
        current_value=equity_usd,
        inputs=inputs,
    )
    if breach is not None:
        return f"paper_{breach.rule}"
    if account.exit_only_at is not None:
        return "paper_account_exit_only"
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
            missing=missing,
            locked_account=account if account_positions is not None else None,
            account_positions=account_positions,
            inputs=inputs,
        )
        if loss is None:
            valuation_gap(account, "Incomplete source valuation", resolved_now)
            return "paper_valuation_unavailable"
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


def record_marked_value(account: PaperTradingAccount, value: Decimal, now: datetime) -> None:
    account.last_marked_at = now
    account.last_marked_equity_usd = value
    account.valuation_issue = None
    account.valuation_issue_since = None
    baseline = account.starting_balance_usd if account.drawdown_reset_at is None else ZERO
    account.peak_equity_usd = max(account.peak_equity_usd or ZERO, baseline, value)


def valuation_gap(account: PaperTradingAccount, reason: str, now: datetime) -> None:
    account.valuation_issue = reason
    account.valuation_issue_since = account.valuation_issue_since or now


def mark_issue(
    coins: set[str], quotes: dict[str, RiskQuote], ttl: float, now: datetime
) -> tuple[str, str, str] | None:
    for coin in sorted(coins):
        q = quotes.get(coin)
        if q is None or q.mark is None:
            return (
                coin,
                "missing_quote" if q is None else "missing_mark",
                f"Missing mark for {coin}",
            )
        if not q.fresh(now, ttl):
            reason = "stale_mark" if q.valid_timestamps(now) else "invalid_timestamps"
            return coin, reason, f"Stale mark for {coin}"
        if not q.tiers:
            return coin, "missing_tiers", f"Missing maintenance tiers for {coin}"
    return None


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
    *,
    missing: list[str] | None = None,
) -> Decimal | None:
    """Cash plus unrealized PnL; None when a position has no price."""

    unrealized = ZERO
    for position in positions:
        price = mark_prices.get(position.coin)
        if price is None or not price.is_finite() or price <= ZERO:
            if missing is not None:
                missing.append(position.coin)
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
    retain: bool = True,
    quotes: dict[str, RiskQuote] | None = None,
) -> int:
    """Record marked equity per account; with ``settings``, refresh the loss limits on it."""

    # Accounts are updated (peak equity), so lock them in key order like every risk pass.
    accounts = await lock_paper_accounts(session)
    if retain:
        await reconcile_paper_cash(session, accounts, verify_events=True)
    positions = list(
        (
            await session.scalars(select(PaperPosition).execution_options(populate_existing=True))
        ).all()
    )
    source_activity = None
    # Funding booked in this pass can post after the market sample clock.
    cash_through = await session.scalar(select(func.clock_timestamp())) if retain else None
    allocations: dict[str, dict[str, bool]] = {}
    if retain and positions:
        allocation = PaperCopyAllocation
        for key, source, active in await session.execute(
            select(allocation.account_key, allocation.source_wallet, allocation.active)
            .join(
                PaperPosition,
                (PaperPosition.account_key == allocation.account_key)
                & (PaperPosition.source_wallet == allocation.source_wallet),
            )
            .distinct()
        ):
            allocations.setdefault(key, {})[source] = active
    if retain and settings and settings.decision_history_enabled and positions:
        states = await session.execute(
            select(WatchedWallet.address, WatchedWallet.copy_eligibility_started_at).where(
                WatchedWallet.address.in_({p.source_wallet for p in positions})
            )
        )
        source_activity = {address: since is not None for address, since in states}
    valuation_start = monotonic_ns()
    gaps: Counter[str] = Counter()
    recorded = 0
    for account in accounts:
        account_positions = [item for item in positions if item.account_key == account.key]
        if quotes is not None and settings is not None:
            ttl = settings.trading_copy_market_price_cache_stale_seconds
            blocked = mark_issue(
                {p.coin for p in account_positions}, quotes, ttl, datetime.now(UTC)
            )
            if blocked:
                _, reason, issue = blocked
                gaps[reason] += 1
                if retain:
                    sample(session, account, account_positions, mark_prices, now, issue)
                valuation_gap(account, issue, now)
                continue
        equity = paper_marked_equity(account, account_positions, mark_prices)
        if equity is None:
            gaps["incomplete_coverage"] += 1
            if retain:
                sample(
                    session,
                    account,
                    account_positions,
                    mark_prices,
                    now,
                    "Incomplete mark coverage",
                )
            valuation_gap(account, "Incomplete mark coverage", now)
            continue
        equity = max(equity, ZERO)
        record_marked_value(account, equity, now)
        if settings and settings.paper_copy_loss_limits_enabled and account.enabled:
            await refresh_paper_loss_limits(
                session, account, settings=settings, now=now, current_value=equity
            )
        if not retain:
            continue
        btc_price = mark_prices.get(BENCHMARK_COIN)
        if quotes is not None and settings is not None:
            benchmark = quotes.get(BENCHMARK_COIN)
            if not benchmark or not benchmark.fresh(
                datetime.now(UTC), settings.trading_copy_market_price_cache_stale_seconds
            ):
                btc_price = None
        sample(
            session,
            account,
            account_positions,
            mark_prices,
            now,
            source_activity=source_activity,
            allocations=allocations.get(account.key, {}),
            interval=settings.paper_copy_equity_snapshot_seconds if settings else None,
            cash_through=cash_through,
        )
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
        recorded += 1
    if gaps:
        logger.warning(
            "Paper valuation gaps accounts=%d blocked=%d reasons=%s retained=%s valuation_ms=%.1f",
            len(accounts),
            sum(gaps.values()),
            dict(gaps),
            retain,
            (monotonic_ns() - valuation_start) / 1e6,
        )
    if not retain:
        return 0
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
    tiers: dict[str, Tiers] | None = None,
) -> SimulatedPosition:
    return SimulatedPosition(
        key=position.coin,
        side=position.side,
        size=position.size,
        entry_price=position.entry_price,
        margin_usd=position.margin_usd,
        margin_mode=position.margin_mode,
        funding_usd=position.funding_usd - position.released_funding_usd,
        max_leverage=max_leverages.get(position.coin),
        tiers=(tiers or {}).get(position.coin, ()),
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


def liquidation_markets(
    positions: list[SimulatedPosition],
    cash: Decimal,
    marks: dict[str, Decimal],
    tiers: dict[str, Tiers],
) -> set[str]:
    held = [replace(p, tiers=tiers.get(p.key, ())) for p in positions]
    due = {
        p.key
        for p in held
        if p.margin_mode == "isolated"
        and p.key in marks
        and isolated_liquidation_due(p, mark_price=marks[p.key])
    }
    if cross_liquidation_due(held, cash_balance_usd=cash, mark_prices=marks):
        due.update(p.key for p in held if p.margin_mode != "isolated")
    return due


async def run_paper_liquidations(
    session: AsyncSession,
    *,
    mark_prices: dict[str, Decimal],
    max_leverages: dict[str, int],
    tiers: dict[str, Tiers] | None = None,
    books: dict[str, OrderBook] | None = None,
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
            simulated = simulated_position(position, max_leverages=max_leverages, tiers=tiers)
            if isolated_liquidation_due(simulated, mark_price=price):
                filled = await liquidate_paper_position(
                    session,
                    book=(books or {}).get(position.coin),
                    account=account,
                    position=position,
                    simulated=simulated,
                    mark_price=price,
                    settings=settings,
                    now=now,
                    fee_terms=fee_terms,
                )
                if filled:
                    open_positions.remove(position)
                liquidated += int(filled)
        cross_positions = [item for item in open_positions if item.margin_mode != "isolated"]
        if cross_positions and cross_liquidation_due(
            [
                simulated_position(item, max_leverages=max_leverages, tiers=tiers)
                for item in open_positions
            ],
            cash_balance_usd=account.cash_balance_usd,
            mark_prices=mark_prices,
        ):
            for position in cross_positions:
                filled = await liquidate_paper_position(
                    session,
                    book=(books or {}).get(position.coin),
                    account=account,
                    position=position,
                    simulated=simulated_position(
                        position, max_leverages=max_leverages, tiers=tiers
                    ),
                    mark_price=mark_prices[position.coin],
                    settings=settings,
                    now=now,
                    fee_terms=fee_terms,
                )
                liquidated += int(filled)
    return liquidated


async def liquidate_paper_position(
    session: AsyncSession,
    *,
    account: PaperTradingAccount,
    position: PaperPosition,
    simulated: SimulatedPosition,
    book: OrderBook | None,
    mark_price: Decimal,
    settings: Settings,
    now: datetime,
    fee_terms: Mapping[str, MarketFeeTerms] | None = None,
) -> bool:
    reference = (
        (book.bids[0].price + book.asks[0].price) / 2
        if book and book.bids and book.asks
        else mark_price
    )
    execution = await consume_paper_book(
        session,
        book,
        account_key=account.key,
        coin=position.coin,
        is_buy=position.side == "short",
        size=position.size,
        observed_price=reference,
        settings=settings,
    )
    if execution and execution.residual > ZERO:
        valuation_gap(account, f"Liquidation awaiting depth for {position.coin}", now)
    if execution and (execution.unfilled or execution.average_price is None):
        return False
    price = (execution.average_price if execution else None) or mark_price
    size = execution.filled_size if execution else position.size
    ratio = size / position.size
    part = replace(
        simulated,
        size=size,
        margin_usd=position.margin_usd * ratio,
        funding_usd=simulated.funding_usd * ratio,
    )
    notional_usd = size * price
    realized_pnl = liquidation_realized_pnl(part, mark_price=price)
    source_id = f"liquidation:{position.id}"
    previous = await session.scalar(
        select(func.max(PaperCopyFill.sequence_index)).where(
            PaperCopyFill.account_key == account.key, PaperCopyFill.source_fill_id == source_id
        )
    )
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
            balance_epoch=account.balance_epoch,
            source_wallet=position.source_wallet,
            source_fill_id=source_id,
            sequence_index=0 if previous is None else previous + 1,
            coin=position.coin,
            action="liquidation" if size == position.size else "reduce",
            side=position.side,
            price=price,
            size=size,
            notional_usd=notional_usd,
            leverage=position.leverage,
            margin_usd=part.margin_usd,
            fee_usd=fee,
            realized_pnl_usd=realized_pnl,
            filled_at=now,
            raw_payload={
                "diagnostics": {"engineVersion": COPY_ENGINE_VERSION},
                "originPolicy": position.origin_policy,
                "positionId": str(position.id),
                "trace": {"simulatedAt": datetime.now(UTC).isoformat()},
                "requestedSize": str(execution.requested_size if execution else size),
                "liquidation": {
                    "marginMode": position.margin_mode,
                    "markPrice": str(mark_price),
                    "entryPrice": str(position.entry_price),
                    "maintenanceMarginUsd": str(
                        maintenance_margin_usd(simulated, mark_price=mark_price)
                    ),
                    "fundingUsd": str(part.funding_usd),
                    "book": execution.payload() if execution else None,
                },
                "paper": {
                    "openedAt": position.opened_at.isoformat(),
                    "durationMs": int((now - position.opened_at).total_seconds() * 1000),
                    "leverage": str(position.leverage),
                    "marginUsd": str(part.margin_usd),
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
    remaining = await reduce_paper_position(
        session, position, close_size=size, realized_pnl=realized_pnl, fee=fee
    )
    return remaining == ZERO


async def apply_paper_funding(
    session: AsyncSession,
    *,
    rates: dict[str, dict[datetime, Decimal]],
    due: dict[str, datetime],
    now: datetime,
) -> Counter[tuple[datetime, str]]:
    """Settle only captured boundary inventory. Rates can arrive after a close."""
    accounts = {a.key: a for a in await lock_paper_accounts(session)}
    positions = {p.id: p for p in await lock_paper_positions(session)}
    await record_rates(session, rates, due, now)
    exposure = PaperFundingExposure
    hour = PaperFundingHour
    rows = await session.execute(
        select(exposure, hour)
        .join(hour, (exposure.coin == hour.coin) & (exposure.boundary == hour.boundary))
        .where(
            exposure.status == "pending",
            hour.rate.is_not(None),
            hour.oracle.is_not(None),
            hour.boundary <= now,
        )
        .order_by(exposure.boundary, exposure.position_id)
        .with_for_update(of=exposure)
        .limit(1000)
    )
    applied: Counter[tuple[datetime, str]] = Counter()
    for item, price in rows:
        account = accounts.get(item.account_key)
        if account is None or account.balance_epoch != item.epoch:
            item.status = "superseded"
            continue
        if price.oracle is None or price.rate is None:
            continue
        amount = funding_payment(
            side=item.side, size=item.size, price=price.oracle, rate=price.rate
        )
        inserted = await session.scalar(
            insert(PaperFundingPayment)
            .values(
                position_id=item.position_id,
                account_key=item.account_key,
                source_wallet=item.source_wallet,
                coin=item.coin,
                side=item.side,
                funding_time=item.boundary,
                funding_rate=price.rate,
                size=item.size,
                price=price.oracle,
                amount_usd=amount,
            )
            .on_conflict_do_nothing(constraint="ux_paper_funding_payments_position_time")
            .returning(PaperFundingPayment.id)
        )
        item.status = "settled"
        if inserted is None:
            continue
        current = positions.get(item.position_id)
        if current is not None:
            current.funding_usd += amount
            current.released_funding_usd += amount * (1 - item.retained_fraction)
        apply_account_funding(account, amount)
        applied[item.boundary, dex_from_coin(item.coin) or "default"] += 1
    return applied


@dataclass
class PaperRiskLoopState:
    last_snapshot_at: datetime | None = None


@dataclass(frozen=True)
class PaperRiskRunResult:
    liquidated: int = 0
    funding_payments: int = 0
    snapshots: int = 0


type Preflight = list[tuple[Decimal, list[SimulatedPosition]]]


def risk_inventory(
    accounts: list[PaperTradingAccount], held: list[PaperPosition]
) -> tuple[set[str], Preflight]:
    return {p.coin for p in held}, [
        (
            a.cash_balance_usd,
            [simulated_position(p, max_leverages={}) for p in held if p.account_key == a.key],
        )
        for a in accounts
    ]


async def risk_market_inputs(
    client: HyperliquidClient,
    settings: Settings,
    cache: QuoteCache,
    schedule: MarketFeeSchedule,
    coins: set[str],
    preflight: Preflight,
) -> tuple[dict[str, MarketFeeTerms], dict[str, RiskQuote], dict[str, OrderBook]]:
    fees = {}
    if settings.paper_copy_liquidation_enabled and coins:
        fees = await schedule.terms_for(client, coins)
    ttl = settings.trading_copy_market_price_cache_stale_seconds
    # Held positions need the execution budget. Exits still precede these reads.
    async with info_priority("execution" if coins else "background"):
        quotes = await cache.fetch(client, coins | {BENCHMARK_COIN}, ttl)
    books = {}
    if settings.paper_copy_liquidation_enabled and settings.paper_copy_order_book_fills:
        candidates: set[str] = set()
        tiers = {c: q.tiers for c, q in quotes.items() if q.tiers}
        marks = {c: v for c, v in fresh_marks(quotes, ttl).items() if c in tiers}
        for cash, positions in preflight:
            candidates.update(liquidation_markets(positions, cash, marks, tiers))
        books = await load_paper_order_books(client, coins=candidates, settings=settings)
    return fees, quotes, books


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
        accounts = await lock_paper_accounts(session)
        due = await stage_hours(
            session, now=resolved_now, enabled=settings.paper_copy_funding_enabled
        )
        held = list(await session.scalars(select(PaperPosition)))
        coins, preflight = risk_inventory(accounts, held)
        await session.commit()

    rate_start = monotonic_ns()
    rates = await fetch_rates(client, due, log_requests=True)
    markets_start = monotonic_ns()
    schedule = fee_schedule or MARKET_FEE_SCHEDULE
    ttl = settings.trading_copy_market_price_cache_stale_seconds
    cache = price_cache.risk_quotes if price_cache else QuoteCache()
    fees, quotes, books = await risk_market_inputs(
        client, settings, cache, schedule, coins, preflight
    )
    retain = state.last_snapshot_at is None or resolved_now - state.last_snapshot_at >= timedelta(
        seconds=settings.paper_copy_equity_snapshot_seconds
    )
    write_start = monotonic_ns()
    async with sessionmaker() as session:
        for attempt in range(2):
            accounts = await lock_paper_accounts(session)
            held = await lock_paper_positions(session)
            lock_ms = (monotonic_ns() - write_start) / 1e6
            await store_quotes(session, quotes, ttl, datetime.now(UTC))
            required = {p.coin for p in held}
            checked = datetime.now(UTC)
            expired = {c for c in required if c in quotes and not quotes[c].fresh(checked, ttl)}
            added = required - coins
            missing = {c for c in required if c not in quotes or quotes[c].mark is None}
            retry = attempt == 0 and bool(expired or added)
            if attempt or expired or missing or retain:
                logger.info(
                    "Paper risk marks attempt=%d held=%d new=%d expired=%d missing=%d "
                    "btc_expired=%s lock_ms=%.1f oldest_ms=%.1f btc_receipt_age_ms=%s retry=%s",
                    attempt + 1,
                    len(required),
                    len(added),
                    len(expired),
                    len(missing),
                    BENCHMARK_COIN in expired,
                    lock_ms,
                    max(
                        (quotes[c].age_seconds(checked) * 1000 for c in required & quotes.keys()),
                        default=0,
                    ),
                    round((checked - quotes[BENCHMARK_COIN].received_at).total_seconds() * 1000)
                    if BENCHMARK_COIN in quotes
                    else None,
                    retry,
                )
            if not retry:
                break
            coins, preflight = risk_inventory(accounts, held)
            # Preserve eligible oracle receipts, then release all locks before the retry.
            await session.commit()
            try:
                async with asyncio.timeout(min(ttl, 5)):
                    fees, quotes, books = await risk_market_inputs(
                        client, settings, cache, schedule, coins, preflight
                    )
            except TimeoutError:
                logger.warning("Paper risk mark refresh timed out")
            write_start = monotonic_ns()
        settled = (
            await apply_paper_funding(session, rates=rates, due=due, now=resolved_now)
            if settings.paper_copy_funding_enabled
            else Counter()
        )
        marks = fresh_marks(quotes, ttl)
        snapshots = await record_paper_equity_snapshots(
            session,
            mark_prices=marks,
            quotes=quotes,
            now=resolved_now,
            settings=settings,
            retain=retain,
        )
        liquidated = 0
        if settings.paper_copy_liquidation_enabled and coins:
            marks = fresh_marks(quotes, ttl)
            liquidated = await run_paper_liquidations(
                session,
                mark_prices={c: v for c, v in marks.items() if quotes[c].tiers},
                max_leverages={c: q.tiers[0][1] for c, q in quotes.items() if q.tiers},
                tiers={c: q.tiers for c, q in quotes.items()},
                settings=settings,
                now=resolved_now,
                fee_terms=fees,
                books=books,
            )
        await session.commit()
        committed_at = datetime.now(UTC)
        write_ms = (monotonic_ns() - write_start) / 1e6
    for boundary, dex in sorted(
        set(settled) | {(hour, dex_from_coin(coin) or "default") for coin, hour in due.items()}
    ):
        logger.info(
            "Funding settlement boundary=%s dex=%s pass_started=%s committed=%s "
            "payments=%d rate_batch_ms=%.1f market_inputs_ms=%.1f risk_transaction_ms=%.1f",
            boundary,
            dex,
            resolved_now,
            committed_at,
            settled[boundary, dex],
            (markets_start - rate_start) / 1e6,
            (write_start - markets_start) / 1e6,
            write_ms,
        )
    if retain:
        state.last_snapshot_at = resolved_now
    return PaperRiskRunResult(
        liquidated=liquidated, funding_payments=settled.total(), snapshots=snapshots
    )
