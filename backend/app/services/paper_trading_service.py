import asyncio
import logging
from collections.abc import Collection, Iterable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from itertools import batched
from time import monotonic_ns
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, and_, delete, func, literal, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.db.models import (
    AuditLog,
    LiveCopyFillState,
    PaperAccountEquitySnapshot,
    PaperBookDepth,
    PaperCashEpoch,
    PaperCopyAllocation,
    PaperCopyFill,
    PaperExecutionEvent,
    PaperPosition,
    PaperQuarantine,
    PaperTradingAccount,
    TradingAccount,
    TradingOrder,
    TradingPosition,
    WalletFill,
    WalletMonitoringStat,
    WalletScore,
    WatchedWallet,
)
from app.integrations.hyperliquid_client import HyperliquidClient
from app.integrations.hyperliquid_info_budget import info_priority
from app.schemas.paper_trading import (
    PaperAccountPerformanceResponse,
    PaperSummaryView,
    PaperTradingPolicyRead,
    PaperTradingSummaryResponse,
)
from app.schemas.wallet import normalize_wallet_address
from app.services.copy_decision import (
    ALLOCATION_INACTIVE,
    ALLOCATION_INACTIVE_ADD,
    CLOSE_BELOW_MIN_ORDER,
    CLOSE_RATIO_MISSING,
    CLOSE_SIZE_ZERO,
    FIRST_OBSERVATION_MISSING,
    INVALID_SOURCE_PRICE,
    MATCHING_POSITION_MISSING,
    OPPOSITE_POSITION,
    SOURCE_EQUITY_MISSING,
    SOURCE_FILL_TOO_OLD,
    CopyPosition,
    aggregate_below_min_close,
    decide_close,
    decide_entry,
    decision_expired,
    entry_admission_reason,
    entry_follows_activation,
    entry_margin_issue,
    entry_precheck,
    source_flat_close_due,
)
from app.services.copy_outcomes import (
    MANUAL_CLOSE_FILL_ID_PREFIX,
    RECOVERY_CLOSE_FILL_ID_PREFIX,
    TIME_LIMIT_CLOSE_FILL_ID_PREFIX,
    planned_copy_action,
)
from app.services.copy_policy import (
    COPY_ENGINE_VERSION,
    copy_policy_fingerprint,
    copy_policy_stamp,
)
from app.services.copy_risk_rules import (
    DAILY_LOSS_RULE,
    HARD_STOP_RULE,
    hard_stop_breached,
    loss_limit_windows,
)
from app.services.copy_signal_service import (
    ExecutionContext,
    ExecutionMarketPrices,
    SourceAccountState,
    SourceFillPart,
    SourceStateCache,
    apply_adverse_slippage,
    decimal_or_none,
    decimal_or_zero,
    dex_from_coin,
    fill_datetime,
    fill_read_priority,
    is_preexisting_source_add,
    leverage_for_fill,
    load_execution_market_prices,
    load_mid_prices,
    load_source_account_state,
    load_source_account_states,
    part_requires_source_equity,
    plan_source_fill,
    raw_json_from_fill,
    resolve_coin_decimal,
    resolve_coin_margin_mode,
    resolve_source_current_position,
    side_from_fill_direction,
    sorted_source_fills,
    source_fill_age_exceeds_entry_limit,
    source_state_available_for_reconciliation,
    timestamp_ms,
)
from app.services.copy_types import (
    CopyAllocationCache,
    CopyBatchResult,
    CopySourceAllocation,
    combine_batch_results,
)
from app.services.decision_history import append_selection
from app.services.execution_trace import PricingClock, paper_decision, paper_trace
from app.services.hyperliquid_account_mode import COPYABLE_MODES, source_mode_blocks_copying
from app.services.live_copy_state_service import (
    POSITION_EPSILON as LIVE_POSITION_EPSILON,
)
from app.services.live_copy_state_service import (
    live_copy_unresolved_exit_predicate,
    live_copy_unresolved_order_predicate,
)
from app.services.live_trading_constants import LIVE_EXCHANGE_SOURCE, LIVE_MANUAL_TEST_SOURCE
from app.services.market_fees import (
    MARKET_FEE_SCHEDULE,
    MarketFeeSchedule,
    MarketFeeTerms,
    paper_fee_usd,
)
from app.services.market_price_cache import MarketPriceCache
from app.services.paper_attribution import boundary
from app.services.paper_diagnostics import StageClock, diagnostics, signal_id, valuation
from app.services.paper_execution_simulator import (
    IocFill,
    OrderBook,
    position_pnl,
)
from app.services.paper_experiments import (
    JOIN_PREEXISTING_ON_ADD,
    MIN_SOURCE_HOLD_HOURS,
    RETAINED_SOURCE_MAX_HOLD_HOURS,
    SHARE_CROSS_MARKET,
    WAIT_FOR_MINIMUM,
    PaperExperimentRules,
    account_experiment_rules,
)
from app.services.paper_funding import OBSERVATION_WINDOW, store_quotes
from app.services.paper_ledger import reconcile_paper_cash
from app.services.paper_liquidity import (
    consume_paper_book,
    current_book,
    effective_leverage,
    encode_levels,
    load_paper_order_books,
    reduce_paper_position,
)
from app.services.paper_pending_entries import Opening, advance_opening
from app.services.paper_performance_service import (
    build_paper_account_performance,
    load_paper_round_trips,
    load_paper_source_performance_rows,
    paper_stats_since,
)
from app.services.paper_recovery import (
    ReplayPage,
    acknowledge_page,
    begin_turn,
    pending_exits,
    record_stall,
    recovery_health,
    recovery_sources,
    stage_page,
    superseded_inputs,
)
from app.services.paper_risk_service import (
    LockedEntryInputs,
    apply_account_fee,
    apply_account_realized_result,
    clear_paper_account_exit_only,
    liquidation_markets,
    mark_issue,
    paper_account_loss_state,
    paper_entry_exposure,
    paper_entry_risk_reason,
    paper_marked_equity,
    restart_breached_paper_loss_limits,
    simulated_position,
    trip_paper_account_exit_only,
    valuation_gap,
)
from app.services.realtime_subscription_state_service import (
    RealtimeSubscriptionSnapshot,
    load_realtime_subscription_state,
    realtime_subscription_stale_after_seconds,
)
from app.services.risk_quotes import QuoteCache, RiskQuote, fresh_marks
from app.services.source_entry import check_committed_source
from app.services.trading_account_service import sync_paper_trading_account_mirrors
from app.services.trading_core import (
    MinOrderAdjustment as PaperMinOrderAdjustment,
)
from app.services.trading_core import (
    TradeIntent,
    build_copy_trade_intent,
    copy_allocation_pct,
    copy_min_order_notional_usd,
    executed_sizing,
    margin_from_notional,
    parse_margin_mode,
    parse_trade_action,
    parse_trade_side,
    safe_leverage,
    trade_intent_payload,
    trade_is_buy,
)

logger = logging.getLogger(__name__)
ZERO = Decimal("0")
ONE = Decimal("1")
POSITION_EPSILON = Decimal("0.00000001")
BPS_DENOMINATOR = Decimal("10000")

PAPER_COPY_SOURCE_LOCK_NAMESPACE = "paper_copy_source"
MONITORING_MIN_SNAPSHOT_GAP_SECONDS = 60
POSITION_ADD_FILL_ACTIONS = frozenset({"add"})
POSITION_CLOSE_FILL_ACTIONS = frozenset({"reduce", "close", "flip_close"})
RETRIABLE_EXIT_SKIP_REASONS = frozenset(
    {
        "source_account_state_missing",
        "source_account_state_fetch_failed",
        "source_account_margin_summary_missing",
        "source_account_mode_unavailable",
        "source_perp_equity_missing",
        "source_perp_equity_zero",
        "source_unified_equity_unavailable",
        "execution_price_unavailable",
        # Live retries an IOC exit the book could not fill, so paper retries it too.
        "paper_ioc_unfilled",
        "paper_book_unavailable",
    }
)
SUMMARY_MARKET_PRICE_CACHE = MarketPriceCache()
# Stored paper reason names for engine-neutral decision reasons.
PAPER_DECISION_REASONS = {
    FIRST_OBSERVATION_MISSING: "source_fill_first_observation_missing",
    SOURCE_FILL_TOO_OLD: "source_fill_too_old",
    INVALID_SOURCE_PRICE: "invalid_price",
    OPPOSITE_POSITION: "opposite_paper_position",
    ALLOCATION_INACTIVE: "retained_source_new_position_blocked",
    ALLOCATION_INACTIVE_ADD: "retained_source_add_blocked",
    SOURCE_EQUITY_MISSING: "source_perp_equity_zero",
    MATCHING_POSITION_MISSING: "no_matching_paper_position",
    CLOSE_RATIO_MISSING: "missing_source_start_position",
    CLOSE_SIZE_ZERO: "invalid_close_size",
}
PAPER_CLOSE_AGGREGATED_REASON = "close_aggregated"


class PaperPositionCloseError(Exception):
    status_code = 400

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class PaperPositionNotFoundError(PaperPositionCloseError):
    status_code = 404


class PaperPositionCloseUnavailableError(PaperPositionCloseError):
    status_code = 409


class PaperAccountResetError(Exception):
    status_code = 400

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class PaperAccountResetNotFoundError(PaperAccountResetError):
    status_code = 404


class PaperAccountResetUnavailableError(PaperAccountResetError):
    status_code = 409


class PaperAccountControlError(Exception):
    status_code = 400

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class PaperAccountControlNotFoundError(PaperAccountControlError):
    status_code = 404


class PaperAccountCreateError(Exception):
    status_code = 400

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class PaperAccountCreateUnavailableError(PaperAccountCreateError):
    status_code = 501


class PaperAccountDeleteError(Exception):
    status_code = 400

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class PaperAccountDeleteNotFoundError(PaperAccountDeleteError):
    status_code = 404


class PaperAccountPerformanceNotFoundError(Exception):
    status_code = 404

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


@dataclass(frozen=True)
class PaperCloseFailure:
    coin: str
    detail: str


@dataclass(frozen=True)
class PaperAccountCloseResult:
    """Outcome of closing every position of a paper account, one position at a time."""

    requested: int
    closed: CopyBatchResult
    failures: tuple[PaperCloseFailure, ...]


@dataclass(frozen=True)
class WalletMonitoringSummary:
    first_monitored_at: datetime | None
    current_monitoring_started_at: datetime | None
    last_monitored_at: datetime | None
    monitored_seconds: int


async def get_paper_trading_summary(
    session: AsyncSession,
    *,
    settings: Settings | None = None,
    recent_fill_limit: int = 100,
    client: HyperliquidClient | None = None,
    include_market_prices: bool = True,
    refresh_allocations: bool = False,
    view: PaperSummaryView = "full",
    account_key: str | None = None,
) -> PaperTradingSummaryResponse:
    resolved_settings = settings or get_settings()
    source_allocations: dict[str, CopySourceAllocation] = {}
    if refresh_allocations:
        source_allocations = await refresh_copy_allocations(
            session,
            settings=resolved_settings,
        )
        await session.commit()
    elif view != "overview":
        source_allocations = {
            allocation.source_wallet.lower(): allocation
            for allocation in await load_copy_source_allocations(
                session,
                settings=resolved_settings,
            )
        }
    realtime_monitoring = await load_realtime_subscription_state(
        session,
        stale_after_seconds=realtime_subscription_stale_after_seconds(
            resolved_settings.realtime_subscription_refresh_seconds
        ),
    )

    accounts_result = await session.execute(
        select(PaperTradingAccount, PaperCashEpoch.cash_usd)
        .outerjoin(
            PaperCashEpoch,
            and_(
                PaperCashEpoch.account_id == PaperTradingAccount.account_id,
                PaperCashEpoch.epoch == PaperTradingAccount.balance_epoch,
            ),
        )
        .where(PaperTradingAccount.archived_at.is_(None))
        .order_by(PaperTradingAccount.key.asc())
    )
    allocations = (
        [] if view == "overview" else await load_summary_allocations(session, source_allocations)
    )
    positions_result = await session.execute(
        select(PaperPosition).order_by(
            PaperPosition.account_key.asc(),
            PaperPosition.source_wallet.asc(),
            PaperPosition.coin.asc(),
        )
    )
    account_rows = accounts_result.all()
    accounts = [row[0] for row in account_rows]
    ledger = {row[0].key: row[1] for row in account_rows}
    positions = list(positions_result.scalars().all())
    detail_keys = [account.key for account in accounts]
    detail_account_key = None
    if view == "overview":
        detail_keys = []
    elif view == "research" and detail_keys:
        detail_account_key = account_key if account_key in detail_keys else detail_keys[0]
        detail_keys = [detail_account_key]

    # The limit applies per account, so a busy account cannot crowd out another one.
    recent_fills: list[PaperCopyFill] = []
    for key in detail_keys:
        fills_result = await session.scalars(
            select(PaperCopyFill)
            .where(PaperCopyFill.account_key == key)
            .order_by(PaperCopyFill.filled_at.desc(), PaperCopyFill.created_at.desc())
            .limit(recent_fill_limit)
        )
        recent_fills.extend(fills_result.all())
    # Monitoring time is shared, so the set of sources must still span all accounts.
    source_performance_rows = (
        await load_paper_source_performance_rows(session) if detail_keys else []
    )
    summary_source_wallets = [
        *(allocation.source_wallet for allocation in allocations),
        *(position.source_wallet for position in positions if view != "overview"),
        *(fill.source_wallet for fill in recent_fills),
        *(row["source_wallet"] for row in source_performance_rows),
        *(allocation.source_wallet for allocation in source_allocations.values()),
    ]
    source_labels = await load_paper_source_labels(session, source_wallets=summary_source_wallets)
    monitoring_stats = await load_wallet_monitoring_stats(
        session,
        source_wallets=summary_source_wallets,
        settings=resolved_settings,
        now=datetime.now(UTC),
    )
    if not source_allocations:
        source_allocations = paper_source_allocations_from_copy_rows(
            allocations=allocations,
            source_labels=source_labels,
        )
    quotes: dict[str, RiskQuote] = {}
    ttl = resolved_settings.trading_copy_market_price_cache_stale_seconds
    if include_market_prices and positions:
        coins = {p.coin for p in positions}
        if client is None:
            async with HyperliquidClient(resolved_settings) as hyperliquid_client:
                quotes = await SUMMARY_MARKET_PRICE_CACHE.risk_quotes.fetch(
                    hyperliquid_client, coins, ttl
                )
        else:
            quotes = await SUMMARY_MARKET_PRICE_CACHE.risk_quotes.fetch(client, coins, ttl)
    market_prices = fresh_marks(quotes, ttl)
    updated_at = datetime.now(UTC)
    position_fill_counts = (
        await load_paper_position_fill_counts(session, positions=positions) if detail_keys else {}
    )
    position_rows = [
        paper_position_read(
            position,
            mark_price=market_prices.get(position.coin),
            price_updated_at=quotes[position.coin].received_at
            if position.coin in market_prices
            else None,
            source_label=source_labels.get(position.source_wallet.lower()),
            fill_counts=position_fill_counts.get(position.id, (0, 0)),
        )
        for position in positions
    ]
    return PaperTradingSummaryResponse(
        detail_account_key=detail_account_key,
        recovery=await recovery_health(session),
        policy=paper_trading_policy(resolved_settings),
        accounts=paper_account_reads(
            accounts=accounts,
            positions=position_rows,
            ledger=ledger,
            exposure_multiple=resolved_settings.trading_copy_max_total_exposure_multiple,
        ),
        allocations=paper_allocation_reads(
            accounts=accounts,
            allocations=allocations,
            positions=position_rows,
            source_allocations=source_allocations,
            source_labels=source_labels,
            realtime_monitoring=realtime_monitoring,
        )
        if view != "overview"
        else [],
        positions=position_rows if view != "overview" else [],
        wallet_performance=paper_wallet_performance_reads(
            account_keys=detail_keys,
            allocations=allocations,
            positions=position_rows,
            source_performance_rows=source_performance_rows,
            source_allocations=source_allocations,
            source_labels=source_labels,
            monitoring_stats=monitoring_stats,
            realtime_monitoring=realtime_monitoring,
        ),
        recent_fills=paper_copy_fill_reads(recent_fills, source_labels=source_labels),
        realtime_monitoring=realtime_monitoring_read(realtime_monitoring),
        updated_at=updated_at,
        market_data_status=market_data_status(
            open_position_count=len(positions),
            priced_position_count=sum(
                1 for position in position_rows if position["mark_price"] is not None
            ),
        ),
    )


async def load_summary_allocations(
    session: AsyncSession, source_allocations: dict[str, CopySourceAllocation]
) -> list[PaperCopyAllocation]:
    open_sources = open_copy_source_select().subquery("summary_open_copy_sources")
    open_position_sources = select(open_sources.c.source_wallet).distinct()
    allocations_result = await session.execute(
        select(PaperCopyAllocation)
        .join(PaperTradingAccount, PaperTradingAccount.key == PaperCopyAllocation.account_key)
        .where(PaperTradingAccount.archived_at.is_(None))
        .where(
            PaperCopyAllocation.active.is_(True)
            | PaperCopyAllocation.source_wallet.in_(open_position_sources)
            | PaperCopyAllocation.source_wallet.in_(list(source_allocations.keys()))
        )
        .order_by(
            PaperCopyAllocation.active.desc(),
            PaperCopyAllocation.account_key.asc(),
            PaperCopyAllocation.rank.asc(),
        )
    )
    return list(allocations_result.scalars().all())


async def get_paper_account_performance(
    session: AsyncSession,
    *,
    account_key: str,
    settings: Settings,
    closed_trade_limit: int = 200,
) -> PaperAccountPerformanceResponse:
    """Equity curve, drawdown, and round trip statistics of one account since its reset."""

    account = await session.get(PaperTradingAccount, account_key)
    if account is None or account.archived_at is not None:
        raise PaperAccountPerformanceNotFoundError("Paper account was not found.")
    round_trips = await load_paper_round_trips(
        session,
        account_key=account.key,
        since=paper_stats_since(account),
    )
    source_labels = await load_paper_source_labels(
        session,
        source_wallets=[trade.source_wallet for trade in round_trips[:closed_trade_limit]],
    )
    return PaperAccountPerformanceResponse.model_validate(
        await build_paper_account_performance(
            session,
            account=account,
            settings=settings,
            round_trips=round_trips,
            source_labels=source_labels,
            closed_trade_limit=closed_trade_limit,
        )
    )


async def load_open_position_market_prices(
    *,
    client: HyperliquidClient,
    positions: list[PaperPosition],
    price_cache: MarketPriceCache | None = None,
    max_age_seconds: float = 2.0,
) -> dict[str, Decimal]:
    cache = price_cache.risk_quotes if price_cache else QuoteCache()
    quotes = await cache.fetch(client, {p.coin for p in positions}, max_age_seconds)
    return fresh_marks(quotes, max_age_seconds)


@dataclass(frozen=True)
class PaperMarketClose:
    """Why paper closes a position at market itself, and how the close is recorded."""

    fill_id_prefix: str
    price_source: str
    reason: str
    experiment_rule: str | None = None


DASHBOARD_MARKET_CLOSE = PaperMarketClose(
    fill_id_prefix=MANUAL_CLOSE_FILL_ID_PREFIX,
    price_source="manual_live_mid",
    reason="dashboard_manual_close",
)
TIME_LIMIT_MARKET_CLOSE = PaperMarketClose(
    fill_id_prefix=TIME_LIMIT_CLOSE_FILL_ID_PREFIX,
    price_source="time_limit_live_mid",
    reason="retained_source_time_limit",
    experiment_rule=RETAINED_SOURCE_MAX_HOLD_HOURS,
)


@info_priority("exit")
async def close_paper_position_manually(
    session: AsyncSession,
    *,
    position_id: UUID,
    settings: Settings | None = None,
    client: HyperliquidClient | None = None,
    mark_price: Decimal | None = None,
    close: PaperMarketClose = DASHBOARD_MARKET_CLOSE,
    expected_retained_at: datetime | None = None,
) -> CopyBatchResult:
    """Close one paper position at market. A positive `mark_price` skips the price fetch.

    Commits the snapshot before pricing. Call without pending changes.
    """

    resolved_settings = settings or get_settings()
    if client is None:
        async with HyperliquidClient(resolved_settings) as hyperliquid_client:
            return await close_paper_position_manually(
                session,
                position_id=position_id,
                settings=resolved_settings,
                client=hyperliquid_client,
                mark_price=mark_price,
                close=close,
                expected_retained_at=expected_retained_at,
            )

    snapshot = (
        await session.execute(
            select(
                PaperPosition.coin, PaperPosition.account_key, PaperPosition.source_wallet
            ).where(PaperPosition.id == position_id)
        )
    ).one_or_none()
    if snapshot is None:
        raise PaperPositionNotFoundError("Paper position was not found or is already closed.")
    await session.commit()
    coin = snapshot.coin
    if mark_price is None or not mark_price.is_finite() or mark_price <= ZERO:
        mark_price = (await load_mid_prices(client=client, coins=[coin])).get(coin)
    fee_terms = await MARKET_FEE_SCHEDULE.terms_for(client, [coin])
    for attempt in range(2):
        books = await load_paper_order_books(client, coins={coin}, settings=resolved_settings)
        book = books.get(coin)
        await lock_paper_source_mutation(session, source_wallet=snapshot.source_wallet)
        account = await lock_paper_account(session, account_key=snapshot.account_key)
        if account is None:
            raise PaperPositionCloseUnavailableError("Paper account is unavailable.")
        position = await session.scalar(
            select(PaperPosition)
            .where(PaperPosition.id == position_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if position is None:
            raise PaperPositionNotFoundError("Paper position was not found or is already closed.")
        if attempt or not book or current_book(book, resolved_settings, datetime.now(UTC)):
            break
        await session.commit()

    assert account is not None and position is not None
    if close == TIME_LIMIT_MARKET_CLOSE:
        # Pricing releases locks. A new eligibility epoch cancels the old deadline.
        if expected_retained_at is None or position.source_retained_at != expected_retained_at:
            return CopyBatchResult(pending_closes=1)
        source = (
            await session.execute(
                select(WatchedWallet.copy_eligibility_started_at)
                .where(WatchedWallet.address == position.source_wallet.lower())
                .with_for_update(read=True, skip_locked=True)
            )
        ).one_or_none()
        if source is None:
            return CopyBatchResult(pending_closes=1)
        if source.copy_eligibility_started_at is not None:
            position.source_retained_at = None
            return CopyBatchResult(pending_closes=1)
    if close == DASHBOARD_MARKET_CLOSE and account.exit_only_reason != HARD_STOP_RULE:
        position.manual_close_requested_at = position.manual_close_requested_at or datetime.now(UTC)
        position.updated_at = datetime.now(UTC)
    allocation = await load_paper_allocation_for_position(session, position=position)
    return await execute_paper_market_close(
        session,
        account=account,
        allocation=allocation,
        position=position,
        mark_price=mark_price,
        source_perp_equity=ZERO,
        settings=resolved_settings,
        fee_terms=fee_terms,
        close=close,
        order_book=book,
    )


@info_priority("exit")
async def close_paper_source_positions_manually(
    session: AsyncSession,
    *,
    source_wallet: str,
    settings: Settings | None = None,
    client: HyperliquidClient | None = None,
) -> CopyBatchResult:
    try:
        normalized_source = normalize_wallet_address(source_wallet)
    except ValueError as exc:
        raise PaperPositionCloseError("Invalid source wallet address.") from exc

    resolved_settings = settings or get_settings()
    if client is None:
        async with HyperliquidClient(resolved_settings) as hyperliquid_client:
            return await close_paper_source_positions_manually(
                session,
                source_wallet=normalized_source,
                settings=resolved_settings,
                client=hyperliquid_client,
            )

    result = await session.execute(
        select(PaperPosition.id)
        .where(PaperPosition.source_wallet == normalized_source)
        .order_by(PaperPosition.account_key.asc(), PaperPosition.coin.asc())
    )
    position_ids = list(result.scalars().all())
    if not position_ids:
        raise PaperPositionNotFoundError("No open paper positions found for this source wallet.")

    total = CopyBatchResult()
    for position_id in position_ids:
        try:
            close_result = await close_paper_position_manually(
                session,
                position_id=position_id,
                settings=resolved_settings,
                client=client,
            )
            await session.commit()
        except PaperPositionNotFoundError:
            await session.rollback()
            continue
        total = combine_batch_results(total, close_result)
    return total


@info_priority("exit")
async def close_paper_account_positions_manually(
    session: AsyncSession,
    *,
    account_key: str,
    settings: Settings | None = None,
    client: HyperliquidClient | None = None,
) -> PaperAccountCloseResult:
    """Close every open position of a paper account, committing each close on its own.

    One transaction per position keeps the lock order of the copy engine (source
    lock, then account): holding the account lock while taking the next source's
    lock deadlocks with a copy of that source. A position that cannot be closed,
    for example without a price, no longer rolls back the others; it is reported
    in `failures`. A position that is already gone was closed by someone else and
    is skipped. Commits the session, so call it without pending changes.
    """

    resolved_settings = settings or get_settings()
    if client is None:
        async with HyperliquidClient(resolved_settings) as hyperliquid_client:
            return await close_paper_account_positions_manually(
                session,
                account_key=account_key,
                settings=resolved_settings,
                client=hyperliquid_client,
            )

    rows = await session.execute(
        select(PaperPosition.id, PaperPosition.coin)
        .where(PaperPosition.account_key == account_key)
        .order_by(PaperPosition.source_wallet.asc(), PaperPosition.coin.asc())
    )
    targets: list[tuple[UUID, str]] = [(row.id, row.coin) for row in rows]
    await session.commit()
    if not targets:
        return PaperAccountCloseResult(requested=0, closed=CopyBatchResult(), failures=())

    # One price snapshot for every coin; a coin missing from it is fetched again per position.
    market_prices = await load_mid_prices(client=client, coins=(coin for _, coin in targets))
    total = CopyBatchResult()
    failures: list[PaperCloseFailure] = []
    for position_id, coin in targets:
        try:
            close_result = await close_paper_position_manually(
                session,
                position_id=position_id,
                settings=resolved_settings,
                client=client,
                mark_price=market_prices.get(coin),
            )
            await session.commit()
        except PaperPositionNotFoundError:
            await session.rollback()
            continue
        except PaperPositionCloseError as exc:
            await session.rollback()
            failures.append(PaperCloseFailure(coin=coin, detail=exc.detail))
            continue
        if close_result.pending_closes:
            detail = (
                "Execution price is unavailable."
                if "execution_price_unavailable" in close_result.skip_reasons
                else "Insufficient executable depth. Close pending."
            )
            failures.append(PaperCloseFailure(coin=coin, detail=detail))
        total = combine_batch_results(total, close_result)
    return PaperAccountCloseResult(
        requested=len(targets),
        closed=total,
        failures=tuple(failures),
    )


def paper_close_failures_detail(result: PaperAccountCloseResult) -> str:
    failed = ", ".join(f"{failure.coin} ({failure.detail})" for failure in result.failures)
    return (
        f"Closed {result.requested - len(result.failures)} of {result.requested} positions. "
        f"Could not close: {failed}"
    )


async def run_paper_hard_stops(
    sessionmaker: Any,
    *,
    client: HyperliquidClient,
    settings: Settings,
    now: datetime | None = None,
) -> int:
    """Close every position of paper accounts past the hard stop and stop them.

    Mirrors the live hard stop on the paper equity snapshots. A close that
    fails, for example without a price, is retried on the next pass because
    the account still holds positions. Returns the number of accounts acted on.
    """

    resolved_now = now or datetime.now(UTC)
    breached: list[str] = []
    detect = (
        settings.live_trading_hard_stop_drawdown_pct > ZERO
        and settings.paper_copy_loss_limits_enabled
    )
    async with sessionmaker() as session:
        candidates = select(PaperPosition.account_key).distinct()
        if not detect:
            candidates = candidates.join(
                PaperTradingAccount, PaperTradingAccount.key == PaperPosition.account_key
            ).where(PaperTradingAccount.exit_only_reason == HARD_STOP_RULE)
        account_keys = sorted((await session.scalars(candidates)).all())
        for account_key in account_keys:
            account = await lock_paper_account(session, account_key=account_key)
            if account is None:
                continue
            if account.exit_only_reason != HARD_STOP_RULE:
                if not detect or account.last_marked_at is not None or account.valuation_issue:
                    continue
                loss_state = await paper_account_loss_state(
                    session,
                    account_key=account.key,
                    now=resolved_now,
                    peak_equity_usd=account.peak_equity_usd,
                    windows=loss_limit_windows(account),
                )
                if not hard_stop_breached(loss_state, settings=settings) or loss_state is None:
                    continue
                trip_paper_account_exit_only(
                    session,
                    account,
                    rule=HARD_STOP_RULE,
                    observed=loss_state.drawdown_pct,
                    limit=settings.live_trading_hard_stop_drawdown_pct,
                    now=resolved_now,
                )
                logger.warning(
                    "paper hard stop reached account=%s drawdown=%s",
                    account.key,
                    loss_state.drawdown_pct,
                )
            if account.enabled:
                account.enabled = False
                await sync_paper_trading_account_mirrors(
                    session,
                    accounts=[account],
                    network=settings.hyperliquid_network,
                )
            breached.append(account.key)
        await session.commit()

    for account_key in breached:
        async with sessionmaker() as session:
            close_result = await close_paper_account_positions_manually(
                session,
                account_key=account_key,
                settings=settings,
                client=client,
            )
            if close_result.failures:
                logger.warning(
                    "paper hard stop close deferred account=%s error=%s",
                    account_key,
                    paper_close_failures_detail(close_result),
                )
    return len(breached)


async def run_paper_retained_source_time_limits(
    sessionmaker: Any,
    *,
    client: HyperliquidClient,
    settings: Settings,
    now: datetime | None = None,
) -> int:
    """Close experiment copies whose source stayed reduce only past the account's limit.

    Only experiment accounts with ``retained_source_max_hold_hours`` take part. A
    source is reduce only while it is not an active copy source; the first pass
    that sees it so marks the copy, and a source that turns active again clears
    the mark. Marking locks the account before its positions, like the copy
    engine, and each close runs in a transaction of its own. A close that fails,
    for example without a price, is retried on the next pass. Returns the number
    of positions closed.
    """

    if not settings.paper_trading_enabled or not settings.paper_copy_enabled:
        return 0
    resolved_now = now or datetime.now(UTC)
    due: list[tuple[UUID, str, datetime]] = []
    async with sessionmaker() as session:
        experiment_accounts = await session.scalars(
            select(PaperTradingAccount).where(PaperTradingAccount.experiment_rules.is_not(None))
        )
        limits: dict[str, timedelta] = {}
        for account in experiment_accounts:
            rules = account_experiment_rules(account)
            if rules is not None and rules.retained_source_max_hold is not None:
                limits[account.key] = rules.retained_source_max_hold
        if not limits:
            await session.commit()
            return 0

        active_sources = {
            str(address).lower()
            for address in await session.scalars(
                select(WatchedWallet.address).where(
                    WatchedWallet.copy_eligibility_started_at.is_not(None)
                )
            )
        }
        rows = await session.execute(
            select(
                PaperPosition.id,
                PaperPosition.account_key,
                PaperPosition.source_wallet,
                PaperPosition.coin,
                PaperPosition.source_retained_at,
            ).where(PaperPosition.account_key.in_(sorted(limits)))
        )
        marks: dict[str, list[UUID]] = {}
        clears: dict[str, list[UUID]] = {}
        for row in rows:
            retained = row.source_wallet.lower() not in active_sources
            if retained and row.source_retained_at is None:
                marks.setdefault(row.account_key, []).append(row.id)
            elif not retained and row.source_retained_at is not None:
                clears.setdefault(row.account_key, []).append(row.id)
            elif retained and resolved_now - row.source_retained_at >= limits[row.account_key]:
                due.append((row.id, row.coin, row.source_retained_at))
        await session.commit()

        for account_key in sorted(marks.keys() | clears.keys()):
            await session.execute(
                select(PaperTradingAccount.key)
                .where(PaperTradingAccount.key == account_key)
                .with_for_update()
            )
            if marks.get(account_key):
                inactive = (
                    select(WatchedWallet.address)
                    .where(
                        WatchedWallet.address == PaperPosition.source_wallet,
                        WatchedWallet.copy_eligibility_started_at.is_(None),
                    )
                    .with_for_update(read=True, skip_locked=True)
                )
                await session.execute(
                    update(PaperPosition)
                    .where(
                        PaperPosition.id.in_(marks[account_key]),
                        PaperPosition.source_retained_at.is_(None),
                        inactive.exists(),
                    )
                    .values(source_retained_at=resolved_now)
                )
            if clears.get(account_key):
                await session.execute(
                    update(PaperPosition)
                    .where(PaperPosition.id.in_(clears[account_key]))
                    .values(source_retained_at=None)
                )
            await session.commit()

    closed = 0
    for position_id, coin, retained_at in due:
        async with sessionmaker() as session:
            try:
                outcome = await close_paper_position_manually(
                    session,
                    position_id=position_id,
                    settings=settings,
                    client=client,
                    close=TIME_LIMIT_MARKET_CLOSE,
                    expected_retained_at=retained_at,
                )
                await session.commit()
            except PaperPositionNotFoundError:
                # The source or another close got there first.
                await session.rollback()
                continue
            except PaperPositionCloseError as exc:
                await session.rollback()
                logger.warning(
                    "paper time limit close deferred position=%s coin=%s error=%s",
                    position_id,
                    coin,
                    exc.detail,
                )
                continue
        closed += int(not outcome.pending_closes)
    if closed:
        logger.info("paper time limit closed positions=%s", closed)
    return closed


async def load_paper_allocation_for_position(
    session: AsyncSession,
    *,
    position: PaperPosition,
) -> CopySourceAllocation:
    allocation = await session.scalar(
        select(PaperCopyAllocation).where(
            PaperCopyAllocation.account_key == position.account_key,
            PaperCopyAllocation.source_wallet == position.source_wallet,
        )
    )
    if allocation is None:
        source_label = await load_paper_source_label(session, position.source_wallet)
        return CopySourceAllocation(
            source_wallet=position.source_wallet,
            source_label=source_label,
            rank=0,
            pool_rank=None,
            score=None,
            allocation_pct=ZERO,
            active=False,
            has_realtime_slot=False,
            status_reason="allocation_missing",
        )
    return CopySourceAllocation(
        source_wallet=allocation.source_wallet,
        source_label=await load_paper_source_label(session, allocation.source_wallet),
        rank=allocation.rank,
        pool_rank=allocation.rank,
        score=allocation.score,
        allocation_pct=allocation.allocation_pct,
        active=allocation.active,
        has_realtime_slot=allocation.active,
        status_reason="copy_candidate" if allocation.active else "existing_exposure_only",
    )


def manual_close_fill_payload(
    *,
    source_fill_id: str,
    position: PaperPosition,
    price: Decimal,
    timestamp_ms: int,
    close: PaperMarketClose = DASHBOARD_MARKET_CLOSE,
) -> dict[str, Any]:
    direction = "Close Long" if position.side == "long" else "Close Short"
    return {
        "externalFillId": source_fill_id,
        "coin": position.coin,
        "side": position.side,
        "price": str(price),
        "size": str(position.size),
        "notionalUsd": str(position.size * price),
        "feeUsd": "0",
        "pnlUsd": None,
        "timestampMs": timestamp_ms,
        "sourceTimestampMs": None,
        "ingestLatencyMs": None,
        "rawJson": {
            "dir": direction,
            "manual": close == DASHBOARD_MARKET_CLOSE,
            "reason": close.reason,
        },
    }


def paper_position_read(
    position: PaperPosition,
    *,
    mark_price: Decimal | None,
    price_updated_at: datetime | None,
    source_label: str | None,
    fill_counts: tuple[int, int] = (0, 0),
) -> dict[str, Any]:
    current_notional = (
        abs(position.size) * mark_price if mark_price is not None and mark_price > ZERO else None
    )
    unrealized_pnl = paper_unrealized_pnl(position=position, mark_price=mark_price)
    return {
        "id": position.id,
        "account_key": position.account_key,
        "source_wallet": position.source_wallet,
        "source_label": source_label,
        "coin": position.coin,
        "side": position.side,
        "size": position.size,
        "entry_price": position.entry_price,
        "notional_usd": position.notional_usd,
        "leverage": position.leverage,
        "margin_usd": position.margin_usd,
        "margin_mode": position.margin_mode,
        "funding_usd": position.funding_usd,
        "realized_pnl_usd": position.realized_pnl_usd,
        "mark_price": mark_price,
        "current_notional_usd": current_notional,
        "unrealized_pnl_usd": unrealized_pnl,
        "unrealized_pnl_pct": (
            unrealized_pnl / position.margin_usd
            if unrealized_pnl is not None and position.margin_usd > ZERO
            else None
        ),
        "price_updated_at": price_updated_at,
        "fee_usd": position.fee_usd,
        "add_fill_count": fill_counts[0],
        "close_fill_count": fill_counts[1],
        "joined_preexisting": position.joined_preexisting is True,
        "source_retained_at": position.source_retained_at,
        "manual_close_requested_at": position.manual_close_requested_at,
        "opened_at": position.opened_at,
        "entry_execution_delay_ms": duration_between_ms(
            position.opened_at, position.simulated_open_at
        ),
        "created_at": position.created_at,
        "updated_at": position.updated_at,
    }


async def load_paper_position_fill_counts(
    session: AsyncSession,
    *,
    positions: list[PaperPosition],
) -> dict[UUID, tuple[int, int]]:
    if not positions:
        return {}
    position_ids = [position.id for position in positions]
    result = await session.execute(
        select(
            PaperPosition.id,
            func.count(PaperCopyFill.id)
            .filter(PaperCopyFill.action.in_(POSITION_ADD_FILL_ACTIONS))
            .label("add_fill_count"),
            func.count(PaperCopyFill.id)
            .filter(PaperCopyFill.action.in_(POSITION_CLOSE_FILL_ACTIONS))
            .label("close_fill_count"),
        )
        .outerjoin(
            PaperCopyFill,
            and_(
                PaperCopyFill.account_key == PaperPosition.account_key,
                PaperCopyFill.source_wallet == PaperPosition.source_wallet,
                PaperCopyFill.coin == PaperPosition.coin,
                PaperCopyFill.side == PaperPosition.side,
                PaperCopyFill.filled_at >= PaperPosition.opened_at,
            ),
        )
        .where(PaperPosition.id.in_(position_ids))
        .group_by(PaperPosition.id)
    )
    return {
        row.id: (int(row.add_fill_count or 0), int(row.close_fill_count or 0))
        for row in result.all()
    }


def paper_unrealized_pnl(
    *,
    position: PaperPosition,
    mark_price: Decimal | None,
) -> Decimal | None:
    if mark_price is None or mark_price <= ZERO or position.size <= ZERO:
        return None
    if position.side == "long":
        return (mark_price - position.entry_price) * position.size
    return (position.entry_price - mark_price) * position.size


def paper_account_reads(
    *,
    ledger: Mapping[str, Decimal | None] | None = None,
    exposure_multiple: Decimal | None = None,
    accounts: list[PaperTradingAccount],
    positions: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    positions_by_account: dict[str, list[dict[str, Any]]] = {}
    for position in positions:
        positions_by_account.setdefault(str(position["account_key"]), []).append(position)

    rows: list[dict[str, Any]] = []
    for account in accounts:
        account_positions = positions_by_account.get(account.key, [])
        unrealized_pnl = sum_decimal(
            position["unrealized_pnl_usd"] for position in account_positions
        )
        projected = (ledger or {}).get(account.key)
        priced = all(item.get("mark_price") is not None for item in account_positions)
        equity = account.cash_balance_usd + unrealized_pnl if priced else None
        gross = (
            sum_decimal(p["current_notional_usd"] for p in account_positions) if priced else None
        )
        margin = sum_decimal(p["margin_usd"] for p in account_positions)
        total_pnl = equity - account.starting_balance_usd if equity is not None else None
        rows.append(
            {
                "key": account.key,
                "label": account.label,
                "starting_balance_usd": account.starting_balance_usd,
                "cash_balance_usd": account.cash_balance_usd,
                "ledger_cash_usd": projected,
                "ledger_equity_usd": projected + unrealized_pnl
                if projected is not None and priced
                else None,
                "valuation_issue": getattr(account, "valuation_issue", None),
                "valuation_issue_since": getattr(account, "valuation_issue_since", None),
                "last_marked_at": getattr(account, "last_marked_at", None),
                "ledger_blocked_at": account.ledger_blocked_at,
                "balance_epoch": account.balance_epoch or 1,
                "equity_usd": equity,
                "valuation_basis": "marked",
                "pending_close_count": sum(
                    bool(p.get("manual_close_requested_at")) for p in account_positions
                ),
                "margin_usage_pct": margin / equity if equity and equity > ZERO else None,
                "notional_headroom_usd": max(ZERO, equity * exposure_multiple - gross)
                if equity is not None and gross is not None and exposure_multiple
                else None,
                "realized_pnl_usd": account.realized_pnl_usd,
                "unrealized_pnl_usd": unrealized_pnl if priced else None,
                "total_pnl_usd": total_pnl if priced else None,
                "total_pnl_pct": (
                    total_pnl / account.starting_balance_usd
                    if total_pnl is not None and account.starting_balance_usd > ZERO
                    else None
                ),
                "open_position_count": len(account_positions),
                "open_notional_usd": sum_decimal(
                    position["current_notional_usd"] or position["notional_usd"]
                    for position in account_positions
                ),
                "open_margin_usd": sum_decimal(
                    position["margin_usd"] for position in account_positions
                ),
                "fee_usd": account.fee_usd,
                "funding_usd": account.funding_usd,
                "enabled": account.enabled,
                "exit_only_at": account.exit_only_at,
                "exit_only_reason": account.exit_only_reason,
                "app_version": account.app_version,
                "policy_fingerprint": account.policy_fingerprint,
                "policy_started_at": account.policy_started_at,
                "experiment": paper_experiment_read(account_experiment_rules(account)),
                "created_at": account.created_at,
                "updated_at": account.updated_at,
            }
        )
    return rows


def paper_experiment_read(rules: PaperExperimentRules | None) -> dict[str, Any] | None:
    if rules is None:
        return None
    return {
        JOIN_PREEXISTING_ON_ADD: rules.join_preexisting_on_add,
        **({SHARE_CROSS_MARKET: True} if rules.share_cross_market else {}),
        **({WAIT_FOR_MINIMUM: True} if rules.wait_for_minimum else {}),
        RETAINED_SOURCE_MAX_HOLD_HOURS: rules.retained_source_max_hold_hours,
        MIN_SOURCE_HOLD_HOURS: rules.min_source_hold_hours,
    }


def paper_allocation_reads(
    *,
    accounts: list[PaperTradingAccount],
    allocations: list[PaperCopyAllocation],
    positions: list[dict[str, Any]],
    source_allocations: dict[str, CopySourceAllocation],
    source_labels: dict[str, str],
    realtime_monitoring: RealtimeSubscriptionSnapshot,
) -> list[dict[str, Any]]:
    values: dict[str, Decimal | None] = {a.key: a.cash_balance_usd for a in accounts}
    pending = set()
    for pos in positions:
        key_id = str(pos["account_key"])
        base = values.get(key_id)
        pnl = pos.get("unrealized_pnl_usd")
        values[key_id] = (
            base + decimal_or_zero(pnl) if base is not None and pnl is not None else None
        )
        if pos.get("manual_close_requested_at"):
            pending.add((key_id, str(pos["source_wallet"]).lower()))
    account_enabled_by_key = {
        a.key: bool(
            a.enabled and not a.exit_only_at and not a.ledger_blocked_at and not a.valuation_issue
        )
        for a in accounts
    }
    open_margin_by_allocation: dict[tuple[str, str], Decimal] = {}
    open_position_count_by_source: dict[str, int] = {}
    for position in positions:
        key = (
            str(position["account_key"]),
            str(position["source_wallet"]).lower(),
        )
        open_margin_by_allocation[key] = open_margin_by_allocation.get(key, ZERO) + decimal_or_zero(
            position["margin_usd"]
        )
        source = str(position["source_wallet"]).lower()
        open_position_count_by_source[source] = open_position_count_by_source.get(source, 0) + 1

    rows: list[dict[str, Any]] = []
    for allocation in allocations:
        source_wallet = allocation.source_wallet.lower()
        key = (allocation.account_key, source_wallet)
        open_margin = open_margin_by_allocation.get(key, ZERO)
        source_allocation = source_allocations.get(source_wallet)
        has_realtime_slot = (
            source_allocation.has_realtime_slot
            if source_allocation is not None
            else allocation.active
        )
        pool_rank = (
            source_allocation.pool_rank if source_allocation is not None else allocation.rank
        )
        source_status_reason = (
            source_allocation.status_reason if source_allocation is not None else "copy_candidate"
        )
        open_position_count = open_position_count_by_source.get(source_wallet, 0)
        account_enabled = account_enabled_by_key.get(allocation.account_key)
        source_can_open_new_positions = (
            source_allocation.active if source_allocation is not None else allocation.active
        )
        equity = values.get(allocation.account_key)
        amount = max(equity, ZERO) * allocation.allocation_pct if equity is not None else None
        can_open_new_positions = bool(
            account_enabled
            and source_can_open_new_positions
            and key not in pending
            and amount
            and amount > 0
        )
        monitor_status = paper_monitor_status(
            source_wallet=source_wallet,
            has_realtime_slot=has_realtime_slot,
            realtime_monitoring=realtime_monitoring,
        )
        source_status = paper_source_status(
            has_realtime_slot=has_realtime_slot or monitor_status == "monitored",
            can_open_new_positions=can_open_new_positions,
            open_position_count=open_position_count,
        )
        is_realtime_monitored = source_wallet in realtime_monitoring.monitored_wallets
        remaining = max(amount - open_margin, ZERO) if amount is not None else None
        rows.append(
            {
                "id": allocation.id,
                "account_key": allocation.account_key,
                "source_wallet": allocation.source_wallet,
                "source_label": source_labels.get(source_wallet),
                "rank": allocation.rank,
                "pool_rank": pool_rank,
                "score": allocation.score,
                "allocation_pct": allocation.allocation_pct,
                "allocation_usd": amount,
                "open_margin_usd": open_margin,
                "remaining_allocation_usd": remaining,
                "pocket_used_pct": (open_margin / amount if amount and amount > ZERO else None),
                "max_total_allocation_pct": allocation.max_total_allocation_pct,
                "active": allocation.active,
                "has_realtime_slot": has_realtime_slot,
                "is_realtime_monitored": is_realtime_monitored,
                "can_open_new_positions": can_open_new_positions,
                "monitor_status": monitor_status,
                "source_status": source_status,
                "source_status_reason": paper_allocation_status_reason(
                    source_status=source_status,
                    source_status_reason=source_status_reason,
                    source_allocation=source_allocation,
                    can_open_new_positions=can_open_new_positions,
                    account_enabled=account_enabled,
                ),
                "updated_at": allocation.updated_at,
            }
        )
    return rows


def paper_source_allocations_from_copy_rows(
    *,
    allocations: list[PaperCopyAllocation],
    source_labels: dict[str, str],
) -> dict[str, CopySourceAllocation]:
    rows: dict[str, CopySourceAllocation] = {}
    for allocation in sorted(allocations, key=lambda row: (row.rank, row.account_key)):
        source_wallet = allocation.source_wallet.lower()
        existing = rows.get(source_wallet)
        if existing is not None and (existing.active or not allocation.active):
            continue
        rows[source_wallet] = CopySourceAllocation(
            source_wallet=source_wallet,
            source_label=source_labels.get(source_wallet),
            rank=allocation.rank,
            pool_rank=allocation.rank,
            score=allocation.score,
            allocation_pct=allocation.allocation_pct,
            active=allocation.active,
            has_realtime_slot=allocation.active,
            status_reason="copy_candidate" if allocation.active else "existing_exposure_only",
        )
    return rows


def paper_source_status(
    *,
    has_realtime_slot: bool,
    can_open_new_positions: bool,
    open_position_count: int,
) -> str:
    if not has_realtime_slot:
        return "retained" if open_position_count > 0 else "waiting_for_slot"
    if open_position_count > 0 and can_open_new_positions:
        return "trading"
    if open_position_count > 0:
        return "retained"
    return "waiting_for_trades" if can_open_new_positions else "retained"


def paper_monitor_status(
    *,
    source_wallet: str,
    has_realtime_slot: bool,
    realtime_monitoring: RealtimeSubscriptionSnapshot,
) -> str:
    normalized_source = source_wallet.lower()
    if normalized_source in realtime_monitoring.monitored_wallets:
        return "monitored"
    if normalized_source in realtime_monitoring.exit_watched_wallets:
        # No realtime slot, but the exit watcher polls the source's positions.
        return "exit_watch"
    if not has_realtime_slot:
        return "waiting"
    if normalized_source in realtime_monitoring.desired_wallets:
        return "connecting"
    return "offline"


def realtime_monitoring_read(
    realtime_monitoring: RealtimeSubscriptionSnapshot,
) -> dict[str, Any]:
    return {
        "status": realtime_monitoring.status,
        "desired_wallets": list(realtime_monitoring.desired_wallets),
        "monitored_wallets": sorted(realtime_monitoring.monitored_wallets),
        "exit_watched_wallets": sorted(realtime_monitoring.exit_watched_wallets),
        "worker_role": realtime_monitoring.worker_role,
        "worker_instance_id": realtime_monitoring.worker_instance_id,
        "updated_at": realtime_monitoring.updated_at,
    }


def paper_allocation_status_reason(
    *,
    source_status: str,
    source_status_reason: str,
    source_allocation: CopySourceAllocation | None,
    can_open_new_positions: bool,
    account_enabled: bool | None,
) -> str:
    if source_status in {"trading", "waiting_for_trades"}:
        return "active_copy_source"
    if source_status == "retained":
        if (
            source_allocation is not None
            and source_allocation.active
            and not can_open_new_positions
        ):
            return "paper_account_disabled" if account_enabled is False else "allocation_inactive"
        if source_status_reason == "copy_candidate":
            return "existing_exposure_only"
    return source_status_reason


def paper_wallet_performance_reads(
    *,
    account_keys: Sequence[str],
    allocations: list[PaperCopyAllocation],
    positions: list[dict[str, Any]],
    source_performance_rows: Sequence[Mapping[str, Any]],
    source_allocations: dict[str, CopySourceAllocation],
    source_labels: dict[str, str],
    monitoring_stats: dict[str, WalletMonitoringSummary],
    realtime_monitoring: RealtimeSubscriptionSnapshot,
) -> list[dict[str, Any]]:
    """One row per paper account and source, with PnL since the account's last reset.

    Net realized PnL is gross realized PnL minus fees plus funding, so the rows of
    an account add up to its net realized PnL. The realtime feed and its follow
    time are shared by every paper account.
    """

    allocations_by_key: dict[tuple[str, str], list[PaperCopyAllocation]] = {}
    for allocation in allocations:
        allocations_by_key.setdefault(
            (allocation.account_key, allocation.source_wallet.lower()), []
        ).append(allocation)
    positions_by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for position in positions:
        positions_by_key.setdefault(
            (str(position["account_key"]), str(position["source_wallet"]).lower()), []
        ).append(position)
    performance_by_key = {
        (str(row["account_key"]), str(row["source_wallet"]).lower()): row
        for row in source_performance_rows
        if row["source_wallet"]
    }

    rows: list[dict[str, Any]] = []
    for account_key in account_keys:
        sources = set(monitoring_stats.keys())
        for keys in (allocations_by_key, positions_by_key, performance_by_key):
            sources.update(source for key, source in keys if key == account_key)
        for source in sources:
            key = (account_key, source)
            allocation_rows = allocations_by_key.get(key, [])
            source_positions = positions_by_key.get(key, [])
            performance = performance_by_key.get(key, {})
            source_allocation = source_allocations.get(source)
            realized_pnl = decimal_or_zero(performance.get("realized_pnl_usd"))
            fee_usd = decimal_or_zero(performance.get("fee_usd"))
            funding_usd = decimal_or_zero(performance.get("funding_usd"))
            net_realized_pnl = realized_pnl - fee_usd + funding_usd
            unrealized_pnl = sum_decimal(
                position["unrealized_pnl_usd"] for position in source_positions
            )
            total_pnl = net_realized_pnl + unrealized_pnl
            monitoring = monitoring_stats.get(source)
            monitored_seconds = monitoring.monitored_seconds if monitoring is not None else 0
            rows.append(
                {
                    "account_key": account_key,
                    "source_wallet": source,
                    "source_label": source_labels.get(source),
                    "rank": min((allocation.rank for allocation in allocation_rows), default=None),
                    "pool_rank": (
                        source_allocation.pool_rank
                        if source_allocation is not None
                        else min((allocation.rank for allocation in allocation_rows), default=None)
                    ),
                    "score": first_decimal(allocation.score for allocation in allocation_rows),
                    "allocation_pct": first_decimal(
                        allocation.allocation_pct for allocation in allocation_rows
                    ),
                    "active": any(allocation.active for allocation in allocation_rows),
                    "monitor_status": (
                        "monitored"
                        if source in realtime_monitoring.monitored_wallets
                        else "history"
                    ),
                    "open_position_count": len(source_positions),
                    "copied_fill_count": int(performance.get("copied_fill_count") or 0),
                    "skipped_fill_count": int(performance.get("skipped_fill_count") or 0),
                    "closed_trade_count": int(performance.get("closed_trade_count") or 0),
                    "realized_pnl_usd": realized_pnl,
                    "fee_usd": fee_usd,
                    "funding_usd": funding_usd,
                    "net_realized_pnl_usd": net_realized_pnl,
                    "unrealized_pnl_usd": unrealized_pnl,
                    "total_pnl_usd": total_pnl,
                    "monitored_seconds": monitored_seconds,
                    "monitored_hours": monitored_hours(monitored_seconds),
                    "net_realized_pnl_per_monitored_hour_usd": pnl_per_monitored_hour(
                        net_realized_pnl,
                        monitored_seconds,
                    ),
                    "total_pnl_per_monitored_hour_usd": pnl_per_monitored_hour(
                        total_pnl,
                        monitored_seconds,
                    ),
                    "first_monitored_at": (
                        monitoring.first_monitored_at if monitoring is not None else None
                    ),
                    "current_monitoring_started_at": (
                        monitoring.current_monitoring_started_at if monitoring is not None else None
                    ),
                    "last_monitored_at": (
                        monitoring.last_monitored_at if monitoring is not None else None
                    ),
                    "open_notional_usd": sum_decimal(
                        position["current_notional_usd"] or position["notional_usd"]
                        for position in source_positions
                    ),
                    "open_margin_usd": sum_decimal(
                        position["margin_usd"] for position in source_positions
                    ),
                    "last_fill_at": performance.get("last_fill_at"),
                }
            )
    return sorted(
        rows,
        key=lambda row: (
            row["account_key"],
            -row["total_pnl_usd"],
            -row["net_realized_pnl_usd"],
            row["pool_rank"] or 9999,
            row["source_wallet"],
        ),
    )


def monitored_hours(monitored_seconds: int) -> Decimal:
    if monitored_seconds <= 0:
        return ZERO
    return (Decimal(monitored_seconds) / Decimal("3600")).quantize(
        Decimal("0.0001"),
        rounding=ROUND_HALF_UP,
    )


def pnl_per_monitored_hour(
    pnl_usd: Decimal,
    monitored_seconds: int,
) -> Decimal | None:
    if monitored_seconds <= 0:
        return None
    return (pnl_usd * Decimal("3600") / Decimal(monitored_seconds)).quantize(
        Decimal("0.0001"),
        rounding=ROUND_HALF_UP,
    )


def paper_copy_fill_reads(
    fills: list[PaperCopyFill],
    *,
    source_labels: dict[str, str],
) -> list[dict[str, Any]]:
    return [
        {
            "id": fill.id,
            "account_key": fill.account_key,
            "source_wallet": fill.source_wallet,
            "source_label": source_labels.get(fill.source_wallet.lower()),
            "source_fill_id": fill.source_fill_id,
            "sequence_index": fill.sequence_index,
            "coin": fill.coin,
            "action": fill.action,
            "side": fill.side,
            "price": fill.price,
            "size": fill.size,
            "notional_usd": fill.notional_usd,
            "leverage": fill.leverage,
            "margin_usd": fill.margin_usd,
            "fee_usd": fill.fee_usd,
            "realized_pnl_usd": fill.realized_pnl_usd,
            "source_price": fill.source_price,
            "observed_price": paper_execution_decimal(fill, "observedPrice"),
            "execution_price": paper_execution_decimal(fill, "executionPrice"),
            "price_drift_bps": paper_execution_decimal(fill, "priceDriftBps"),
            "price_source": paper_execution_string(fill, "priceSource"),
            "max_price_drift_bps": paper_policy_decimal(fill, "maxPriceDriftBps"),
            "source_size": fill.source_size,
            "source_notional_usd": fill.source_notional_usd,
            "source_perp_equity_usd": fill.source_perp_equity_usd,
            "source_account_value_usd": fill.source_perp_equity_usd,
            "source_exposure_pct": fill.source_exposure_pct,
            "allocation_pct": fill.allocation_pct,
            "allocation_usd": fill.allocation_usd,
            "skipped_reason": fill.skipped_reason,
            "min_order_adjusted": paper_min_order_adjusted(fill),
            "original_notional_usd": paper_min_order_adjustment_decimal(
                fill,
                "originalNotionalUsd",
            ),
            "adjusted_notional_usd": paper_min_order_adjustment_decimal(
                fill,
                "adjustedNotionalUsd",
            ),
            "min_order_notional_usd": paper_min_order_adjustment_decimal(
                fill,
                "minOrderNotionalUsd",
            ),
            "experiment_rule": paper_experiment_rule(fill),
            "filled_at": fill.filled_at,
            "created_at": fill.created_at,
        }
        for fill in fills
    ]


def paper_experiment_rule(fill: PaperCopyFill) -> str | None:
    rule = paper_detail_payload(fill).get("experimentRule")
    return rule if isinstance(rule, str) and rule else None


def paper_execution_payload(fill: PaperCopyFill) -> dict[str, Any]:
    payload = fill.raw_payload
    if not isinstance(payload, dict):
        return {}
    execution = payload.get("execution")
    return execution if isinstance(execution, dict) else {}


def paper_execution_decimal(fill: PaperCopyFill, key: str) -> Decimal | None:
    return decimal_or_none(paper_execution_payload(fill).get(key))


def paper_execution_string(fill: PaperCopyFill, key: str) -> str | None:
    value = paper_execution_payload(fill).get(key)
    return str(value) if value is not None else None


def paper_policy_payload(fill: PaperCopyFill) -> dict[str, Any]:
    payload = fill.raw_payload
    if not isinstance(payload, dict):
        return {}
    policy = payload.get("policy")
    return policy if isinstance(policy, dict) else {}


def paper_policy_decimal(fill: PaperCopyFill, key: str) -> Decimal | None:
    return decimal_or_none(paper_policy_payload(fill).get(key))


def paper_detail_payload(fill: PaperCopyFill) -> dict[str, Any]:
    payload = fill.raw_payload
    if not isinstance(payload, dict):
        return {}
    paper = payload.get("paper")
    return paper if isinstance(paper, dict) else {}


def paper_min_order_adjustment_payload(fill: PaperCopyFill) -> dict[str, Any]:
    adjustment = paper_detail_payload(fill).get("minOrderAdjustment")
    return adjustment if isinstance(adjustment, dict) else {}


def paper_min_order_adjusted(fill: PaperCopyFill) -> bool:
    return bool(paper_min_order_adjustment_payload(fill))


def paper_min_order_adjustment_decimal(fill: PaperCopyFill, key: str) -> Decimal | None:
    return decimal_or_none(paper_min_order_adjustment_payload(fill).get(key))


def first_decimal(values: Any) -> Decimal | None:
    for value in values:
        parsed = decimal_or_none(value)
        if parsed is not None:
            return parsed
    return None


def market_data_status(
    *,
    open_position_count: int,
    priced_position_count: int,
) -> str:
    if open_position_count == 0:
        return "no_open_positions"
    if priced_position_count == open_position_count:
        return "live"
    if priced_position_count > 0:
        return "partial"
    return "unavailable"


type DecisionKey = tuple[str, str, int]


@dataclass(frozen=True)
class DecisionPage:
    """Snapshot under the source lock. Retry rows still need a fresh position check."""

    recorded: set[DecisionKey]
    retries: set[DecisionKey]


@dataclass
class LockedExitInputs:
    """Positions cannot be replaced during one locked, close-only source page."""

    positions: dict[tuple[str, str], PaperPosition | None] = field(default_factory=dict)
    reserved: dict[UUID, Decimal] = field(default_factory=dict)
    depth: dict[tuple[str, str], PaperBookDepth] = field(default_factory=dict)


async def load_decision_page(
    session: AsyncSession,
    source: str,
    account_keys: Collection[str],
    fills: list[dict[str, Any]],
) -> DecisionPage:
    page = DecisionPage(set(), set())
    ids = {str(fill.get("externalFillId") or "") for fill in fills}
    for batch in batched(sorted(ids), 1000, strict=False):
        rows = await session.execute(
            select(
                PaperCopyFill.account_key,
                PaperCopyFill.source_fill_id,
                PaperCopyFill.sequence_index,
                PaperCopyFill.retry_position_id,
            ).where(
                PaperCopyFill.account_key.in_(account_keys),
                PaperCopyFill.source_wallet == source,
                PaperCopyFill.source_fill_id.in_(batch),
            )
        )
        for account, external, index, retry in rows:
            key = (account, external, index)
            page.recorded.add(key)
            if retry is not None:
                page.retries.add(key)
    return page


def decided_by_all(
    account_keys: Collection[str], fill: dict[str, Any], decided: Collection[DecisionKey]
) -> bool:
    """Whether every account has a decision on each part of the fill."""
    external_id = str(fill.get("externalFillId") or "")
    indexes = [part.sequence_index for part in plan_source_fill(fill)] or [0]
    return all((key, external_id, index) in decided for key in account_keys for index in indexes)


async def undecided_fills(
    session: AsyncSession, source: str, numbered: list[tuple[int, dict[str, Any]]]
) -> list[tuple[int, dict[str, Any]]]:
    """Drop fills another path, such as recovery, decided while these waited.

    Saves their exchange requests only. The locked page still settles races.
    """
    keys = list(
        await session.scalars(
            select(PaperTradingAccount.key).where(paper_source_account_filter(source))
        )
    )
    if not keys:
        return numbered
    page = await load_decision_page(session, source, keys, [fill for _, fill in numbered])
    final = page.recorded - page.retries
    return [(turn, fill) for turn, fill in numbered if not decided_by_all(keys, fill, final)]


async def process_paper_copy_fills(
    session: AsyncSession,
    *,
    source_wallet: str,
    fills: list[dict[str, Any]],
    settings: Settings | None = None,
    client: HyperliquidClient | None = None,
    price_cache: MarketPriceCache | None = None,
    allocation_cache: CopyAllocationCache | None = None,
    source_state_cache: SourceStateCache | None = None,
    first_observed_at_by_fill_id: Mapping[str, datetime] | None = None,
    recovery_page: ReplayPage | None = None,
    retry_targets: Mapping[tuple[str, str, int], UUID] | None = None,
    fee_schedule: MarketFeeSchedule | None = None,
) -> CopyBatchResult:
    resolved_settings = settings or get_settings()
    if (
        not resolved_settings.paper_trading_enabled
        or not resolved_settings.paper_copy_enabled
        or not fills
    ):
        return CopyBatchResult()

    if client is None:
        async with HyperliquidClient(resolved_settings) as hyperliquid_client:
            return await process_paper_copy_fills(
                session,
                source_wallet=source_wallet,
                fills=fills,
                settings=resolved_settings,
                client=hyperliquid_client,
                price_cache=price_cache,
                allocation_cache=allocation_cache,
                source_state_cache=source_state_cache,
                first_observed_at_by_fill_id=first_observed_at_by_fill_id,
                recovery_page=recovery_page,
                retry_targets=retry_targets,
                fee_schedule=fee_schedule,
            )

    wallet = source_wallet.lower()
    ordered = sorted_source_fills(fills)
    width = len(ordered)
    realtime = recovery_page is None and retry_targets is None
    if width > 1 and realtime and all(is_single_entry(row) for row in ordered):
        # Size is a hint only. Each transaction rechecks eligibility under lock.
        account_count = await session.scalar(
            select(func.count(PaperTradingAccount.key)).where(paper_source_account_filter(wallet))
        )
        width = entry_page_size(account_count or 1)
    updated: set[str] = set()
    total = CopyBatchResult()
    seed = signal_id(wallet, str(ordered[0].get("externalFillId") or ""))
    # A fill keeps its turn in the account rotation when earlier ones are dropped.
    remaining = list(enumerate(ordered, start=int(seed[:8], 16) if seed else 0))
    while remaining:
        if realtime:
            remaining = await undecided_fills(session, wallet, remaining)
            if not remaining:
                await session.commit()
                break
        group, remaining = remaining[:width], remaining[width:]
        result = await process_paper_page(
            session,
            normalized_source_wallet=wallet,
            fills=[fill for _, fill in group],
            turns=[turn for turn, _ in group],
            resolved_settings=resolved_settings,
            client=client,
            price_cache=price_cache,
            allocation_cache=allocation_cache,
            source_state_cache=source_state_cache,
            first_observed_at_by_fill_id=first_observed_at_by_fill_id,
            recovery_page=recovery_page,
            retry_targets=retry_targets,
            fee_schedule=fee_schedule,
            accounts_updated=updated,
        )
        total = combine_batch_results(total, result)
    return replace(total, accounts_updated=len(updated))


# Keep a complete source signal together, even with more accounts than the budget.
ENTRY_PAGE_DECISIONS = 72


def entry_page_size(accounts: int) -> int:
    return max(1, ENTRY_PAGE_DECISIONS // max(1, accounts))


def is_single_entry(fill: dict[str, Any]) -> bool:
    parts = plan_source_fill(fill)
    return len(parts) == 1 and parts[0].action == "open"


async def process_paper_page(
    session: AsyncSession,
    *,
    normalized_source_wallet: str,
    fills: list[dict[str, Any]],
    turns: list[int],
    resolved_settings: Settings,
    client: HyperliquidClient,
    price_cache: MarketPriceCache | None,
    allocation_cache: CopyAllocationCache | None,
    source_state_cache: SourceStateCache | None,
    first_observed_at_by_fill_id: Mapping[str, datetime] | None,
    recovery_page: ReplayPage | None,
    retry_targets: Mapping[tuple[str, str, int], UUID] | None,
    fee_schedule: MarketFeeSchedule | None,
    accounts_updated: set[str],
) -> CopyBatchResult:
    batch_start = monotonic_ns()
    started_at = datetime.now(UTC)
    batch = StageClock("allocation")
    allocations = await copy_allocations(
        session,
        settings=resolved_settings,
        cache=allocation_cache,
    )
    allocation = allocations.get(normalized_source_wallet)
    if allocation is None and (recovery_page or retry_targets):
        # A deselected source can still own exits. Deny any fresh exposure.
        allocation = CopySourceAllocation(
            source_wallet=normalized_source_wallet,
            source_label=None,
            rank=0,
            pool_rank=None,
            score=None,
            allocation_pct=ZERO,
            active=False,
            has_realtime_slot=False,
            status_reason="existing_exposure_only",
        )
    if allocation is None or not await session.scalar(
        select(PaperTradingAccount.key)
        .where(paper_source_account_filter(normalized_source_wallet))
        .limit(1)
    ):
        if recovery_page:
            await acknowledge_page(session, recovery_page, 0)
        await session.commit()
        return CopyBatchResult(skipped_fills=len(fills))

    # Release allocation writes before pricing. Load mutable accounts only after pricing.
    await session.commit()
    batch.advance("parallelInputs")
    source_clock = PricingClock()
    source_account_states_task = asyncio.create_task(
        source_clock.measure(
            load_source_account_states(
                client=client,
                source_wallet=normalized_source_wallet,
                fills=fills,
                cache=source_state_cache,
            )
        )
    )
    pricing_clock = PricingClock()
    market_prices_task = asyncio.create_task(
        pricing_clock.measure(
            load_execution_market_prices(
                client=client,
                fills=fills,
                settings=resolved_settings,
                price_cache=price_cache,
            )
        )
    )
    source_account_states, market_prices = await asyncio.gather(
        source_account_states_task,
        market_prices_task,
    )
    batch.advance("fees")
    fill_coins = {str(fill.get("coin") or "") for fill in fills}
    fee_terms = await (fee_schedule or MARKET_FEE_SCHEDULE).terms_for(client, fill_coins)

    batch.advance("positionMarkets")
    # Network reads finish before the locks below, so they never hold account rows.
    # Entries size against equity and exposure at mark, so every open market needs a price.
    needs_marks = any(
        part_requires_source_equity(part) for fill in fills for part in plan_source_fill(fill)
    )
    open_coins = (
        set(await session.scalars(select(PaperPosition.coin).distinct())) if needs_marks else set()
    )
    await session.commit()
    batch.advance("quotes")
    quote_cache = price_cache.risk_quotes if price_cache else QuoteCache()
    risk_quotes = (
        await quote_cache.fetch(
            client,
            open_coins | fill_coins,
            resolved_settings.trading_copy_market_price_cache_stale_seconds,
        )
        if needs_marks
        else {}
    )
    batch.advance("booksAndLocks")
    entry_only = needs_marks and all(is_single_entry(row) for row in fills)
    accounts, order_books = await lock_source_with_books(
        session,
        client=client,
        source_wallet=normalized_source_wallet,
        coins=fill_coins,
        settings=resolved_settings,
        risk_quotes=risk_quotes,
        quote_cache=quote_cache,
        entry_only=entry_only,
    )
    batch.advance("prepareAccounts")
    first_observed_at = await load_paper_first_observations(
        session,
        source_wallet=normalized_source_wallet,
        fills=fills,
        overrides=first_observed_at_by_fill_id,
    )
    if not accounts:
        if recovery_page:
            await acknowledge_page(session, recovery_page, 0)
        # End the transaction: the source lock must not outlive this source.
        await session.commit()
        return CopyBatchResult(skipped_fills=len(fills))
    observed_at = datetime.now(UTC)
    if (
        risk_quotes
        and observed_at.minute == 59
        and observed_at.second >= 60 - OBSERVATION_WINDOW.total_seconds()
    ):
        await store_quotes(
            session,
            risk_quotes,
            resolved_settings.trading_copy_market_price_cache_stale_seconds,
            observed_at,
        )
    await reconcile_paper_cash(session, accounts)
    source_selected_at = await session.scalar(
        select(WatchedWallet.copy_eligibility_started_at).where(
            WatchedWallet.address == normalized_source_wallet
        )
    )
    # A cached selection can have ended during pricing. Keep its exits eligible.
    if source_selected_at is None and allocation.active:
        allocation = replace(allocation, active=False)

    processed = 0
    skipped = 0
    pending_closes = 0
    realized_pnl = ZERO
    fee_usd = ZERO

    duplicates = 0
    changed = await superseded_inputs(session, recovery_page) if recovery_page else set()
    account_keys = [account.key for account in accounts]
    page = await load_decision_page(session, normalized_source_wallet, account_keys, fills)
    burst = len(fills) > 1 and recovery_page is None and retry_targets is None and not page.retries
    entry_inputs = {a.key: LockedEntryInputs() for a in accounts} if burst and entry_only else {}
    exit_inputs = (
        LockedExitInputs()
        if burst and not needs_marks and all(len(plan_source_fill(row)) == 1 for row in fills)
        else None
    )
    grouped = bool(entry_inputs or exit_inputs)
    # Match the created_at server default while avoiding one RETURNING per decision.
    transaction_at = await session.scalar(select(func.now())) if grouped else None
    # A close-only page cannot create exposure while we hold these accounts.
    flat_accounts: set[str] = set()
    if not needs_marks and len(fills) > 1:
        held = await session.scalars(
            select(PaperPosition.account_key).where(
                PaperPosition.source_wallet == normalized_source_wallet
            )
        )
        flat_accounts = {account.key for account in accounts}.difference(held)
    completed = page.recorded if recovery_page else set()
    seen: set[str] = set()
    followups: list[PaperCopyFill] = []
    batch_metrics = {
        "id": uuid4().hex,
        "startedAt": started_at.isoformat(),
        "attempt": fills[0].get("_attempt"),
        "size": len(fills),
        "stagesMs": batch.snapshot(),
        "sourceStateMs": source_clock.elapsed_ms,
        "pricingMs": pricing_clock.elapsed_ms,
    }
    for index, fill in zip(turns, fills, strict=True):
        external_id = str(fill.get("externalFillId") or "")
        fill = dict(
            fill,
            _batch_metrics=batch_metrics,
            _transaction_at=transaction_at,
            _exit_inputs=exit_inputs,
            _require_stored=recovery_page is not None or first_observed_at_by_fill_id is None,
            _signal_id=signal_id(normalized_source_wallet, external_id),
            _batch_start=batch_start,
            # A repeated ID may have just been written by this transaction.
            _decision_page=None if external_id in seen else page,
            _paper_path="retry"
            if retry_targets is not None
            else "recovery"
            if recovery_page
            else "realtime",
            _selected_at=source_selected_at,
            _mid=market_prices.prices.get(str(fill.get("coin") or "")),
            _fee_rate=paper_fee_usd(
                ONE,
                coin=str(fill.get("coin") or ""),
                fee_terms=fee_terms,
                settings=resolved_settings,
            ),
            _followups=followups if resolved_settings.decision_history_enabled else None,
            _pricing_clock=pricing_clock,
            _depth=order_books.get(str(fill.get("coin") or ""))
            if resolved_settings.decision_history_enabled
            else None,
            _first_observed=first_observed_at.get(str(fill.get("externalFillId") or "")),
        )
        parts = plan_source_fill(fill)
        seen.add(external_id)
        if external_id in changed:
            continue
        if recovery_page and decided_by_all(account_keys, fill, completed):
            duplicates += 1
            continue
        if not parts:
            skip_result = await record_skip_for_accounts(
                session,
                accounts=accounts,
                allocation=allocation,
                fill=fill,
                reason="unsupported_source_fill_direction",
                settings=resolved_settings,
            )
            skipped += skip_result.skipped_fills
            continue

        source_account_state = source_account_states.get(dex_from_coin(fill.get("coin")))
        if source_account_state is None:
            source_perp_equity = ZERO
            source_leverages: dict[str, Decimal] = {}
            source_state_skip_reason: str | None = "source_account_state_missing"
        else:
            source_perp_equity = source_account_state.perp_equity
            source_leverages = source_account_state.leverage_by_coin
            source_state_skip_reason = source_account_state.entry_block(str(fill.get("coin") or ""))

        fill_first_observed_at = first_observed_at.get(str(fill.get("externalFillId") or ""))
        source_fill = fill
        # Rotate evaluation only. Lock acquisition remains in account key order.
        first = index % len(accounts)
        for turn, account in enumerate(accounts[first:] + accounts[:first]):
            scope_start = monotonic_ns()
            scope = await paper_fill_copy_scope(
                session,
                account=account,
                source_wallet=normalized_source_wallet,
                fill=source_fill,
                first_observed_at=fill_first_observed_at,
                source_selected_at=source_selected_at,
            )
            scope_ms = (monotonic_ns() - scope_start) / 1e6
            for part in parts:
                fill = start_part(source_fill, scope_ms)
                fill["_account_turn"] = turn
                fill["_entry_inputs"] = entry_inputs.get(account.key)
                decision_key = (account.key, external_id, part.sequence_index)
                if decision_key in completed:
                    continue
                if retry_targets is not None:
                    target = retry_targets.get(decision_key)
                    if target is None or part_requires_source_equity(part):
                        continue
                    pending = await load_paper_copy_fill(
                        session,
                        account_key=account.key,
                        source_wallet=normalized_source_wallet,
                        source_fill_id=external_id,
                        sequence_index=part.sequence_index,
                    )
                    if pending is None or pending.retry_position_id != target:
                        continue
                    pending.retry_attempted_at = datetime.now(UTC)
                if not scope.admits(part):
                    # From before the account copied this source: no decision
                    # and no record, as live leaves such fills out of its scope.
                    skipped += 1
                    continue
                if (
                    recovery_page
                    and part_requires_source_equity(part)
                    and source_fill_age_exceeds_entry_limit(fill, settings=resolved_settings)
                ):
                    fill_result = await record_skip(
                        session,
                        account=account,
                        allocation=allocation,
                        fill=fill,
                        part=part,
                        source_perp_equity=source_perp_equity,
                        reason="recovery_entry_expired",
                        settings=resolved_settings,
                    )
                    skipped += fill_result.skipped_fills
                    continue
                if (
                    recovery_page
                    and account.key not in flat_accounts
                    and not part_requires_source_equity(part)
                ):
                    owned = await load_paper_position(
                        session,
                        account_key=account.key,
                        source_wallet=normalized_source_wallet,
                        coin=str(fill.get("coin") or ""),
                    )
                    if owned is not None and owned.opened_at > fill_datetime(fill):
                        fill_result = await record_skip(
                            session,
                            account=account,
                            allocation=allocation,
                            fill=fill,
                            part=part,
                            source_perp_equity=source_perp_equity,
                            reason="recovery_exit_predates_position",
                            settings=resolved_settings,
                        )
                        skipped += fill_result.skipped_fills
                        continue
                if not account.enabled and part_requires_source_equity(part):
                    fill_result = await record_skip(
                        session,
                        account=account,
                        allocation=allocation,
                        fill=fill,
                        part=part,
                        source_perp_equity=source_perp_equity,
                        reason="paper_account_disabled",
                        settings=resolved_settings,
                    )
                    skipped += fill_result.skipped_fills
                    continue

                if source_state_skip_reason is not None and part_requires_source_equity(part):
                    fill_result = await record_skip(
                        session,
                        account=account,
                        allocation=allocation,
                        fill=fill,
                        part=part,
                        source_perp_equity=source_perp_equity,
                        reason=source_state_skip_reason,
                        settings=resolved_settings,
                    )
                    skipped += fill_result.skipped_fills
                    continue

                # One part per account. No account reads another account's writes.
                with session.no_autoflush if grouped else nullcontext():
                    fill_result = await apply_paper_fill_part(
                        session,
                        account=account,
                        allocation=allocation,
                        fill=fill,
                        part=part,
                        source_account_state=source_account_state,
                        source_perp_equity=source_perp_equity,
                        source_leverages=source_leverages,
                        market_prices=market_prices,
                        settings=resolved_settings,
                        retrying=retry_targets is not None,
                        known_flat=account.key in flat_accounts,
                        first_observed_at=fill_first_observed_at,
                        order_book=order_books.get(str(fill.get("coin") or "")),
                        risk_quotes=risk_quotes,
                        fee_terms=fee_terms,
                    )
                processed += fill_result.processed_fills
                skipped += fill_result.skipped_fills
                pending_closes += fill_result.pending_closes
                realized_pnl += fill_result.realized_pnl_usd
                fee_usd += fill_result.fee_usd
                if fill_result.accounts_updated > 0:
                    accounts_updated.add(account.key)
        if grouped:
            # Run depth, cash and funding effects before the next signal.
            await session.flush()

    if recovery_page:
        await acknowledge_page(session, recovery_page, duplicates)
    committing = monotonic_ns()
    await session.commit()
    logger.debug(
        "Paper batch committed batch=%s at=%s commit_ms=%.3f elapsed_ms=%.3f",
        batch_metrics["id"],
        datetime.now(UTC).isoformat(),
        (monotonic_ns() - committing) / 1e6,
        (monotonic_ns() - batch_start) / 1e6,
    )
    if followups:
        try:
            await record_followups(session, client, followups, resolved_settings)
        except Exception:
            await session.rollback()
            logger.warning("Follow-up evidence unavailable for %d skipped entries", len(followups))
    return CopyBatchResult(
        processed_fills=processed,
        skipped_fills=skipped,
        pending_closes=pending_closes,
        realized_pnl_usd=realized_pnl,
        fee_usd=fee_usd,
    )


def depth_payload(book: OrderBook | None) -> dict[str, Any] | None:
    if not book or not book.received_at:
        return None
    return {
        "bids": encode_levels(book.bids),
        "asks": encode_levels(book.asks),
        "exchange": book.exchange_ms,
        "received": book.received_at.isoformat(),
    }


@info_priority("background")
async def record_followups(
    session: AsyncSession,
    client: HyperliquidClient,
    skipped: list[PaperCopyFill],
    settings: Settings,
) -> None:
    """Optional research read after releasing all trading locks."""
    books = await load_paper_order_books(client, coins={f.coin for f in skipped}, settings=settings)
    for f in skipped:
        session.add(
            PaperExecutionEvent(
                account_key=f.account_key,
                balance_epoch=f.balance_epoch,
                data={"followup": str(f.id), "book": depth_payload(books.get(f.coin))},
            )
        )
    await session.commit()


async def load_paper_first_observations(
    session: AsyncSession,
    *,
    source_wallet: str,
    fills: list[dict[str, Any]],
    overrides: Mapping[str, datetime] | None = None,
) -> dict[str, datetime]:
    """When each source fill was first stored, the time live judges entries by too.

    The stored `WalletFill.received_at` always wins. Explicit values only stand
    in for fills that were never stored, as in isolated service tests.
    """

    first_observed_at = {
        str(fill_id): observed_at
        for fill_id, observed_at in (overrides or {}).items()
        if fill_id and observed_at is not None
    }
    fill_ids = {str(fill.get("externalFillId") or "") for fill in fills}
    fill_ids.discard("")
    if fill_ids:
        result = await session.execute(
            select(WalletFill.external_fill_id, WalletFill.received_at).where(
                WalletFill.wallet_address == source_wallet,
                WalletFill.external_fill_id.in_(fill_ids),
            )
        )
        first_observed_at.update(
            {
                str(fill_id): received_at
                for fill_id, received_at in result.all()
                if fill_id and received_at is not None
            }
        )
    return first_observed_at


@dataclass(frozen=True)
class PaperFillScope:
    """What one account copies of a source fill, by when it began copying the source."""

    follows_activation: bool
    # Side of the copy the account already held when the source traded.
    owned_side: str | None = None

    def admits(self, part: SourceFillPart) -> bool:
        if self.follows_activation:
            return True
        if self.owned_side is None:
            return False
        if not part_requires_source_equity(part):
            # The exits of a copy the account holds are followed whenever they happened.
            return True
        # So is an add to it. Opening a market, or the new side of a flip, is not.
        return (
            part.action in {"open", "add"}
            and part.side == self.owned_side
            and is_preexisting_source_add(part.start_position, side=part.side)
        )


def paper_copy_activation(
    account: PaperTradingAccount,
    *,
    source_selected_at: datetime | None,
) -> datetime | None:
    """When the account began copying the source, by live's rule.

    The later of the account's last start and the source's selection as an
    active copy source. None when neither is known, as for an account that was
    never stored.
    """

    moments = [
        moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)
        for moment in (account.copy_started_at, source_selected_at)
        if moment is not None
    ]
    return max(moments, default=None)


async def paper_fill_copy_scope(
    session: AsyncSession,
    *,
    account: PaperTradingAccount,
    source_wallet: str,
    fill: dict[str, Any],
    first_observed_at: datetime | None,
    source_selected_at: datetime | None,
) -> PaperFillScope:
    """Decide whether a source fill is the account's business at all.

    Recovery replays the stored fills of a source for every account. An account
    that was created, started, or given the source after a fill must not copy
    that fill as an entry, however promptly the fill was stored back then.
    """

    activated_at = paper_copy_activation(account, source_selected_at=source_selected_at)
    if activated_at is None:
        return PaperFillScope(follows_activation=True)
    filled_at = fill_datetime(fill)
    if first_observed_at is None:
        # The admission rule reports a fill whose first observation is missing.
        follows_activation = filled_at >= activated_at
    else:
        follows_activation = entry_follows_activation(
            source_timestamp_ms=timestamp_ms(filled_at),
            first_observed_at=first_observed_at,
            activated_at=activated_at,
        )
    if follows_activation:
        return PaperFillScope(follows_activation=True)
    owned_side = await session.scalar(
        select(PaperPosition.side).where(
            PaperPosition.account_key == account.key,
            PaperPosition.source_wallet == source_wallet,
            PaperPosition.coin == str(fill.get("coin") or ""),
            PaperPosition.opened_at <= filled_at,
        )
    )
    return PaperFillScope(follows_activation=False, owned_side=owned_side)


async def process_paper_copy_recovery(
    session: AsyncSession,
    *,
    source_wallet: str | None = None,
    settings: Settings | None = None,
    client: HyperliquidClient | None = None,
    price_cache: MarketPriceCache | None = None,
    max_sources: int = 100,
    fill_limit_per_source: int = 1000,
) -> CopyBatchResult:
    resolved_settings = settings or get_settings()
    if not resolved_settings.paper_trading_enabled or not resolved_settings.paper_copy_enabled:
        return CopyBatchResult()

    if client is None:
        async with HyperliquidClient(resolved_settings) as hyperliquid_client:
            return await process_paper_copy_recovery(
                session,
                source_wallet=source_wallet,
                settings=resolved_settings,
                client=hyperliquid_client,
                price_cache=price_cache,
                max_sources=max_sources,
                fill_limit_per_source=fill_limit_per_source,
            )

    if source_wallet:
        source_wallets = [source_wallet.lower()]
    else:
        await refresh_copy_allocations(session, settings=resolved_settings)
        source_wallets = await recovery_sources(
            session,
            max_sources=max_sources,
        )

    await session.commit()
    total = CopyBatchResult()
    for wallet in source_wallets:
        await begin_turn(session, wallet)
        failure: Exception | None = None
        try:
            manual_ids = list(
                await session.scalars(
                    select(PaperPosition.id)
                    .where(
                        PaperPosition.source_wallet == wallet,
                        PaperPosition.manual_close_requested_at.is_not(None),
                    )
                    .order_by(PaperPosition.updated_at, PaperPosition.id)
                    .limit(min(25, fill_limit_per_source))
                )
            )
            await session.commit()
            for position_id in manual_ids:
                try:
                    outcome = await close_paper_position_manually(
                        session, position_id=position_id, settings=resolved_settings, client=client
                    )
                    await session.commit()
                    total = combine_batch_results(total, outcome)
                except PaperPositionNotFoundError:
                    await session.rollback()
            retries, targets = await pending_exits(session, wallet, min(25, fill_limit_per_source))
            if retries:
                async with info_priority("exit"):
                    exits = await process_paper_copy_fills(
                        session,
                        source_wallet=wallet,
                        fills=retries,
                        settings=resolved_settings,
                        client=client,
                        price_cache=price_cache,
                        retry_targets=targets,
                    )
                total = combine_batch_results(total, exits)
        except Exception as exc:
            await session.rollback()
            logger.exception("Paper exit retry failed for source=%s", wallet)
            failure = exc

        try:
            result = await process_paper_copy_recovery_for_source(
                session,
                source_wallet=wallet,
                settings=resolved_settings,
                client=client,
                fill_limit=fill_limit_per_source,
                price_cache=price_cache,
            )
            total = combine_batch_results(total, result)
        except Exception as exc:
            await session.rollback()
            logger.exception("Paper replay failed for source=%s", wallet)
            await record_stall(session, wallet)
            failure = exc

        # A failed page must not suppress the independent flatness watcher.
        try:
            result = await reconcile_open_paper_positions_for_source(
                session, source_wallet=wallet, settings=resolved_settings, client=client
            )
            total = combine_batch_results(total, result)
        except Exception as exc:
            await session.rollback()
            logger.exception("Paper flatness check failed for source=%s", wallet)
            failure = exc
        if failure:
            if source_wallet:
                raise failure
            total = replace(total, recovery_failures=total.recovery_failures + 1)
    return total


async def process_paper_copy_recovery_for_source(
    session: AsyncSession,
    *,
    source_wallet: str,
    settings: Settings,
    client: HyperliquidClient,
    fill_limit: int,
    price_cache: MarketPriceCache | None = None,
) -> CopyBatchResult:
    page = await stage_page(session, source_wallet, fill_limit)
    if page is None:
        return CopyBatchResult()
    async with info_priority(fill_read_priority(page.fills)):
        return await process_paper_copy_fills(
            session,
            source_wallet=source_wallet,
            fills=page.fills,
            settings=settings,
            client=client,
            price_cache=price_cache,
            recovery_page=page,
            first_observed_at_by_fill_id={
                item["externalFillId"]: datetime.fromisoformat(item["observedAt"])
                for item in page.fills
            },
        )


@info_priority("exit")
async def reconcile_open_paper_positions_for_source(
    session: AsyncSession,
    *,
    source_wallet: str,
    settings: Settings,
    client: HyperliquidClient,
    now: datetime | None = None,
) -> CopyBatchResult:
    """Close paper copies that the source no longer holds, by live's rule.

    The first pass that sees the source flat only marks the position. A later
    pass closes it once the source has stayed flat for the shared grace period,
    so a late close fill can still arrive, exactly as live waits for it.
    """

    inventory = await session.execute(
        select(PaperPosition.id, PaperPosition.coin, PaperPosition.source_flat_observed_at).where(
            PaperPosition.source_wallet == source_wallet
        )
    )
    resolved_now = now or datetime.now(UTC)
    rows = inventory.all()
    due = {
        row.coin
        for row in rows
        if row.source_flat_observed_at
        and source_flat_close_due(observed_at=row.source_flat_observed_at, now=resolved_now)
    }
    coins_by_id = {row.id: row.coin for row in rows}
    if not coins_by_id:
        await session.commit()
        return CopyBatchResult()

    await refresh_copy_allocations(session, settings=settings)
    await session.commit()
    coins = set(coins_by_id.values())
    market_prices = await load_mid_prices(client=client, coins=coins)
    source_states = await load_source_account_states_for_positions(
        client=client,
        source_wallet=source_wallet,
        coins=coins,
    )
    fee_terms = await MARKET_FEE_SCHEDULE.terms_for(client, coins)
    locked, books = await lock_source_with_books(
        session, client=client, source_wallet=source_wallet, coins=due, settings=settings
    )
    accounts = {account.key: account for account in locked}
    # A replacement opened during pricing needs a new source observation.
    positions = await lock_open_paper_positions_for_source(
        session, source_wallet=source_wallet, position_ids=coins_by_id.keys()
    )
    if not positions:
        await session.commit()
        return CopyBatchResult()

    allocations = await load_paper_copy_allocations_for_source(
        session,
        source_wallet=source_wallet,
    )
    result = CopyBatchResult()
    updated_accounts: set[str] = set()
    for position in positions:
        source_state = source_states.get(dex_from_coin(position.coin))
        if not source_state_available_for_reconciliation(source_state):
            continue
        source_position = resolve_source_current_position(
            source_state.positions_by_coin,
            position.coin,
        )
        if source_position is not None and source_position.side == position.side:
            if position.source_flat_observed_at is not None:
                position.source_flat_observed_at = None
            continue
        if position.source_flat_observed_at is None:
            position.source_flat_observed_at = resolved_now
            continue
        if not source_flat_close_due(
            observed_at=position.source_flat_observed_at,
            now=resolved_now,
        ):
            continue

        account = accounts.get(position.account_key)
        allocation = allocations.get(position.account_key)
        mark_price = market_prices.get(position.coin)
        if account is None or allocation is None:
            continue

        close_result = await execute_paper_market_close(
            session,
            order_book=books.get(position.coin),
            account=account,
            allocation=allocation,
            position=position,
            mark_price=mark_price,
            source_perp_equity=source_state.perp_equity,
            settings=settings,
            fee_terms=fee_terms,
        )
        result = combine_batch_results(result, close_result)
        if close_result.accounts_updated > 0:
            updated_accounts.add(account.key)

    # Always end the transaction, also when nothing changed. A recovery pass
    # runs source after source on one session, and a source lock or account
    # row lock carried into the next source deadlocks with the copy of its fills.
    await session.commit()
    return replace(result, accounts_updated=len(updated_accounts))


async def lock_open_paper_positions_for_source(
    session: AsyncSession,
    *,
    source_wallet: str,
    position_ids: Iterable[UUID],
) -> list[PaperPosition]:
    stmt = (
        select(PaperPosition)
        .where(PaperPosition.source_wallet == source_wallet, PaperPosition.id.in_(position_ids))
        .order_by(PaperPosition.opened_at, PaperPosition.account_key, PaperPosition.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def load_paper_copy_allocations_for_source(
    session: AsyncSession,
    *,
    source_wallet: str,
) -> dict[str, CopySourceAllocation]:
    result = await session.execute(
        select(PaperCopyAllocation, WatchedWallet.label)
        .execution_options(populate_existing=True)
        .outerjoin(WatchedWallet, WatchedWallet.address == PaperCopyAllocation.source_wallet)
        .where(PaperCopyAllocation.source_wallet == source_wallet)
    )
    rows: dict[str, CopySourceAllocation] = {}
    for allocation, source_label in result.all():
        rows[allocation.account_key] = CopySourceAllocation(
            source_wallet=allocation.source_wallet,
            source_label=str(source_label) if source_label else None,
            rank=allocation.rank,
            pool_rank=allocation.rank,
            score=allocation.score,
            allocation_pct=allocation.allocation_pct,
            active=allocation.active,
            has_realtime_slot=allocation.active,
            status_reason="copy_candidate" if allocation.active else "existing_exposure_only",
        )
    return rows


async def load_source_account_states_for_positions(
    *,
    client: HyperliquidClient,
    source_wallet: str,
    coins: set[str],
) -> dict[str, SourceAccountState]:
    states: dict[str, SourceAccountState] = {}
    for dex in sorted({dex_from_coin(coin) for coin in coins}):
        states[dex] = await load_source_account_state(
            client=client,
            source_wallet=source_wallet,
            dex=dex,
            require_equity=False,
        )
    return states


async def execute_paper_market_close(
    session: AsyncSession,
    *,
    account: PaperTradingAccount,
    allocation: CopySourceAllocation,
    position: PaperPosition,
    mark_price: Decimal | None,
    source_perp_equity: Decimal,
    settings: Settings,
    order_book: OrderBook | None,
    close: PaperMarketClose | None = None,
    fee_terms: Mapping[str, MarketFeeTerms] | None = None,
) -> CopyBatchResult:
    if mark_price is None or not mark_price.is_finite() or mark_price <= ZERO:
        return CopyBatchResult(pending_closes=1, skip_reasons={"execution_price_unavailable": 1})
    leverage = safe_leverage(position.leverage)
    book_fill = await consume_paper_book(
        session,
        order_book,
        account_key=account.key,
        coin=position.coin,
        is_buy=trade_is_buy(side=parse_trade_side(position.side), reduce_only=True),
        size=position.size,
        observed_price=mark_price,
        settings=settings,
    )
    if book_fill is None:
        execution_price = apply_adverse_slippage(
            price=mark_price,
            side=position.side,
            action="close",
            slippage_bps=settings.paper_copy_slippage_bps,
        )
        if execution_price <= ZERO:
            return CopyBatchResult(
                pending_closes=1, skip_reasons={"execution_price_unavailable": 1}
            )
        close_size = position.size
    elif book_fill.average_price is None:
        reason = "paper_book_unavailable" if book_fill.unavailable else "paper_ioc_unfilled"
        return CopyBatchResult(pending_closes=1, skip_reasons={reason: 1})
    else:
        execution_price = book_fill.average_price
        close_size = book_fill.filled_size

    prefix = close.fill_id_prefix if close else RECOVERY_CLOSE_FILL_ID_PREFIX
    source_fill_id = f"{prefix}{position.id}"
    last = await session.scalar(
        select(func.max(PaperCopyFill.sequence_index)).where(
            PaperCopyFill.account_key == account.key,
            PaperCopyFill.source_wallet == allocation.source_wallet,
            PaperCopyFill.source_fill_id == source_fill_id,
        )
    )
    sequence = 0 if last is None else last + 1
    notional_usd = close_size * execution_price
    margin_usd = margin_from_notional(notional_usd, leverage)
    realized_pnl = realized_pnl_for_close(
        side=position.side,
        entry_price=position.entry_price,
        exit_price=execution_price,
        size=close_size,
    )
    fee = paper_fee_usd(
        notional_usd,
        coin=position.coin,
        fee_terms=fee_terms or {},
        settings=settings,
    )
    allocation_usd = max(account.equity_usd, ZERO) * allocation.allocation_pct
    filled_at = datetime.now(UTC)
    fill = (
        manual_close_fill_payload(
            source_fill_id=source_fill_id,
            position=position,
            price=mark_price,
            timestamp_ms=timestamp_ms(filled_at),
            close=close,
        )
        if close
        else reconciled_close_fill_payload(
            source_fill_id=source_fill_id,
            position=position,
            price=mark_price,
            timestamp_ms=timestamp_ms(filled_at),
        )
    )
    part = SourceFillPart(
        action="close",
        side=parse_trade_side(position.side),
        source_size=position.size if close else ZERO,
        source_notional_usd=notional_usd if close else ZERO,
        sequence_index=sequence,
        close_ratio=ONE,
    )
    execution_context = ExecutionContext(
        source_price=mark_price,
        observed_price=mark_price,
        execution_price=execution_price,
        price_drift_bps=ZERO,
        slippage_bps=settings.paper_copy_slippage_bps,
        latency_ms=settings.paper_copy_latency_ms,
        price_source=close.price_source if close else "reconciled_live_mid",
    )

    apply_account_realized_result(account, pnl_usd=realized_pnl, fee_usd=fee)
    remaining = await reduce_paper_position(
        session, position, close_size=close_size, realized_pnl=realized_pnl, fee=fee
    )
    session.add(
        paper_copy_fill(
            account=account,
            allocation=allocation,
            fill=dict(
                fill,
                _origin=position.origin_policy,
                _position_id=position.id,
                _retained_at=position.source_retained_at,
                _depth=order_book if settings.decision_history_enabled else None,
            ),
            part=part,
            action="reduce" if remaining else "close",
            book_fill=book_fill,
            experiment_rule=close.experiment_rule if close else None,
            price=execution_price,
            size=close_size,
            notional_usd=notional_usd,
            leverage=leverage,
            margin_usd=margin_usd,
            fee_usd=fee,
            realized_pnl_usd=realized_pnl,
            source_perp_equity=source_perp_equity,
            allocation_usd=allocation_usd,
            settings=settings,
            execution_context=execution_context,
            opened_at=position.opened_at,
        )
    )
    return CopyBatchResult(
        pending_closes=int(bool(remaining)),
        processed_fills=1,
        accounts_updated=1,
        realized_pnl_usd=realized_pnl,
        fee_usd=fee,
    )


def reconciled_close_fill_payload(
    *,
    source_fill_id: str,
    position: PaperPosition,
    price: Decimal,
    timestamp_ms: int,
) -> dict[str, Any]:
    direction = "Close Long" if position.side == "long" else "Close Short"
    return {
        "externalFillId": source_fill_id,
        "coin": position.coin,
        "side": position.side,
        "price": str(price),
        "size": str(position.size),
        "notionalUsd": str(position.size * price),
        "feeUsd": "0",
        "pnlUsd": None,
        "timestampMs": timestamp_ms,
        "sourceTimestampMs": None,
        "ingestLatencyMs": None,
        "rawJson": {
            "dir": direction,
            "reconciled": True,
            "reason": "source_position_absent",
        },
    }


def normalized_wallet_addresses(source_wallets: Iterable[str | None]) -> set[str]:
    wallets: set[str] = set()
    for source_wallet in source_wallets:
        if not source_wallet:
            continue
        try:
            wallets.add(normalize_wallet_address(str(source_wallet)))
        except ValueError:
            continue
    return wallets


def wallet_monitoring_snapshot_max_gap_seconds(settings: Settings) -> int:
    refresh_seconds = int(getattr(settings, "realtime_subscription_refresh_seconds", 15) or 15)
    return max(refresh_seconds * 3, MONITORING_MIN_SNAPSHOT_GAP_SECONDS)


def monitored_delta_seconds(
    previous_at: datetime | None,
    observed_at: datetime,
    *,
    max_gap_seconds: int,
) -> int:
    if previous_at is None:
        return 0
    elapsed_seconds = int((observed_at - previous_at).total_seconds())
    if elapsed_seconds <= 0:
        return 0
    return min(elapsed_seconds, max_gap_seconds)


def monitored_until(
    previous_at: datetime | None,
    observed_at: datetime,
    *,
    max_gap_seconds: int,
) -> datetime:
    if previous_at is None:
        return observed_at
    delta_seconds = monitored_delta_seconds(
        previous_at,
        observed_at,
        max_gap_seconds=max_gap_seconds,
    )
    return previous_at + timedelta(seconds=delta_seconds)


def apply_wallet_monitoring_snapshot(
    stats_by_wallet: dict[str, WalletMonitoringStat],
    *,
    monitored_wallets: set[str],
    observed_at: datetime,
    max_gap_seconds: int,
) -> None:
    for wallet in monitored_wallets:
        stat = stats_by_wallet.get(wallet)
        if stat is None:
            continue
        if stat.current_monitoring_started_at is None:
            stat.current_monitoring_started_at = observed_at
            stat.last_monitored_at = observed_at
            stat.updated_at = observed_at
            if stat.first_monitored_at is None:
                stat.first_monitored_at = observed_at
            continue
        if stat.first_monitored_at is None:
            stat.first_monitored_at = observed_at
        delta_seconds = monitored_delta_seconds(
            stat.last_monitored_at or stat.current_monitoring_started_at,
            observed_at,
            max_gap_seconds=max_gap_seconds,
        )
        stat.total_monitored_seconds = int(stat.total_monitored_seconds or 0) + delta_seconds
        stat.last_monitored_at = observed_at
        stat.updated_at = observed_at

    for wallet, stat in stats_by_wallet.items():
        if wallet in monitored_wallets or stat.current_monitoring_started_at is None:
            continue
        previous_at = stat.last_monitored_at or stat.current_monitoring_started_at
        delta_seconds = monitored_delta_seconds(
            previous_at,
            observed_at,
            max_gap_seconds=max_gap_seconds,
        )
        stat.total_monitored_seconds = int(stat.total_monitored_seconds or 0) + delta_seconds
        stat.last_monitored_at = monitored_until(
            previous_at,
            observed_at,
            max_gap_seconds=max_gap_seconds,
        )
        stat.current_monitoring_started_at = None
        stat.updated_at = observed_at


async def record_wallet_monitoring_snapshot(
    session: AsyncSession,
    *,
    monitored_wallets: Iterable[str],
    settings: Settings,
    observed_at: datetime | None = None,
) -> None:
    observed = observed_at or datetime.now(UTC)
    monitored = normalized_wallet_addresses(monitored_wallets)
    conditions = [WalletMonitoringStat.current_monitoring_started_at.is_not(None)]
    if monitored:
        conditions.append(WalletMonitoringStat.wallet_address.in_(monitored))
    result = await session.execute(
        select(WalletMonitoringStat)
        .where(or_(*conditions))
        .order_by(WalletMonitoringStat.wallet_address)
        .with_for_update()
    )
    existing_stats = list(result.scalars().all())
    stats_by_wallet = {
        stat.wallet_address.lower(): stat for stat in existing_stats if stat.wallet_address
    }
    missing_wallets = sorted(monitored - set(stats_by_wallet))
    if missing_wallets:
        await session.execute(
            insert(WalletMonitoringStat)
            .values(
                [
                    {
                        "wallet_address": wallet,
                        "first_monitored_at": observed,
                        "current_monitoring_started_at": observed,
                        "last_monitored_at": observed,
                        "total_monitored_seconds": 0,
                        "created_at": observed,
                        "updated_at": observed,
                    }
                    for wallet in missing_wallets
                ]
            )
            .on_conflict_do_nothing(index_elements=["wallet_address"])
        )
    apply_wallet_monitoring_snapshot(
        stats_by_wallet,
        monitored_wallets=monitored,
        observed_at=observed,
        max_gap_seconds=wallet_monitoring_snapshot_max_gap_seconds(settings),
    )


def wallet_monitoring_summary(
    stat: WalletMonitoringStat,
    *,
    now: datetime,
    max_gap_seconds: int,
) -> WalletMonitoringSummary:
    monitored_seconds = int(stat.total_monitored_seconds or 0)
    if stat.current_monitoring_started_at is not None:
        monitored_seconds += monitored_delta_seconds(
            stat.last_monitored_at or stat.current_monitoring_started_at,
            now,
            max_gap_seconds=max_gap_seconds,
        )
    return WalletMonitoringSummary(
        first_monitored_at=stat.first_monitored_at,
        current_monitoring_started_at=stat.current_monitoring_started_at,
        last_monitored_at=stat.last_monitored_at,
        monitored_seconds=monitored_seconds,
    )


async def load_wallet_monitoring_stats(
    session: AsyncSession,
    *,
    source_wallets: Iterable[str | None],
    settings: Settings,
    now: datetime,
) -> dict[str, WalletMonitoringSummary]:
    wallets = sorted(normalized_wallet_addresses(source_wallets))
    if not wallets:
        return {}
    result = await session.execute(
        select(WalletMonitoringStat).where(WalletMonitoringStat.wallet_address.in_(wallets))
    )
    max_gap_seconds = wallet_monitoring_snapshot_max_gap_seconds(settings)
    return {
        stat.wallet_address.lower(): wallet_monitoring_summary(
            stat,
            now=now,
            max_gap_seconds=max_gap_seconds,
        )
        for stat in result.scalars().all()
        if stat.wallet_address
    }


async def sync_allocation_rows(
    session: AsyncSession,
    accounts: list[PaperTradingAccount],
    allocations: list[CopySourceAllocation],
    settings: Settings,
) -> None:
    table = PaperCopyAllocation
    sources = {item.source_wallet.lower(): item for item in allocations}
    if not accounts or not sources:
        return
    rows = await session.execute(
        select(
            table.account_key,
            table.source_wallet,
            table.rank,
            table.score,
            table.allocation_pct,
            table.allocation_usd,
            table.max_total_allocation_pct,
            table.active,
        ).where(
            table.account_key.in_([a.key for a in accounts]),
            table.source_wallet.in_(sources.keys()),
        )
    )
    existing = {(row.account_key, row.source_wallet): row for row in rows.mappings()}
    changes = []
    for account in sorted(accounts, key=lambda a: a.key):
        for source, item in sorted(sources.items()):
            values = dict(
                account_key=account.key,
                source_wallet=source,
                rank=item.rank,
                score=item.score,
                allocation_pct=item.allocation_pct,
                allocation_usd=max(account.equity_usd, ZERO) * item.allocation_pct,
                max_total_allocation_pct=settings.trading_copy_max_total_allocation_pct,
                active=account.enabled and item.active,
            )
            if existing.get((account.key, source)) != values:
                changes.append(values)
    for batch in batched(changes, 500, strict=False):
        stmt = insert(table).values(list(batch))
        await session.execute(
            stmt.on_conflict_do_update(
                constraint="ux_paper_copy_allocations_account_source",
                set_={
                    name: stmt.excluded[name]
                    for name in batch[0]
                    if name not in ("account_key", "source_wallet")
                },
            )
        )


async def refresh_copy_allocations(
    session: AsyncSession,
    *,
    settings: Settings,
) -> dict[str, CopySourceAllocation]:
    await ensure_open_paper_sources_watched(session)
    accounts = await sync_paper_trading_accounts(session, settings=settings)
    account_keys = [account.key for account in accounts]
    history: list[dict[str, Any]] = []
    if settings.decision_history_enabled:
        source_allocations = await load_copy_source_allocations(
            session, settings=settings, history=history
        )
    else:
        source_allocations = await load_copy_source_allocations(session, settings=settings)
    allocation_refresh_at = datetime.now(UTC)
    active_source_wallets = {
        allocation.source_wallet.lower()
        for allocation in source_allocations
        if allocation.active and allocation.source_wallet
    }
    if active_source_wallets:
        await session.execute(
            insert(WatchedWallet)
            .values(
                [
                    dict(
                        address=source_wallet,
                        enabled=True,
                        eligible=False,
                        copy_enabled=False,
                        polling_tier="pool",
                        notes="Created for the live-copy source eligibility epoch.",
                    )
                    for source_wallet in sorted(active_source_wallets)
                ]
            )
            .on_conflict_do_nothing(index_elements=["address"])
        )
        await session.execute(
            update(WatchedWallet)
            .where(
                WatchedWallet.address.in_(active_source_wallets),
                WatchedWallet.copy_eligibility_started_at.is_(None),
            )
            .values(copy_eligibility_started_at=allocation_refresh_at)
        )
    inactive_source_epoch_update = update(WatchedWallet).where(
        WatchedWallet.copy_eligibility_started_at.is_not(None)
    )
    if active_source_wallets:
        inactive_source_epoch_update = inactive_source_epoch_update.where(
            WatchedWallet.address.not_in(active_source_wallets)
        )
    await session.execute(inactive_source_epoch_update.values(copy_eligibility_started_at=None))
    # A source can return and leave again between two timeout passes.
    if active_source_wallets:
        await session.execute(
            update(PaperPosition)
            .where(
                PaperPosition.source_wallet.in_(active_source_wallets),
                PaperPosition.source_retained_at.is_not(None),
            )
            .values(source_retained_at=None)
        )
    await session.execute(
        update(PaperCopyFill)
        .where(
            PaperCopyFill.pending_entry_until.is_not(None),
            or_(
                PaperCopyFill.pending_entry_until <= allocation_refresh_at,
                PaperCopyFill.source_wallet.not_in(active_source_wallets),
            ),
        )
        .values(pending_entry_until=None)
    )
    realtime_monitoring = await load_realtime_subscription_state(
        session,
        stale_after_seconds=realtime_subscription_stale_after_seconds(
            settings.realtime_subscription_refresh_seconds
        ),
    )
    await record_wallet_monitoring_snapshot(
        session,
        monitored_wallets=realtime_monitoring.monitored_wallets,
        settings=settings,
    )
    allocated_sources = {
        allocation.source_wallet.lower()
        for allocation in source_allocations
        if allocation.source_wallet
    }
    await sync_allocation_rows(session, accounts, source_allocations, settings)

    if account_keys:
        no_longer_allocated = update(PaperCopyAllocation).where(
            PaperCopyAllocation.account_key.in_(account_keys), PaperCopyAllocation.active.is_(True)
        )
        if allocated_sources:
            no_longer_allocated = no_longer_allocated.where(
                PaperCopyAllocation.source_wallet.not_in(allocated_sources)
            )
        await session.execute(no_longer_allocated.values(active=False))

    if settings.decision_history_enabled:
        await append_selection(
            session,
            settings=settings,
            effective_at=allocation_refresh_at,
            candidates=history,
            allocations=source_allocations,
            accounts=accounts,
            monitored=realtime_monitoring.monitored_wallets,
        )
    return {allocation.source_wallet.lower(): allocation for allocation in source_allocations}


def store_copy_allocations(
    cache: CopyAllocationCache | None,
    allocations: dict[str, CopySourceAllocation],
) -> None:
    if cache is None:
        return
    active_sources = frozenset(
        source for source, allocation in allocations.items() if allocation.active
    )
    cache.store(allocations, signature=active_sources)


async def copy_allocations(
    session: AsyncSession,
    *,
    settings: Settings,
    cache: CopyAllocationCache | None = None,
) -> dict[str, CopySourceAllocation]:
    """Use the periodically refreshed allocation snapshot when it is still fresh."""

    if cache is not None:
        cached = cache.fresh()
        if cached is not None:
            return cached
    allocations = await refresh_copy_allocations(session, settings=settings)
    store_copy_allocations(cache, allocations)
    return allocations


async def ensure_open_paper_sources_watched(session: AsyncSession) -> None:
    open_sources = open_copy_source_select().subquery("open_copy_sources")
    open_source_query = select(open_sources.c.source_wallet).distinct()
    insert_stmt = insert(WatchedWallet).from_select(
        [
            "address",
            "enabled",
            "eligible",
            "copy_enabled",
            "polling_tier",
            "notes",
        ],
        select(
            open_sources.c.source_wallet,
            literal(True),
            literal(False),
            literal(False),
            literal("pool"),
            literal("Restored automatically because copy positions are still open."),
        )
        .where(
            ~select(WatchedWallet.id)
            .where(WatchedWallet.address == open_sources.c.source_wallet)
            .exists()
        )
        .distinct(),
    )
    await session.execute(insert_stmt.on_conflict_do_nothing(index_elements=["address"]))
    await session.execute(
        update(WatchedWallet)
        .where(
            WatchedWallet.address.in_(open_source_query),
            WatchedWallet.polling_tier == "exit_only",
        )
        .values(enabled=True, polling_tier="pool")
    )


def open_copy_source_select() -> Any:
    """Every source with open paper or live copy exposure, one row per market."""

    markets = open_copy_market_select().subquery("open_copy_markets")
    return select(markets.c.source_wallet)


def open_copy_market_select() -> Any:
    """Source and coin of every open paper or live copy exposure."""

    paper_markets = select(
        func.lower(PaperPosition.source_wallet).label("source_wallet"),
        PaperPosition.coin.label("coin"),
    ).where(PaperPosition.source_wallet != "")
    return paper_markets.union_all(live_open_copy_market_select())


def live_open_copy_source_select() -> Any:
    markets = live_open_copy_market_select().subquery("live_open_copy_markets")
    return select(markets.c.source_wallet)


def live_open_copy_market_select() -> Any:
    position_markets = select(
        func.lower(TradingPosition.source_wallet).label("source_wallet"),
        TradingPosition.coin.label("coin"),
    ).where(
        TradingPosition.account_type == "live",
        TradingPosition.source_wallet != "",
        TradingPosition.source_wallet != LIVE_EXCHANGE_SOURCE,
        TradingPosition.source_wallet != LIVE_MANUAL_TEST_SOURCE,
        TradingPosition.size > LIVE_POSITION_EPSILON,
    )
    unresolved_order_markets = select(
        func.lower(TradingOrder.source_wallet).label("source_wallet"),
        TradingOrder.coin.label("coin"),
    ).where(
        TradingOrder.account_type == "live",
        TradingOrder.source_wallet != "",
        TradingOrder.source_wallet != LIVE_EXCHANGE_SOURCE,
        TradingOrder.source_wallet != LIVE_MANUAL_TEST_SOURCE,
        live_copy_unresolved_order_predicate(),
    )
    unresolved_exit_markets = select(
        func.lower(LiveCopyFillState.source_wallet).label("source_wallet"),
        LiveCopyFillState.coin.label("coin"),
    ).where(live_copy_unresolved_exit_predicate())
    return position_markets.union_all(unresolved_order_markets, unresolved_exit_markets)


def select_realtime_slot_sources(
    *,
    candidate_source_wallets: Iterable[str],
    retained_source_wallets: Iterable[str],
    max_realtime_slots: int,
) -> list[str]:
    """Give the realtime slots to the copy candidates first, then to retained sources.

    Paper and live share this order. A retained source left without a slot keeps
    its copies reduce only, and the exit watcher follows its exits by polling.
    """

    if max_realtime_slots <= 0:
        return []

    selected: list[str] = []
    for source in (*candidate_source_wallets, *retained_source_wallets):
        normalized_source = source.lower()
        if normalized_source and normalized_source not in selected:
            selected.append(normalized_source)
        if len(selected) >= max_realtime_slots:
            break
    return selected


async def sync_paper_trading_accounts(
    session: AsyncSession,
    *,
    settings: Settings,
) -> list[PaperTradingAccount]:
    account_configs = list(settings.paper_copy_accounts)
    account_keys = [account.key for account in account_configs]
    existing_result = await session.execute(
        select(PaperTradingAccount)
        .where(PaperTradingAccount.key.in_(account_keys))
        .order_by(PaperTradingAccount.key)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    existing_by_key = {account.key: account for account in existing_result.scalars().all()}

    reserved = (
        set(
            await session.scalars(
                select(PaperQuarantine.account_key)
                .where(PaperQuarantine.account_key.in_(account_keys))
                .distinct()
            )
        )
        if account_keys
        else set()
    )
    for account_config in sorted(account_configs, key=lambda item: item.key):
        if account_config.key in reserved:
            continue
        config_payload = account_config.model_dump(mode="json")
        existing_account = existing_by_key.get(account_config.key)
        if existing_account is not None and existing_account.archived_at is not None:
            continue
        account_enabled = account_config.enabled
        if existing_account is not None and existing_account.config_payload == config_payload:
            if existing_account.label == account_config.label:
                continue
            account_enabled = existing_account.enabled

        stmt = insert(PaperTradingAccount).values(
            key=account_config.key,
            label=account_config.label,
            starting_balance_usd=account_config.starting_balance_usd,
            cash_balance_usd=account_config.starting_balance_usd,
            equity_usd=account_config.starting_balance_usd,
            enabled=account_enabled,
            config_payload=config_payload,
        )
        update_values: dict[str, Any] = {
            "label": stmt.excluded.label,
            "enabled": stmt.excluded.enabled,
            "config_payload": stmt.excluded.config_payload,
        }
        if existing_account is not None and account_enabled and not existing_account.enabled:
            # A changed configuration starts the account, so it copies entries from now on.
            update_values["copy_started_at"] = func.now()
        await session.execute(
            stmt.on_conflict_do_update(index_elements=["key"], set_=update_values)
        )

    result = await session.execute(
        select(PaperTradingAccount)
        .where(PaperTradingAccount.archived_at.is_(None))
        .order_by(
            PaperTradingAccount.created_at.asc(),
            PaperTradingAccount.key.asc(),
        )
        .execution_options(populate_existing=True)
    )
    accounts = list(result.scalars().all())
    await sync_paper_trading_account_mirrors(
        session,
        accounts=accounts,
        network=settings.hyperliquid_network,
    )
    return accounts


async def create_paper_trading_account(
    session: AsyncSession,
    *,
    account_type: str,
    starting_balance_usd: Decimal,
    settings: Settings,
    experiment: PaperExperimentRules | None = None,
) -> PaperTradingAccount:
    """Create a stopped paper account, on the live rules unless ``experiment`` changes some.

    An experiment's rules are fixed for the account's lifetime, so its results
    always describe one variant; another variant needs another account.
    """

    if account_type == "live":
        raise PaperAccountCreateUnavailableError("Live accounts are not available yet.")
    if account_type != "paper":
        raise PaperAccountCreateError("Unsupported account type.")
    if experiment is not None and not experiment.changes_rules:
        raise PaperAccountCreateError("An experiment account must change at least one rule.")

    starting_balance = normalize_paper_account_starting_balance(starting_balance_usd)
    await sync_paper_trading_accounts(session, settings=settings)
    return await insert_paper_account(
        session, starting_balance=starting_balance, settings=settings, experiment=experiment
    )


async def insert_paper_account(
    session: AsyncSession,
    *,
    starting_balance: Decimal,
    settings: Settings,
    experiment: PaperExperimentRules | None,
) -> PaperTradingAccount:
    """Insert one stopped account without resynchronizing unrelated accounts."""
    key, label = await next_paper_account_identity(
        session,
        starting_balance_usd=starting_balance,
        experiment=experiment is not None,
    )
    account = PaperTradingAccount(
        key=key,
        label=label,
        starting_balance_usd=starting_balance,
        cash_balance_usd=starting_balance,
        equity_usd=starting_balance,
        realized_pnl_usd=ZERO,
        fee_usd=ZERO,
        enabled=False,
        config_payload={
            "account_type": "paper",
            "source": "dashboard",
        },
        experiment_rules=experiment.payload() if experiment is not None else None,
    )
    session.add(account)
    await session.flush()
    await sync_paper_trading_account_mirrors(
        session,
        accounts=[account],
        network=settings.hyperliquid_network,
    )
    return account


async def delete_paper_trading_account(
    session: AsyncSession,
    *,
    account_key: str,
    settings: Settings,
) -> None:
    await sync_paper_trading_accounts(session, settings=settings)
    account = await lock_paper_account(session, account_key=account_key)
    if account is None:
        raise PaperAccountDeleteNotFoundError("Paper account was not found.")

    if account.enabled or await session.scalar(
        select(PaperPosition.id).where(PaperPosition.account_key == account_key).limit(1)
    ):
        raise PaperAccountDeleteError("Stop the account and close its positions before archiving.")
    account.archived_at = datetime.now(UTC)
    await session.execute(
        update(PaperCopyAllocation)
        .where(PaperCopyAllocation.account_key == account_key)
        .values(active=False)
    )
    await session.execute(
        update(TradingAccount)
        .where(TradingAccount.key == account_key, TradingAccount.account_type == "paper")
        .values(status="disabled", archived_at=account.archived_at)
    )
    session.add(
        AuditLog(
            actor="dashboard",
            action="paper_account.archived",
            payload={
                "accountKey": account_key,
                "accountId": str(account.account_id),
                "epoch": account.balance_epoch,
            },
        )
    )
    await session.flush()


async def next_paper_account_identity(
    session: AsyncSession,
    *,
    starting_balance_usd: Decimal,
    experiment: bool = False,
) -> tuple[str, str]:
    # An experiment says so in its key and label, wherever the account is listed.
    kind = "experiment" if experiment else "paper"
    amount_label = format_paper_account_amount(starting_balance_usd)
    base_key = f"{kind}_{paper_account_amount_slug(starting_balance_usd)}"
    base_label = f"{kind.capitalize()} {amount_label} USD"
    await session.execute(
        text("select pg_advisory_xact_lock(hashtext('paper_identity'),hashtext(:base))"),
        {"base": base_key},
    )
    existing_result = await session.execute(
        select(PaperTradingAccount.key)
        .where(PaperTradingAccount.key.like(f"{base_key}%"))
        .union(
            select(PaperQuarantine.account_key).where(
                PaperQuarantine.account_key.like(f"{base_key}%")
            ),
            select(TradingAccount.key).where(TradingAccount.key.like(f"{base_key}%")),
        )
    )
    existing_keys = {str(key) for key in existing_result.scalars().all()}
    if base_key not in existing_keys:
        return base_key, base_label

    suffix = 2
    while f"{base_key}_{suffix}" in existing_keys:
        suffix += 1
    return f"{base_key}_{suffix}", f"{base_label} #{suffix}"


def normalize_paper_account_starting_balance(value: Decimal) -> Decimal:
    try:
        normalized = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise PaperAccountCreateError("Starting balance is invalid.") from exc
    if normalized <= ZERO:
        raise PaperAccountCreateError("Starting balance must be at least 0.01 USD.")
    return normalized


def format_paper_account_amount(value: Decimal) -> str:
    normalized = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    formatted = f"{normalized:,.2f}"
    return formatted[:-3] if formatted.endswith(".00") else formatted


def paper_account_amount_slug(value: Decimal) -> str:
    normalized = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    slug = format(normalized, "f").rstrip("0").rstrip(".").replace(".", "_")
    return slug or "0"


async def load_paper_source_label(session: AsyncSession, source_wallet: str) -> str | None:
    labels = await load_paper_source_labels(session, source_wallets=[source_wallet])
    return labels.get(source_wallet.lower())


async def load_paper_source_labels(
    session: AsyncSession,
    *,
    source_wallets: list[str],
) -> dict[str, str]:
    normalized = sorted({wallet.lower() for wallet in source_wallets if wallet})
    if not normalized:
        return {}

    result = await session.execute(
        select(WatchedWallet.address, WatchedWallet.label).where(
            WatchedWallet.address.in_(normalized)
        )
    )
    return {
        str(address).lower(): str(label) for address, label in result.all() if address and label
    }


async def reset_paper_trading_account_balance(
    session: AsyncSession,
    *,
    account_key: str,
    settings: Settings,
) -> PaperTradingAccount:
    await sync_paper_trading_accounts(session, settings=settings)
    account = await lock_paper_account(session, account_key=account_key)
    if account is None:
        raise PaperAccountResetNotFoundError("Paper account was not found.")
    if account.enabled:
        raise PaperAccountResetUnavailableError(
            "Stop the paper account before resetting its balance."
        )
    open_positions = await session.scalar(
        select(func.count(PaperPosition.id)).where(PaperPosition.account_key == account.key)
    )
    if int(open_positions or 0) > 0:
        raise PaperAccountResetUnavailableError(
            "Close all paper positions before resetting the account balance."
        )

    previous_balance = account.cash_balance_usd
    previous_equity = account.equity_usd

    account_config = next(
        (config for config in settings.paper_copy_accounts if config.key == account_key),
        None,
    )
    if account_config is not None:
        config_payload = account_config.model_dump(mode="json")
        account.label = account_config.label
        account.starting_balance_usd = account_config.starting_balance_usd
        account.config_payload = config_payload

    await cancel_pending_account_openings(session, account)
    account.valuation_issue = None
    account.valuation_issue_since = None
    account.last_marked_at = None
    account.last_marked_equity_usd = None
    account.cash_balance_usd = account.starting_balance_usd
    account.equity_usd = account.starting_balance_usd
    account.realized_pnl_usd = ZERO
    account.fee_usd = ZERO
    account.funding_usd = ZERO
    account.peak_equity_usd = None
    account.daily_loss_reset_at = None
    account.weekly_loss_reset_at = None
    account.drawdown_reset_at = None
    account.balance_reset_at = datetime.now(UTC)
    account.balance_epoch += 1
    account.ledger_blocked_at = None
    clear_paper_account_exit_only(account)
    await boundary(
        session,
        account,
        account.policy_fingerprint,
        account.balance_reset_at,
        settings.trading_copy_market_price_cache_stale_seconds,
    )
    # Loss limits restart from the new balance.
    await session.execute(
        delete(PaperAccountEquitySnapshot).where(
            PaperAccountEquitySnapshot.account_key == account.key
        )
    )
    session.add(
        AuditLog(
            actor="dashboard",
            action="paper_account.balance_reset",
            payload={
                "accountKey": account.key,
                "previousCashBalanceUsd": str(previous_balance),
                "previousEquityUsd": str(previous_equity),
                "startingBalanceUsd": str(account.starting_balance_usd),
            },
        )
    )
    await sync_paper_trading_account_mirrors(
        session,
        accounts=[account],
        network=settings.hyperliquid_network,
    )
    return account


async def cancel_pending_account_openings(
    session: AsyncSession, account: PaperTradingAccount
) -> None:
    if account.experiment_rules:
        await session.execute(
            update(PaperCopyFill)
            .where(
                PaperCopyFill.account_key == account.key,
                PaperCopyFill.pending_entry_until.is_not(None),
            )
            .values(pending_entry_until=None)
        )


async def set_paper_trading_account_enabled(
    session: AsyncSession,
    *,
    account_key: str,
    enabled: bool,
    settings: Settings,
    now: datetime | None = None,
) -> PaperTradingAccount:
    await sync_paper_trading_accounts(session, settings=settings)
    account = await lock_paper_account(session, account_key=account_key)
    if account is None:
        raise PaperAccountControlNotFoundError("Paper account was not found.")

    return await change_locked_account_enabled(
        session, account, enabled=enabled, settings=settings, now=now
    )


async def change_locked_account_enabled(
    session: AsyncSession,
    account: PaperTradingAccount,
    *,
    enabled: bool,
    settings: Settings,
    now: datetime | None = None,
) -> PaperTradingAccount:
    """Apply the normal controls to one locked, identity-checked paper account."""
    resolved_now = now or datetime.now(UTC)
    if (
        enabled
        and account.exit_only_reason == HARD_STOP_RULE
        and await session.scalar(
            select(PaperPosition.id).where(PaperPosition.account_key == account.key).limit(1)
        )
    ):
        raise PaperAccountControlError("Hard stop is still closing positions.")
    if enabled and (not account.enabled or account.exit_only_at is not None):
        # A start is a fresh baseline, as for live: what the sources did while
        # the account was stopped is never entered afterwards.
        account.copy_started_at = resolved_now
    if not enabled:
        await cancel_pending_account_openings(session, account)
    account.enabled = enabled
    if not enabled and account.exit_only_reason == DAILY_LOSS_RULE:
        # The 24 hour pause belongs to a running account; a stop replaces it.
        clear_paper_account_exit_only(account)
    if enabled:
        # Starting the account again lifts a tripped loss limit, as for live accounts.
        clear_paper_account_exit_only(account)
        await restart_breached_paper_loss_limits(
            session,
            account=account,
            settings=settings,
            now=resolved_now,
        )
    await sync_paper_trading_account_mirrors(
        session,
        accounts=[account],
        network=settings.hyperliquid_network,
    )
    return account


async def load_copy_source_allocations(
    session: AsyncSession,
    *,
    settings: Settings,
    history: list[dict[str, Any]] | None = None,
) -> list[CopySourceAllocation]:
    ranked_pool = (
        select(
            WatchedWallet.address.label("address"),
            WalletScore.score.label("score"),
            WalletScore.history_run_id,
            WalletScore.current_drawdown_status.label("current_drawdown_status"),
            WalletScore.typical_hold_hours.label("typical_hold_hours"),
            func.row_number()
            .over(
                order_by=(
                    WalletScore.score.desc(),
                    WalletScore.updated_at.desc(),
                    WatchedWallet.address.asc(),
                )
            )
            .label("pool_rank"),
        )
        .join(WalletScore, WalletScore.wallet_address == WatchedWallet.address)
        .where(
            WatchedWallet.enabled.is_(True),
            WatchedWallet.polling_tier != "cooldown",
            WalletScore.score > ZERO,
        )
        .cte("paper_ranked_pool")
    )
    candidate_filters = []
    if settings.scoring_current_drawdown_enabled:
        candidate_filters.append(ranked_pool.c.current_drawdown_status == "ok")
        # The same check keeps the stored account mode fresh, so it is only trusted with it.
        candidate_filters.append(
            or_(
                WatchedWallet.user_abstraction.is_(None),
                func.lower(WatchedWallet.user_abstraction).in_(COPYABLE_MODES),
            )
        )
    if settings.trading_copy_min_source_score > ZERO:
        candidate_filters.append(ranked_pool.c.score >= settings.trading_copy_min_source_score)
    candidate_result = await session.execute(
        select(
            ranked_pool.c.address,
            ranked_pool.c.history_run_id,
            ranked_pool.c.score,
            ranked_pool.c.pool_rank,
            ranked_pool.c.typical_hold_hours,
            WatchedWallet.label.label("source_label"),
            # Set while the wallet is an active copy source.
            WatchedWallet.copy_eligibility_started_at.is_not(None).label("copied"),
        )
        .join(WatchedWallet, WatchedWallet.address == ranked_pool.c.address)
        .where(*candidate_filters)
        .order_by(ranked_pool.c.pool_rank.asc())
        .limit(
            max(settings.trading_copy_source_retain_rank, settings.trading_copy_top_wallet_count)
            if history is None
            else None
        )
    )
    eligible = list(candidate_result.mappings().all())
    if history is not None:
        history.extend(dict(row) for row in eligible)
    candidate_rows = select_copy_candidates(
        eligible,
        top_count=settings.trading_copy_top_wallet_count,
        retain_rank=settings.trading_copy_source_retain_rank,
    )
    open_sources = open_copy_source_select().subquery("open_copy_sources")
    open_source_result = await session.execute(
        select(
            open_sources.c.source_wallet,
            WatchedWallet.label.label("source_label"),
            WalletScore.score.label("score"),
            WalletScore.current_drawdown_status.label("current_drawdown_status"),
            WatchedWallet.enabled.label("wallet_enabled"),
            WatchedWallet.polling_tier.label("polling_tier"),
            WatchedWallet.user_abstraction.label("account_mode"),
            ranked_pool.c.pool_rank.label("pool_rank"),
            func.max(PaperCopyAllocation.allocation_pct).label("allocation_pct"),
        )
        .outerjoin(WatchedWallet, WatchedWallet.address == open_sources.c.source_wallet)
        .outerjoin(WalletScore, WalletScore.wallet_address == open_sources.c.source_wallet)
        .outerjoin(ranked_pool, ranked_pool.c.address == open_sources.c.source_wallet)
        .outerjoin(
            PaperCopyAllocation,
            PaperCopyAllocation.source_wallet == open_sources.c.source_wallet,
        )
        .group_by(
            open_sources.c.source_wallet,
            WatchedWallet.label,
            WalletScore.score,
            WalletScore.current_drawdown_status,
            WatchedWallet.enabled,
            WatchedWallet.polling_tier,
            WatchedWallet.user_abstraction,
            ranked_pool.c.pool_rank,
        )
        .order_by(
            ranked_pool.c.pool_rank.asc().nulls_last(),
            WalletScore.score.desc().nulls_last(),
            open_sources.c.source_wallet.asc(),
        )
    )
    open_source_rows = list(open_source_result.mappings().all())
    slot_sources = select_realtime_slot_sources(
        candidate_source_wallets=(str(row["address"]) for row in candidate_rows),
        retained_source_wallets=(str(row["source_wallet"]) for row in open_source_rows),
        max_realtime_slots=settings.max_realtime_wallets,
    )

    slot_source_set = set(slot_sources)
    allocations: list[CopySourceAllocation] = []
    allocation_pct = copy_allocation_pct(settings)
    for row in candidate_rows:
        source_wallet = str(row["address"]).lower()
        pool_rank = int(row["pool_rank"])
        has_realtime_slot = source_wallet in slot_source_set
        allocations.append(
            CopySourceAllocation(
                source_wallet=source_wallet,
                source_label=str(row["source_label"]) if row["source_label"] else None,
                rank=pool_rank,
                pool_rank=pool_rank,
                score=row["score"],
                allocation_pct=allocation_pct,
                active=has_realtime_slot,
                has_realtime_slot=has_realtime_slot,
                status_reason=(
                    "copy_candidate" if has_realtime_slot else "waiting_for_realtime_slot"
                ),
                typical_hold_hours=row["typical_hold_hours"],
            )
        )
    allocation_sources = {allocation.source_wallet for allocation in allocations}
    retained_rank = settings.trading_copy_top_wallet_count + 1
    for row in open_source_rows:
        source_wallet = str(row["source_wallet"]).lower()
        if not source_wallet or source_wallet in allocation_sources:
            continue
        retained_allocation_pct = decimal_or_none(row["allocation_pct"])
        retained_pool_rank = int_or_none(row["pool_rank"])
        has_realtime_slot = source_wallet in slot_source_set
        allocations.append(
            CopySourceAllocation(
                source_wallet=source_wallet,
                source_label=str(row["source_label"]) if row["source_label"] else None,
                rank=retained_pool_rank or retained_rank,
                pool_rank=retained_pool_rank,
                score=row["score"],
                allocation_pct=(
                    retained_allocation_pct
                    if retained_allocation_pct is not None and retained_allocation_pct > ZERO
                    else copy_allocation_pct(settings)
                ),
                active=False,
                has_realtime_slot=has_realtime_slot,
                status_reason=paper_retained_status_reason(
                    row,
                    settings=settings,
                    has_realtime_slot=has_realtime_slot,
                ),
            )
        )
        retained_rank += 1
        allocation_sources.add(source_wallet)
    return allocations


def select_copy_candidates[RowT: Mapping[Any, Any]](
    eligible_rows: Sequence[RowT],
    *,
    top_count: int,
    retain_rank: int,
) -> list[RowT]:
    """Pick the copy sources from the eligible wallets, best rank first.

    Wallets that are already copied keep their place while they rank within
    `retain_rank` among the eligible wallets. The places they leave go to the
    best ranked other wallets, which therefore always come from the top
    `top_count`. Without that margin the last places would change hands every
    time two neighbouring scores swap.
    """

    kept = [row for row in eligible_rows[:retain_rank] if row["copied"]][:top_count]
    kept_addresses = {row["address"] for row in kept}
    newcomers = [row for row in eligible_rows if row["address"] not in kept_addresses]
    selected = [*kept, *newcomers[: top_count - len(kept)]]
    return sorted(selected, key=lambda row: row["pool_rank"])


def paper_retained_status_reason(
    row: Any,
    *,
    settings: Settings,
    has_realtime_slot: bool,
) -> str:
    score = decimal_or_none(row["score"])
    pool_rank = int_or_none(row["pool_rank"])
    if row["wallet_enabled"] is not True:
        return "wallet_disabled_or_missing"
    if row["polling_tier"] == "cooldown":
        return "wallet_cooldown"
    if score is None:
        return "score_unavailable"
    if score <= ZERO:
        return "score_not_positive"
    if settings.scoring_current_drawdown_enabled:
        if row["current_drawdown_status"] != "ok":
            return "current_drawdown_blocked"
        if source_mode_blocks_copying(row["account_mode"]):
            return "source_account_mode_unsupported"
    if score < settings.trading_copy_min_source_score:
        return "score_below_copy_minimum"
    if pool_rank is not None and pool_rank > settings.trading_copy_top_wallet_count:
        return "outside_copy_top_wallet_count"
    if not has_realtime_slot:
        return "waiting_for_realtime_slot"
    return "existing_exposure_only"


async def lock_paper_account(
    session: AsyncSession, *, account_key: str
) -> PaperTradingAccount | None:
    return await session.scalar(
        select(PaperTradingAccount)
        .where(PaperTradingAccount.key == account_key, PaperTradingAccount.archived_at.is_(None))
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def paper_source_account_filter(source_wallet: str) -> ColumnElement[bool]:
    open_exposure_exists = (
        select(PaperPosition.id)
        .where(
            PaperPosition.account_key == PaperTradingAccount.key,
            PaperPosition.source_wallet == source_wallet.lower(),
        )
        .exists()
    )
    return and_(
        PaperTradingAccount.archived_at.is_(None),
        or_(PaperTradingAccount.enabled.is_(True), open_exposure_exists),
    )


async def lock_paper_accounts_for_source_copy(
    session: AsyncSession,
    *,
    source_wallet: str,
) -> list[PaperTradingAccount]:
    # A lock alone leaves older ORM values in a reused session.
    stmt = (
        select(PaperTradingAccount)
        .where(paper_source_account_filter(source_wallet))
        .order_by(PaperTradingAccount.key.asc())
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def apply_paper_fill_part(
    session: AsyncSession,
    *,
    account: PaperTradingAccount,
    allocation: CopySourceAllocation,
    fill: dict[str, Any],
    part: SourceFillPart,
    source_perp_equity: Decimal,
    source_leverages: dict[str, Decimal],
    market_prices: ExecutionMarketPrices,
    settings: Settings,
    first_observed_at: datetime | None,
    source_account_state: SourceAccountState | None = None,
    order_book: OrderBook | None = None,
    mark_prices: dict[str, Decimal] | None = None,
    risk_quotes: dict[str, RiskQuote] | None = None,
    fee_terms: Mapping[str, MarketFeeTerms] | None = None,
    retrying: bool = False,
    known_flat: bool = False,
) -> CopyBatchResult:
    source_fill_id = str(fill.get("externalFillId") or "")
    if not source_fill_id:
        return CopyBatchResult(skipped_fills=1)
    page: DecisionPage | None = fill.get("_decision_page")
    key = (account.key, source_fill_id, part.sequence_index)
    if page and key in page.recorded and key not in page.retries:
        return CopyBatchResult()
    existing_fill = None
    if page is None or key in page.retries:
        existing_fill = await load_paper_copy_fill(
            session,
            account_key=account.key,
            source_wallet=allocation.source_wallet,
            source_fill_id=source_fill_id,
            sequence_index=part.sequence_index,
        )
    fill = dict(fill, _retry_size=None, _retry_started_at=None, _first_observed=first_observed_at)
    if existing_fill is not None:
        if existing_fill.action == "reduce" and not retrying:
            return CopyBatchResult()
        if not can_retry_existing_paper_fill(existing_fill, part):
            return CopyBatchResult()
        if existing_fill.retry_position_id is None:
            return CopyBatchResult()
        fill = dict(
            fill,
            _exit_retry=True,
            _decision_page=None,
            _retry_started_at=existing_fill.retry_started_at,
            _retry_size=existing_fill.retry_size,
        )
        previous = (existing_fill.raw_payload or {}).get("diagnostics") or {}
        if previous.get("signalId"):
            fill["_signal_id"] = previous["signalId"]
        if existing_fill.action == "reduce":
            # Never replace a booked fill. The remainder is a new IOC attempt.
            fill["externalFillId"] = f"ioc-retry:{existing_fill.id}"
            existing_fill.retry_position_id = None
        else:
            await session.delete(existing_fill)
        await session.flush()

    if part.action in {"open", "flip_open"}:
        return await apply_open_part(
            session,
            account=account,
            allocation=allocation,
            fill=fill,
            part=part,
            source_perp_equity=source_perp_equity,
            source_leverages=source_leverages,
            market_prices=market_prices,
            settings=settings,
            first_observed_at=first_observed_at,
            source_account_state=source_account_state,
            order_book=order_book,
            mark_prices=mark_prices,
            risk_quotes=risk_quotes,
            fee_terms=fee_terms,
        )
    return await apply_close_part(
        session,
        known_flat=known_flat,
        account=account,
        allocation=allocation,
        fill=fill,
        part=part,
        source_account_state=source_account_state,
        source_perp_equity=source_perp_equity,
        source_leverages=source_leverages,
        market_prices=market_prices,
        settings=settings,
        order_book=order_book,
        fee_terms=fee_terms,
    )


async def apply_open_part(
    session: AsyncSession,
    *,
    account: PaperTradingAccount,
    allocation: CopySourceAllocation,
    fill: dict[str, Any],
    part: SourceFillPart,
    source_perp_equity: Decimal,
    source_leverages: dict[str, Decimal],
    market_prices: ExecutionMarketPrices,
    settings: Settings,
    first_observed_at: datetime | None,
    source_account_state: SourceAccountState | None = None,
    order_book: OrderBook | None = None,
    mark_prices: dict[str, Decimal] | None = None,
    risk_quotes: dict[str, RiskQuote] | None = None,
    fee_terms: Mapping[str, MarketFeeTerms] | None = None,
) -> CopyBatchResult:
    if "_part_clock" not in fill:
        fill = start_part(fill)
    clock: StageClock = fill["_part_clock"]
    clock.advance("positions")
    coin = str(fill.get("coin") or "")
    source_leverage = resolve_coin_decimal(source_leverages, coin)
    if source_leverage is not None and not source_leverage.is_finite():
        source_leverage = None

    async def skip(
        reason: str,
        execution_context: ExecutionContext | None = None,
        book_fill: IocFill | None = None,
    ) -> CopyBatchResult:
        return await record_skip(
            session,
            account=account,
            allocation=allocation,
            fill=fill,
            part=part,
            source_perp_equity=source_perp_equity,
            book_fill=book_fill,
            reason=PAPER_DECISION_REASONS.get(reason, reason),
            settings=settings,
            execution_context=execution_context,
            leverage=source_leverage,
        )

    if not account.enabled:
        return await skip("paper_account_disabled")
    if account.ledger_blocked_at is not None:
        return await skip("paper_cash_mismatch")
    # The same admission as live: the entry's age at its first observation.
    admission_reason = entry_admission_reason(
        fill,
        first_observed_at=first_observed_at,
        settings=settings,
    )
    if admission_reason is not None:
        return await skip(admission_reason)

    # The account is locked. Read one consistent portfolio for ownership and risk.
    inputs: LockedEntryInputs | None = fill.get("_entry_inputs")
    account_positions = inputs.positions if inputs else None
    if account_positions is None:
        account_positions = list(
            await session.scalars(
                select(PaperPosition)
                .where(PaperPosition.account_key == account.key)
                .order_by(PaperPosition.opened_at, PaperPosition.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        if inputs is not None:
            inputs.positions = account_positions
    else:
        # A newly opened position has its database id after the signal flush.
        account_positions.sort(key=lambda p: (p.opened_at, p.id))
    position = next(
        (
            p
            for p in account_positions
            if p.coin == coin and p.source_wallet == allocation.source_wallet
        ),
        None,
    )
    if position is not None and position.manual_close_requested_at is not None:
        return await skip("manual_close_pending")
    if part.action == "flip_open" and position is not None:
        return await skip("flip_close_pending")
    copy_position = (
        CopyPosition(side=position.side, size=position.size) if position is not None else None
    )
    experiment = account_experiment_rules(account)
    opening = None
    sizing_part = part
    if experiment and experiment.wait_for_minimum and position is None:
        opening = await advance_opening(
            session,
            account=account,
            source_wallet=allocation.source_wallet,
            fill=fill,
            part=part,
            state=source_account_state,
            settings=settings,
            activation=paper_copy_activation(account, source_selected_at=fill.get("_selected_at")),
        )
        if opening is None:
            return await skip("preexisting_source_position")
        sizing_part = replace(part, start_position=ZERO, source_size=opening.source_size)
    join_preexisting = experiment is not None and experiment.join_preexisting_on_add
    # A copy that joined its source late keeps copying adds by their own size.
    follow_fill_only = position is not None and position.joined_preexisting is True
    precheck_reason = entry_precheck(
        part=sizing_part,
        position=copy_position,
        allocation_active=allocation.active,
        source_price=decimal_or_zero(fill.get("price")),
        join_preexisting=join_preexisting,
        source_hold_blocked=(
            experiment is not None and experiment.blocks_source_hold(allocation.typical_hold_hours)
        ),
    )
    if precheck_reason is not None:
        return await skip(precheck_reason)
    source_margin_mode = (
        resolve_coin_margin_mode(source_account_state.margin_mode_by_coin, coin)
        if source_account_state is not None
        else None
    )
    if issue := entry_margin_issue(source_leverage, source_margin_mode):
        return await skip(issue)
    assert source_leverage is not None and source_margin_mode is not None
    margin_mode = position.margin_mode if position is not None else source_margin_mode
    other_source_positions = [
        p
        for p in account_positions
        if p.coin == coin
        and p.source_wallet != allocation.source_wallet
        and p.size > POSITION_EPSILON
    ]
    if other_source_positions and not (experiment and experiment.share_cross_market):
        return await skip("paper_market_reserved_by_other_source")
    shared_market_reason = paper_shared_market_reason(
        other_source_positions,
        side=part.side,
        margin_mode=margin_mode,
    )
    if shared_market_reason is not None:
        return await skip(shared_market_reason)
    leverage = paper_entry_leverage(
        source_leverage=source_leverage,
        position=position,
        other_source_positions=other_source_positions,
    )
    clock.advance("valuation")
    resolved_mark_prices = mark_prices or {}
    # Live sizes against the exchange's account value and position values, both at mark.
    ttl = settings.trading_copy_market_price_cache_stale_seconds
    required = {p.coin for p in account_positions} | {coin}

    def check_marks(quotes: dict[str, RiskQuote], stage: str) -> bool:
        now = datetime.now(UTC)
        issue = mark_issue(required, quotes, ttl, now)
        if issue is None:
            return True
        market, reason, message = issue
        fill["_valuation"] = valuation(reason, stage, market, quotes.get(market), now, ttl)
        valuation_gap(account, message, now)
        return False

    if risk_quotes is not None:
        if not check_marks(risk_quotes, "before_risk"):
            return await skip("paper_valuation_unavailable")
        token = risk_quotes[coin].collateral_token
        if (
            token is not None
            and source_account_state
            and token != source_account_state.collateral_token
        ):
            now = datetime.now(UTC)
            fill["_valuation"] = valuation(
                "collateral_mismatch", "before_risk", coin, risk_quotes[coin], now, ttl
            )
            valuation_gap(account, f"Collateral mismatch for {coin}", now)
            return await skip("paper_valuation_unavailable")
        resolved_mark_prices = fresh_marks(risk_quotes, ttl)
    missing: list[str] = []
    equity_usd = paper_marked_equity(
        account, account_positions, resolved_mark_prices, missing=missing
    )
    if equity_usd is None:
        now = datetime.now(UTC)
        if missing:
            fill["_valuation"] = valuation(
                "incomplete_equity",
                "equity",
                missing[0],
                (risk_quotes or {}).get(missing[0]),
                now,
                ttl,
            )
        valuation_gap(account, "Incomplete mark coverage", now)
        return await skip("paper_valuation_unavailable")
    clock.advance("risk")
    risk_reason = await paper_entry_risk_reason(
        session,
        account=account,
        source_wallet=allocation.source_wallet,
        mark_prices=resolved_mark_prices,
        settings=settings,
        equity_usd=equity_usd,
        account_positions=account_positions,
        missing=missing,
        inputs=inputs,
    )
    if missing:
        fill["_valuation"] = valuation(
            "incomplete_source",
            "risk",
            missing[0],
            (risk_quotes or {}).get(missing[0]),
            datetime.now(UTC),
            ttl,
        )
    if risk_reason is not None:
        return await skip(risk_reason)
    clock.advance("recheck")
    if risk_quotes is not None and not check_marks(risk_quotes, "after_risk"):
        return await skip("paper_valuation_unavailable")

    if risk_quotes is not None and settings.paper_copy_liquidation_enabled:
        due = liquidation_markets(
            [simulated_position(p, max_leverages={}) for p in account_positions],
            account.cash_balance_usd,
            resolved_mark_prices,
            {c: q.tiers for c, q in risk_quotes.items()},
        )
        if due:
            valuation_gap(account, f"Liquidation pending for {min(due)}", datetime.now(UTC))
            return await skip("paper_liquidation_pending")
    clock.advance("policy")
    decision = decide_entry(
        fill=fill,
        part=sizing_part,
        position=copy_position,
        allocation=allocation,
        experiment=experiment,
        account_equity_usd=equity_usd,
        source_equity_usd=source_perp_equity,
        source_leverage=leverage,
        market_prices=market_prices,
        exposure=paper_entry_exposure(
            account_positions,
            source_wallet=allocation.source_wallet,
            coin=coin,
            side=part.side,
            mark_prices=resolved_mark_prices,
        ),
        settings=settings,
        min_order_notional_usd=copy_min_order_notional_usd(settings),
        join_preexisting=join_preexisting,
        follow_fill_only=follow_fill_only,
        source_state=source_account_state,
        slippage_bps=paper_order_book_limit_bps(settings),
    )
    fill = dict(fill, _requested_size=decision.size)
    execution_context = decision.execution_context
    if decision.reason is not None or execution_context is None or decision.sizing is None:
        return await skip(decision.reason or "execution_price_unavailable", execution_context)
    clock.advance("sourceCheck")
    check = await check_committed_source(session, allocation.source_wallet, fill, part)
    if check.reason:
        return await skip(check.reason, execution_context)
    if risk_quotes is not None and not check_marks(risk_quotes, "after_source_check"):
        return await skip("paper_valuation_unavailable", execution_context)
    experiment_rule = JOIN_PREEXISTING_ON_ADD if decision.joined or follow_fill_only else None
    if opening:
        if reason := opening.blocked(part, execution_context.observed_price, settings):
            return await skip(reason, execution_context)
        if decision.sizing.rounded_up or decision.size > opening.source_size * (
            decision.allocation_usd / source_perp_equity
        ):
            return await record_skip(
                session,
                account=account,
                allocation=allocation,
                fill=fill,
                part=part,
                source_perp_equity=source_perp_equity,
                reason="waiting_for_minimum",
                settings=settings,
                execution_context=execution_context,
                leverage=leverage,
                pending=opening,
            )
        experiment_rule = WAIT_FOR_MINIMUM

    price = execution_context.execution_price
    paper_size = decision.size
    paper_decision(fill)
    if decision_expired(fill, settings):
        return await skip("decision_deadline_exceeded", execution_context)
    clock.advance("simulation")
    book_fill = await consume_paper_book(
        session,
        order_book,
        account_key=account.key,
        coin=coin,
        is_buy=trade_is_buy(side=part.side, reduce_only=False),
        size=paper_size,
        normalized_limit=price if decision.sizing_audit else None,
        locked_depth=inputs.depth if inputs is not None else None,
        observed_price=execution_context.observed_price,
        settings=settings,
    )
    if book_fill is None or book_fill.average_price is not None:
        fill["_executed_trace"] = paper_trace(fill, executed=True)
    clock.advance("record")
    if book_fill is not None:
        if book_fill.average_price is None:
            return await skip(
                "paper_book_unavailable" if book_fill.unavailable else "paper_ioc_unfilled",
                execution_context,
                book_fill=book_fill,
            )
        execution_context = replace(execution_context, execution_price=book_fill.average_price)
        paper_size = book_fill.filled_size
        price = book_fill.average_price
    notional_usd = paper_size * price
    margin_usd = margin_from_notional(notional_usd, leverage)
    min_order_adjustment = (
        PaperMinOrderAdjustment(
            original_notional_usd=decision.sizing.desired_notional_usd,
            adjusted_notional_usd=notional_usd,
            min_order_notional_usd=copy_min_order_notional_usd(settings),
        )
        if decision.sizing.rounded_up
        else None
    )
    if decision.sizing_audit and source_account_state:
        fee_terms = source_account_state.fee_terms
    fee = paper_fee_usd(notional_usd, coin=coin, fee_terms=fee_terms or {}, settings=settings)
    filled_at = fill_datetime(fill)
    action = decision.action
    trade_intent = build_copy_trade_intent(
        account_key=account.key,
        account_type="paper",
        source_wallet=allocation.source_wallet,
        source_fill_id=str(fill.get("externalFillId") or ""),
        sequence_index=part.sequence_index,
        coin=coin,
        action=parse_trade_action(action),
        side=part.side,
        size=paper_size,
        notional_usd=notional_usd,
        margin_usd=margin_usd,
        leverage=leverage,
        margin_mode=parse_margin_mode(margin_mode),
        limit_price=book_fill.limit_price if book_fill else price,
        source_price=execution_context.source_price,
        observed_price=execution_context.observed_price,
        price_drift_bps=execution_context.price_drift_bps,
        price_source=execution_context.price_source,
        allocation_pct=allocation.allocation_pct,
        allocation_usd=decision.allocation_usd,
        source_perp_equity_usd=source_perp_equity,
        source_exposure_pct=decision.source_exposure_pct,
        sizing_audit=executed_sizing(decision.sizing_audit, notional_usd, margin_usd),
        created_at=filled_at,
    )

    if position is None:
        position = PaperPosition(
            id=uuid4(),
            simulated_open_at=datetime.fromisoformat(fill["_executed_trace"]["simulatedAt"]),
            origin_policy=copy_policy_stamp(
                settings, account_experiment_rules(account)
            ).fingerprint,
            account_key=account.key,
            source_wallet=allocation.source_wallet,
            coin=coin,
            side=part.side,
            size=paper_size,
            entry_price=price,
            notional_usd=notional_usd,
            leverage=leverage,
            margin_usd=margin_usd,
            margin_mode=margin_mode,
            fee_usd=fee,
            opened_at=filled_at,
            joined_preexisting=decision.joined,
        )
        session.add(position)
        if inputs is not None:
            account_positions.append(position)
    else:
        previous_notional = position.notional_usd
        previous_margin = position.margin_usd
        next_size = position.size + paper_size
        position.entry_price = weighted_average_price(
            position.entry_price,
            position.size,
            price,
            paper_size,
        )
        position.size = next_size
        position.notional_usd = previous_notional + notional_usd
        position.margin_usd = previous_margin + margin_usd
        position.leverage = effective_leverage(
            notional_usd=position.notional_usd,
            margin_usd=position.margin_usd,
            fallback=leverage,
        )
        position.fee_usd += fee

    apply_account_fee(account, fee)
    # Entries change realized source results only by their fees. Unrealized
    # loss always uses the current locked positions and marks.
    if inputs is not None and fee != ZERO:
        inputs.amounts = None
    detail = dict(fill, _origin=position.origin_policy, _position_id=position.id)
    if other_source_positions:
        # Capture exposure at the decision mark before another fill changes it.
        shared = [position, *other_source_positions]
        detail["_shared_market"] = {
            "marginUsd": str(sum(p.margin_usd for p in shared)),
            "grossUsd": str(sum(p.size for p in shared) * resolved_mark_prices[coin]),
        }
    session.add(
        paper_copy_fill(
            account=account,
            allocation=allocation,
            fill=detail,
            part=part,
            action=action,
            price=price,
            size=paper_size,
            notional_usd=notional_usd,
            leverage=leverage,
            margin_usd=margin_usd,
            fee_usd=fee,
            realized_pnl_usd=ZERO,
            source_perp_equity=source_perp_equity,
            allocation_usd=decision.allocation_usd,
            settings=settings,
            execution_context=execution_context,
            trade_intent=trade_intent,
            min_order_adjustment=min_order_adjustment,
            book_fill=book_fill,
            experiment_rule=experiment_rule,
        )
    )
    return CopyBatchResult(processed_fills=1, accounts_updated=1, fee_usd=fee)


async def apply_close_part(
    session: AsyncSession,
    *,
    known_flat: bool = False,
    account: PaperTradingAccount,
    allocation: CopySourceAllocation,
    fill: dict[str, Any],
    part: SourceFillPart,
    source_perp_equity: Decimal,
    source_leverages: dict[str, Decimal],
    market_prices: ExecutionMarketPrices,
    settings: Settings,
    source_account_state: SourceAccountState | None = None,
    order_book: OrderBook | None = None,
    fee_terms: Mapping[str, MarketFeeTerms] | None = None,
) -> CopyBatchResult:
    if "_part_clock" not in fill:
        fill = start_part(fill)
    clock: StageClock = fill["_part_clock"]
    clock.advance("positions")
    coin = str(fill.get("coin") or "")
    rules = account_experiment_rules(account)
    if rules and rules.wait_for_minimum:
        await advance_opening(
            session,
            account=account,
            source_wallet=allocation.source_wallet,
            fill=fill,
            part=part,
            state=None,
            settings=settings,
            activation=None,
        )
    exits: LockedExitInputs | None = fill.get("_exit_inputs")
    key = (account.key, coin)
    if known_flat:
        position = None
    elif exits is not None and key in exits.positions:
        position = exits.positions[key]
    else:
        position = await load_paper_position(
            session,
            account_key=account.key,
            source_wallet=allocation.source_wallet,
            coin=coin,
        )
        if exits is not None:
            exits.positions[key] = position
    leverage = (
        safe_leverage(position.leverage)
        if position is not None
        else leverage_for_fill(fill=fill, source_leverages=source_leverages)
    )

    async def skip(
        reason: str,
        execution_context: ExecutionContext | None = None,
        requested_close_size: Decimal | None = None,
        book_fill: IocFill | None = None,
    ) -> CopyBatchResult:
        if exits is not None and position is not None:
            exits.reserved.pop(position.id, None)
        return await record_skip(
            session,
            account=account,
            allocation=allocation,
            fill=fill,
            part=part,
            source_perp_equity=source_perp_equity,
            book_fill=book_fill,
            reason=PAPER_DECISION_REASONS.get(reason, reason),
            settings=settings,
            execution_context=execution_context,
            leverage=leverage,
            requested_close_size=requested_close_size,
        )

    if decimal_or_zero(fill.get("price")) <= ZERO:
        return await skip("invalid_price")
    min_order_notional = copy_min_order_notional_usd(settings)
    retry_size = fill.get("_retry_size")
    available = position.size if position else ZERO
    if position and retry_size is None:
        reserved = exits.reserved.get(position.id) if exits else None
        if reserved is None:
            reserved = (
                await session.scalar(
                    select(func.sum(PaperCopyFill.retry_size)).where(
                        PaperCopyFill.retry_position_id == position.id
                    )
                )
                or ZERO
            )
            if exits is not None:
                exits.reserved[position.id] = reserved
        available = max(ZERO, available - reserved)
    if retry_size is not None:
        available = min(available, retry_size)
    clock.advance("policy")
    decision = decide_close(
        fill=fill,
        part=replace(part, close_ratio=ONE) if retry_size is not None else part,
        position=(
            CopyPosition(side=position.side, size=position.size) if position is not None else None
        ),
        available_size=available,
        # A recorded residual is an exact debt even below the usual sizing tolerance.
        size_epsilon=ZERO if retry_size is not None else POSITION_EPSILON,
        source_account_state=source_account_state,
        market_prices=market_prices,
        settings=settings,
        min_order_notional_usd=min_order_notional,
        slippage_bps=paper_order_book_limit_bps(settings),
    )
    aggregated_skips: list[PaperCopyFill] = []
    if decision.needs_aggregation and position is not None and retry_size is None:
        aggregated_skips = await load_paper_below_min_close_skips(
            session,
            account_key=account.key,
            source_wallet=allocation.source_wallet,
            coin=coin,
            side=part.side,
            since=position.opened_at,
        )
        decision = aggregate_below_min_close(
            decision,
            previous_skipped_size=sum(
                (paper_requested_close_size(item) for item in aggregated_skips),
                ZERO,
            ),
            available_size=available,
            min_order_notional_usd=min_order_notional,
        )
    execution_context = decision.execution_context
    if decision.reason is not None or execution_context is None or position is None:
        return await skip(
            decision.reason or "execution_price_unavailable",
            execution_context,
            requested_close_size=decision.close_size if decision.close_size > ZERO else None,
        )

    price = execution_context.execution_price
    close_size = decision.close_size
    fill = dict(fill, _requested_size=close_size)
    paper_decision(fill)
    clock.advance("simulation")
    book_fill = await consume_paper_book(
        session,
        order_book,
        account_key=account.key,
        coin=coin,
        is_buy=trade_is_buy(side=part.side, reduce_only=True),
        size=close_size,
        locked_depth=exits.depth if exits else None,
        observed_price=execution_context.observed_price,
        settings=settings,
    )
    if book_fill is None or book_fill.average_price is not None:
        fill["_executed_trace"] = paper_trace(fill, executed=True)
    clock.advance("record")
    if book_fill is not None:
        if book_fill.average_price is None:
            return await skip(
                "paper_book_unavailable" if book_fill.unavailable else "paper_ioc_unfilled",
                execution_context,
                requested_close_size=close_size,
                book_fill=book_fill,
            )
        execution_context = replace(execution_context, execution_price=book_fill.average_price)
        close_size = book_fill.filled_size
        price = book_fill.average_price
    notional_usd = close_size * price
    margin_usd = margin_from_notional(notional_usd, leverage)
    source_exposure_pct = (
        part.source_notional_usd / source_perp_equity if source_perp_equity > ZERO else None
    )
    realized_pnl = realized_pnl_for_close(
        side=position.side,
        entry_price=position.entry_price,
        exit_price=price,
        size=close_size,
    )
    fee = paper_fee_usd(notional_usd, coin=coin, fee_terms=fee_terms or {}, settings=settings)
    allocation_usd = max(account.equity_usd, ZERO) * allocation.allocation_pct
    filled_at = fill_datetime(fill)
    opened_at = position.opened_at
    remaining_size = await reduce_paper_position(
        session, position, close_size=close_size, realized_pnl=realized_pnl, fee=fee
    )
    if exits is not None:
        if not remaining_size:
            exits.positions[key] = None
        if book_fill and book_fill.partial:
            exits.reserved.pop(position.id, None)
    action = (
        "reduce" if remaining_size else ("flip_close" if part.action == "flip_close" else "close")
    )

    trade_intent = build_copy_trade_intent(
        account_key=account.key,
        account_type="paper",
        source_wallet=allocation.source_wallet,
        source_fill_id=str(fill.get("externalFillId") or ""),
        sequence_index=part.sequence_index,
        coin=coin,
        action=parse_trade_action(action),
        side=part.side,
        size=close_size,
        notional_usd=notional_usd,
        margin_usd=margin_usd,
        leverage=leverage,
        margin_mode="isolated" if position.margin_mode == "isolated" else "cross",
        limit_price=book_fill.limit_price if book_fill else price,
        source_price=execution_context.source_price,
        observed_price=execution_context.observed_price,
        price_drift_bps=execution_context.price_drift_bps,
        price_source=execution_context.price_source,
        allocation_pct=allocation.allocation_pct,
        allocation_usd=allocation_usd,
        source_perp_equity_usd=source_perp_equity if source_perp_equity > ZERO else None,
        source_exposure_pct=source_exposure_pct,
        created_at=filled_at,
    )
    apply_account_realized_result(account, pnl_usd=realized_pnl, fee_usd=fee)
    close_fill = paper_copy_fill(
        account=account,
        allocation=allocation,
        fill=dict(fill, _origin=position.origin_policy, _position_id=position.id),
        part=part,
        action=action,
        price=price,
        size=close_size,
        notional_usd=notional_usd,
        leverage=leverage,
        margin_usd=margin_usd,
        fee_usd=fee,
        realized_pnl_usd=realized_pnl,
        source_perp_equity=source_perp_equity,
        allocation_usd=allocation_usd,
        settings=settings,
        execution_context=execution_context,
        trade_intent=trade_intent,
        opened_at=opened_at,
        book_fill=book_fill,
    )
    if book_fill and book_fill.partial and remaining_size > ZERO:
        close_fill.retry_position_id = position.id
        close_fill.retry_size = min(book_fill.residual, remaining_size)
        close_fill.retry_started_at = fill.get("_retry_started_at") or datetime.now(UTC)
    session.add(close_fill)
    if decision.aggregated:
        mark_paper_close_skips_aggregated(aggregated_skips, into=close_fill)
    return CopyBatchResult(
        processed_fills=1,
        pending_closes=int(close_fill.retry_position_id is not None),
        accounts_updated=1,
        realized_pnl_usd=realized_pnl,
        fee_usd=fee,
    )


async def lock_source_with_books(
    session: AsyncSession,
    *,
    client: HyperliquidClient,
    source_wallet: str,
    coins: set[str],
    settings: Settings,
    risk_quotes: dict[str, RiskQuote] | None = None,
    quote_cache: QuoteCache | None = None,
    entry_only: bool = False,
) -> tuple[list[PaperTradingAccount], dict[str, OrderBook]]:
    """Refresh once outside the locks, then re-read all mutable inventory."""
    books = await load_paper_order_books(client, coins=coins, settings=settings) if coins else {}
    for attempt in range(2):
        await lock_paper_source_mutation(session, source_wallet=source_wallet)
        accounts = await lock_paper_accounts_for_source_copy(session, source_wallet=source_wallet)
        if attempt or not accounts:
            break
        # Another source may have opened a market during pricing. Never add
        # a wait for missing marks to a page that also carries exits.
        required: set[str] = set()
        if entry_only:
            held = await session.scalars(
                select(PaperPosition.coin)
                .where(PaperPosition.account_key.in_([account.key for account in accounts]))
                .distinct()
            )
            required = coins.union(held)
        now = datetime.now(UTC)
        ttl = settings.trading_copy_market_price_cache_stale_seconds
        expired = {coin for coin, book in books.items() if not current_book(book, settings, now)}
        quotes = risk_quotes or {}
        stale = {
            coin
            for coin in (required if entry_only else quotes.keys())
            if (q := quotes.get(coin)) is None
            or (entry_only and q.mark is None)
            or not q.fresh(now, ttl)
        }
        if not expired and not stale:
            break
        await session.commit()
        if stale and quote_cache is not None and risk_quotes is not None:
            # Keep failed refreshes stale so admission still rejects them.
            risk_quotes.update(await quote_cache.fetch(client, stale, ttl))
            expired.update(
                coin
                for coin, book in books.items()
                if not current_book(book, settings, datetime.now(UTC))
            )
        if expired:
            books = {coin: book for coin, book in books.items() if coin not in expired}
            books.update(await load_paper_order_books(client, coins=expired, settings=settings))
    return accounts, books


async def load_paper_below_min_close_skips(
    session: AsyncSession,
    *,
    account_key: str,
    source_wallet: str,
    coin: str,
    side: str,
    since: datetime,
) -> list[PaperCopyFill]:
    """Partial closes skipped below the minimum order since the position opened."""

    result = await session.scalars(
        select(PaperCopyFill)
        .where(
            PaperCopyFill.account_key == account_key,
            PaperCopyFill.source_wallet == source_wallet,
            PaperCopyFill.coin == coin,
            PaperCopyFill.side == side,
            PaperCopyFill.action == "skip",
            PaperCopyFill.skipped_reason == CLOSE_BELOW_MIN_ORDER,
            PaperCopyFill.filled_at >= since,
        )
        .order_by(PaperCopyFill.filled_at.asc())
    )
    return list(result.all())


def paper_requested_close_size(fill: PaperCopyFill) -> Decimal:
    payload = fill.raw_payload if isinstance(fill.raw_payload, dict) else {}
    return max(decimal_or_zero(payload.get("requestedCloseSize")), ZERO)


def mark_paper_close_skips_aggregated(
    skips: list[PaperCopyFill],
    *,
    into: PaperCopyFill,
) -> None:
    for skipped in skips:
        payload = dict(skipped.raw_payload) if isinstance(skipped.raw_payload, dict) else {}
        skipped.skipped_reason = PAPER_CLOSE_AGGREGATED_REASON
        skipped.raw_payload = {
            **payload,
            "aggregatedInto": {
                "sourceFillId": into.source_fill_id,
                "sequenceIndex": into.sequence_index,
            },
        }


async def record_batch_skip(
    session: AsyncSession,
    *,
    accounts: list[PaperTradingAccount],
    allocation: CopySourceAllocation,
    fills: list[dict[str, Any]],
    reason: str,
    settings: Settings,
) -> CopyBatchResult:
    skipped = 0
    for fill in fills:
        result = await record_skip_for_accounts(
            session,
            accounts=accounts,
            allocation=allocation,
            fill=fill,
            reason=reason,
            settings=settings,
        )
        skipped += result.skipped_fills
    return CopyBatchResult(skipped_fills=skipped)


def start_part(fill: dict[str, Any], scope_ms: float | None = None) -> dict[str, Any]:
    start = fill.get("_batch_start")
    return dict(
        fill,
        _scope_ms=scope_ms,
        _valuation=None,
        _part_clock=StageClock("admission"),
        _part_offset=(monotonic_ns() - start) / 1e6 if start is not None else None,
    )


async def record_skip_for_accounts(
    session: AsyncSession,
    *,
    accounts: list[PaperTradingAccount],
    allocation: CopySourceAllocation,
    fill: dict[str, Any],
    reason: str,
    settings: Settings,
) -> CopyBatchResult:
    batch_result = CopyBatchResult()
    part = SourceFillPart(
        action="skip",
        side=side_from_fill_direction(raw_json_from_fill(fill).get("dir")),
        source_size=decimal_or_zero(fill.get("size")),
        source_notional_usd=decimal_or_zero(fill.get("notionalUsd")),
        sequence_index=0,
    )
    for account in accounts:
        result = await record_skip(
            session,
            account=account,
            allocation=allocation,
            fill=start_part(fill),
            part=part,
            source_perp_equity=ZERO,
            reason=reason,
            settings=settings,
        )
        batch_result = combine_batch_results(batch_result, result)
    return batch_result


async def record_skip(
    session: AsyncSession,
    *,
    account: PaperTradingAccount,
    allocation: CopySourceAllocation,
    fill: dict[str, Any],
    part: SourceFillPart,
    source_perp_equity: Decimal,
    reason: str,
    settings: Settings,
    execution_context: ExecutionContext | None = None,
    leverage: Decimal | None = None,
    requested_close_size: Decimal | None = None,
    book_fill: IocFill | None = None,
    pending: Opening | None = None,
) -> CopyBatchResult:
    clock: StageClock | None = fill.get("_part_clock")
    if clock:
        clock.advance("skipRecord")
    source_fill_id = str(fill.get("externalFillId") or "")
    if not source_fill_id:
        return CopyBatchResult(skipped_fills=1)
    page: DecisionPage | None = fill.get("_decision_page")
    if page is not None:
        if (account.key, source_fill_id, part.sequence_index) in page.recorded:
            return CopyBatchResult()
    elif await paper_fill_exists(
        session,
        account_key=account.key,
        source_wallet=allocation.source_wallet,
        source_fill_id=source_fill_id,
        sequence_index=part.sequence_index,
    ):
        return CopyBatchResult()

    allocation_usd = max(account.equity_usd, ZERO) * allocation.allocation_pct
    rules = account_experiment_rules(account)
    if pending is None and rules and rules.wait_for_minimum:
        await session.execute(
            update(PaperCopyFill)
            .where(
                PaperCopyFill.account_key == account.key,
                PaperCopyFill.source_wallet == allocation.source_wallet,
                PaperCopyFill.coin == str(fill.get("coin") or ""),
                PaperCopyFill.pending_entry_until.is_not(None),
            )
            .values(pending_entry_until=None)
        )
    skipped_fill = paper_copy_fill(
        account=account,
        allocation=allocation,
        fill=fill,
        part=part,
        action="skip",
        price=decimal_or_none(fill.get("price")),
        size=None,
        notional_usd=None,
        leverage=leverage,
        margin_usd=None,
        fee_usd=ZERO,
        realized_pnl_usd=ZERO,
        source_perp_equity=source_perp_equity,
        allocation_usd=allocation_usd,
        settings=settings,
        skipped_reason=reason,
        book_fill=book_fill,
        execution_context=execution_context,
    )
    if pending:
        skipped_fill.pending_entry_until = pending.expires
        skipped_fill.raw_payload = {
            **(skipped_fill.raw_payload or {}),
            "pendingEntry": pending.payload(),
        }
    if requested_close_size is not None:
        skipped_fill.raw_payload = {
            **(skipped_fill.raw_payload or {}),
            "requestedCloseSize": str(requested_close_size),
            "requestedSize": str(requested_close_size),
        }
    if reason in RETRIABLE_EXIT_SKIP_REASONS and part.action in {"close", "flip_close", "reduce"}:
        position = await load_paper_position(
            session,
            account_key=account.key,
            source_wallet=allocation.source_wallet,
            coin=str(fill.get("coin") or ""),
        )
        if position is not None and position.side == part.side:
            skipped_fill.retry_position_id = position.id
            skipped_fill.retry_size = requested_close_size or fill.get("_retry_size")
            skipped_fill.retry_started_at = fill.get("_retry_started_at") or datetime.now(UTC)
    session.add(skipped_fill)
    if fill.get("_followups") is not None and part.action in {"open", "flip_open"}:
        fill["_followups"].append(skipped_fill)
    return CopyBatchResult(
        skipped_fills=1,
        skip_reasons={reason: 1},
        pending_closes=int(skipped_fill.retry_position_id is not None),
    )


def paper_copy_fill(
    *,
    account: PaperTradingAccount,
    allocation: CopySourceAllocation,
    fill: dict[str, Any],
    part: SourceFillPart,
    action: str,
    price: Decimal | None,
    size: Decimal | None,
    notional_usd: Decimal | None,
    leverage: Decimal | None,
    margin_usd: Decimal | None,
    fee_usd: Decimal,
    realized_pnl_usd: Decimal,
    source_perp_equity: Decimal,
    allocation_usd: Decimal,
    settings: Settings,
    skipped_reason: str | None = None,
    execution_context: ExecutionContext | None = None,
    trade_intent: TradeIntent | None = None,
    min_order_adjustment: PaperMinOrderAdjustment | None = None,
    opened_at: datetime | None = None,
    book_fill: IocFill | None = None,
    experiment_rule: str | None = None,
) -> PaperCopyFill:
    source_exposure_pct = (
        part.source_notional_usd / source_perp_equity if source_perp_equity > ZERO else None
    )
    stamp = copy_policy_stamp(settings, account_experiment_rules(account))
    if "_signal_id" not in fill and "_part_clock" in fill:
        fill = dict(
            fill,
            _signal_id=signal_id(allocation.source_wallet, str(fill.get("externalFillId") or "")),
        )
    depth = fill.get("_depth")
    activation = paper_copy_activation(account, source_selected_at=fill.get("_selected_at"))
    return PaperCopyFill(
        id=uuid4() if fill.get("_transaction_at") else None,
        created_at=fill.get("_transaction_at"),
        account_key=account.key,
        source_wallet=allocation.source_wallet,
        source_fill_id=str(fill.get("externalFillId") or ""),
        balance_epoch=account.balance_epoch,
        activation_at=activation,
        sequence_index=part.sequence_index,
        coin=str(fill.get("coin") or ""),
        action=action,
        planned_action=planned_copy_action(part.action),
        side=part.side,
        price=price,
        size=size,
        notional_usd=notional_usd,
        leverage=leverage,
        margin_usd=margin_usd,
        fee_usd=fee_usd,
        realized_pnl_usd=realized_pnl_usd,
        source_price=decimal_or_none(fill.get("price")),
        source_size=part.source_size,
        source_notional_usd=part.source_notional_usd,
        source_perp_equity_usd=source_perp_equity if source_perp_equity > ZERO else None,
        source_exposure_pct=source_exposure_pct,
        allocation_pct=allocation.allocation_pct,
        allocation_usd=allocation_usd,
        skipped_reason=skipped_reason,
        filled_at=fill_datetime(fill),
        raw_payload={
            "diagnostics": diagnostics(fill),
            "trace": fill.get("_executed_trace") or paper_trace(fill, executed=action != "skip"),
            "originPolicy": fill.get("_origin"),
            **({"positionId": str(fill["_position_id"])} if fill.get("_position_id") else {}),
            **({"sharedMarket": fill["_shared_market"]} if fill.get("_shared_market") else {}),
            "research": {
                **(
                    {
                        "sequence": part.sequence_index,
                        "exitRetry": bool(fill.get("_exit_retry")),
                        "retainedAt": fill["_retained_at"].isoformat()
                        if fill.get("_retained_at")
                        else None,
                        "activation": activation.isoformat() if activation else None,
                        "sourceSize": str(part.source_size),
                        "sourceEquity": str(source_perp_equity),
                        "rank": allocation.rank,
                        "poolRank": allocation.pool_rank,
                        "score": str(allocation.score),
                        "sizing": trade_intent.sizing_audit if trade_intent else None,
                    }
                    if settings.decision_history_enabled
                    else {}
                ),
                "mid": str(fill["_mid"]) if fill.get("_mid") else None,
                "feeRate": str(fill["_fee_rate"]) if fill.get("_fee_rate") is not None else None,
                "allocation": str(allocation.allocation_pct),
            },
            "depth": depth_payload(depth),
            "requestedSize": str(
                book_fill.requested_size if book_fill else fill.get("_requested_size") or size or ""
            )
            or None,
            "opening": part.action == "flip_open"
            or (part.action == "open" and part.start_position == ZERO),
            "sourceStart": str(part.start_position) if part.start_position is not None else None,
            "sourceCloseRatio": str(part.close_ratio) if part.close_ratio is not None else None,
            **paper_fill_payload(
                fill=fill,
                settings=settings,
                execution_context=execution_context,
                trade_intent=trade_intent,
                leverage=leverage,
                margin_usd=margin_usd,
                min_order_adjustment=min_order_adjustment,
                opened_at=opened_at,
                book_fill=book_fill,
                experiment_rule=experiment_rule,
            ),
        },
        app_version=stamp.app_version,
        policy_fingerprint=stamp.fingerprint,
    )


async def load_paper_position(
    session: AsyncSession,
    *,
    account_key: str,
    source_wallet: str,
    coin: str,
) -> PaperPosition | None:
    return await session.scalar(
        select(PaperPosition)
        .where(
            PaperPosition.account_key == account_key,
            PaperPosition.source_wallet == source_wallet,
            PaperPosition.coin == coin,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def paper_shared_market_reason(
    other_source_positions: Sequence[PaperPosition],
    *,
    side: str,
    margin_mode: str,
) -> str | None:
    """Hyperliquid nets one position per account and coin.

    The sharing experiment allows the same side in cross margin, where leverage
    setting does not change size, PnL, or liquidation. An opposite side would
    net against the other source, and isolated margin ties liquidation to one
    leverage setting.
    """
    if not other_source_positions:
        return None
    if any(item.side != side for item in other_source_positions):
        return "paper_market_held_on_opposite_side"
    if margin_mode == "isolated" or any(
        item.margin_mode == "isolated" for item in other_source_positions
    ):
        return "paper_shared_market_requires_cross"
    return None


def paper_entry_leverage(
    *,
    source_leverage: Decimal,
    position: PaperPosition | None,
    other_source_positions: Sequence[PaperPosition],
) -> Decimal:
    """The source that opened the market sets the account's one leverage for that coin."""
    if not other_source_positions:
        return source_leverage
    owner = other_source_positions[0]
    if position is not None and position.opened_at <= owner.opened_at:
        return source_leverage
    return safe_leverage(owner.leverage)


async def lock_paper_source_mutation(
    session: AsyncSession,
    *,
    source_wallet: str,
) -> None:
    if not source_wallet:
        return
    bind = session.get_bind()
    dialect_name = bind.dialect.name if bind is not None else ""
    if dialect_name != "postgresql":
        return
    await session.execute(
        text(
            """
            select pg_advisory_xact_lock(
              hashtext(:namespace),
              hashtext(:source_wallet)
            )
            """
        ),
        {
            "namespace": PAPER_COPY_SOURCE_LOCK_NAMESPACE,
            "source_wallet": source_wallet.lower(),
        },
    )


async def paper_fill_exists(
    session: AsyncSession,
    *,
    account_key: str,
    source_wallet: str,
    source_fill_id: str,
    sequence_index: int,
) -> bool:
    existing = await session.scalar(
        select(PaperCopyFill.id).where(
            PaperCopyFill.account_key == account_key,
            PaperCopyFill.source_wallet == source_wallet,
            PaperCopyFill.source_fill_id == source_fill_id,
            PaperCopyFill.sequence_index == sequence_index,
        )
    )
    return existing is not None


async def load_paper_copy_fill(
    session: AsyncSession,
    *,
    account_key: str,
    source_wallet: str,
    source_fill_id: str,
    sequence_index: int,
) -> PaperCopyFill | None:
    return await session.scalar(
        select(PaperCopyFill)
        .execution_options(populate_existing=True)
        .where(
            PaperCopyFill.account_key == account_key,
            PaperCopyFill.source_wallet == source_wallet,
            PaperCopyFill.source_fill_id == source_fill_id,
            PaperCopyFill.sequence_index == sequence_index,
        )
    )


def can_retry_existing_paper_fill(fill: PaperCopyFill, part: SourceFillPart) -> bool:
    return not part_requires_source_equity(part) and (
        (fill.action == "skip" and fill.skipped_reason in RETRIABLE_EXIT_SKIP_REASONS)
        or (fill.action == "reduce" and fill.retry_size is not None)
    )


def paper_order_book_limit_bps(settings: Settings) -> Decimal | None:
    return (
        settings.live_trading_limit_slippage_bps if settings.paper_copy_order_book_fills else None
    )


def paper_trading_policy(settings: Settings) -> PaperTradingPolicyRead:
    return PaperTradingPolicyRead(
        enabled=settings.paper_trading_enabled and settings.paper_copy_enabled,
        engine_version=COPY_ENGINE_VERSION,
        fingerprint=copy_policy_fingerprint(settings),
        top_wallet_count=settings.trading_copy_top_wallet_count,
        source_allocation_pct=copy_allocation_pct(settings),
        max_total_allocation_pct=settings.trading_copy_max_total_allocation_pct,
        max_source_exposure_multiple=settings.trading_copy_max_source_exposure_multiple,
        max_total_exposure_multiple=settings.trading_copy_max_total_exposure_multiple,
        max_net_exposure_multiple=settings.trading_copy_max_net_exposure_multiple,
        max_coin_exposure_multiple=settings.trading_copy_max_coin_exposure_multiple,
        min_order_notional_usd=copy_min_order_notional_usd(settings),
        min_order_round_up_ratio=settings.trading_copy_min_order_round_up_ratio,
        fee_rate=settings.paper_copy_fee_rate,
        order_book_limit_bps=paper_order_book_limit_bps(settings),
        slippage_bps=settings.paper_copy_slippage_bps,
        latency_ms=settings.paper_copy_latency_ms,
        max_price_drift_bps=settings.trading_copy_max_price_drift_bps,
        use_live_mid_price=settings.trading_copy_use_live_mid_price,
        market_price_cache_enabled=settings.trading_copy_market_price_cache_enabled,
        market_price_cache_stale_seconds=settings.trading_copy_market_price_cache_stale_seconds,
    )


def realized_pnl_for_close(
    *,
    side: str,
    entry_price: Decimal,
    exit_price: Decimal,
    size: Decimal,
) -> Decimal:
    return position_pnl(side=side, entry_price=entry_price, exit_price=exit_price, size=size)


def weighted_average_price(
    current_price: Decimal,
    current_size: Decimal,
    added_price: Decimal,
    added_size: Decimal,
) -> Decimal:
    total_size = current_size + added_size
    if total_size <= ZERO:
        return added_price
    return ((current_price * current_size) + (added_price * added_size)) / total_size


def paper_fill_payload(
    *,
    fill: dict[str, Any],
    settings: Settings,
    execution_context: ExecutionContext | None = None,
    trade_intent: TradeIntent | None = None,
    leverage: Decimal | None = None,
    margin_usd: Decimal | None = None,
    min_order_adjustment: PaperMinOrderAdjustment | None = None,
    opened_at: datetime | None = None,
    book_fill: IocFill | None = None,
    experiment_rule: str | None = None,
) -> dict[str, Any]:
    filled_at = fill_datetime(fill)
    return {
        "sourceFill": {
            "externalFillId": fill.get("externalFillId"),
            "coin": fill.get("coin"),
            "side": fill.get("side"),
            "price": fill.get("price"),
            "size": fill.get("size"),
            "timestampMs": fill.get("timestampMs"),
            "rawJson": fill.get("rawJson"),
        },
        "policy": {
            "feeRate": str(settings.paper_copy_fee_rate),
            "maxTotalAllocationPct": str(settings.trading_copy_max_total_allocation_pct),
            "minOrderNotionalUsd": str(copy_min_order_notional_usd(settings)),
            "minOrderRoundUpRatio": str(settings.trading_copy_min_order_round_up_ratio),
            "maxSourceExposureMultiple": str(settings.trading_copy_max_source_exposure_multiple),
            "maxTotalExposureMultiple": str(settings.trading_copy_max_total_exposure_multiple),
            "maxNetExposureMultiple": str(settings.trading_copy_max_net_exposure_multiple),
            "maxCoinExposureMultiple": str(settings.trading_copy_max_coin_exposure_multiple),
            "slippageBps": str(settings.paper_copy_slippage_bps),
            "orderBookLimitBps": str(settings.live_trading_limit_slippage_bps)
            if settings.paper_copy_order_book_fills
            else None,
            "latencyMs": settings.paper_copy_latency_ms,
            "maxPriceDriftBps": str(settings.trading_copy_max_price_drift_bps),
            "useLiveMidPrice": settings.trading_copy_use_live_mid_price,
            "marketPriceCacheEnabled": settings.trading_copy_market_price_cache_enabled,
            "marketPriceCacheStaleSeconds": settings.trading_copy_market_price_cache_stale_seconds,
        },
        "execution": execution_payload(execution_context),
        "tradeIntent": trade_intent_payload(trade_intent),
        "paper": {
            "leverage": str(leverage) if leverage is not None else None,
            "marginUsd": str(margin_usd) if margin_usd is not None else None,
            "minOrderAdjustment": min_order_adjustment_payload(min_order_adjustment),
            "openedAt": opened_at.isoformat() if opened_at is not None else None,
            "durationMs": duration_between_ms(opened_at, filled_at),
            "executionModel": "l2_ioc"
            if settings.paper_copy_order_book_fills
            else "modeled_slippage",
            "orderBookFill": book_fill.payload() if book_fill is not None else None,
            # The experiment rule that made this fill differ from the live rules.
            "experimentRule": experiment_rule,
        },
    }


def min_order_adjustment_payload(
    adjustment: PaperMinOrderAdjustment | None,
) -> dict[str, str] | None:
    if adjustment is None:
        return None
    return {
        "originalNotionalUsd": str(adjustment.original_notional_usd),
        "adjustedNotionalUsd": str(adjustment.adjusted_notional_usd),
        "minOrderNotionalUsd": str(adjustment.min_order_notional_usd),
    }


def duration_between_ms(opened_at: datetime | None, closed_at: datetime | None) -> int | None:
    if opened_at is None or closed_at is None:
        return None
    return max(0, timestamp_ms(closed_at) - timestamp_ms(opened_at))


def execution_payload(context: ExecutionContext | None) -> dict[str, Any] | None:
    if context is None:
        return None
    return {
        "sourcePrice": str(context.source_price),
        "observedPrice": str(context.observed_price),
        "executionPrice": str(context.execution_price),
        "priceDriftBps": str(context.price_drift_bps),
        "slippageBps": str(context.slippage_bps),
        "latencyMs": context.latency_ms,
        "priceSource": context.price_source,
    }


def int_or_none(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except TypeError, ValueError:
        return None


def sum_decimal(values: Any) -> Decimal:
    total = ZERO
    for value in values:
        if value is not None:
            total += decimal_or_zero(value)
    return total
