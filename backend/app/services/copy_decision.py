"""One definition of when and how much to copy, shared by paper and live.

The paper simulator and live execution gather their own inputs (their copied
position, exposure, and account equity) and apply a decision through their own
executor. The rules themselves live here, so paper results describe what live
would have done. Reasons are engine-neutral; each engine maps them to its own
stored reason names.
"""

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from app.core.config import Settings
from app.services.copy_policy import (
    canonical_policy_value,
    copy_policy_fingerprint,
    policy_fingerprint,
)
from app.services.copy_signal_service import (
    ExecutionContext,
    ExecutionMarketPrices,
    SourceAccountState,
    SourceFillPart,
    build_execution_context,
    decimal_or_zero,
    is_preexisting_source_add,
    plan_source_fill,
    resolve_source_current_position,
    source_fill_age_exceeds_entry_limit,
    source_state_available_for_reconciliation,
)
from app.services.copy_types import CopySourceAllocation
from app.services.market_fees import VALIDATOR_MARKET_FEES, paper_fee_usd
from app.services.order_precision import normalize_perp_entry
from app.services.paper_experiments import PaperExperimentRules
from app.services.source_fill_ordering import source_fill_order_key
from app.services.trading_core import (
    EntryExposure,
    EntrySizingDecision,
    entry_exposure_room,
    entry_sizing_limits,
    margin_from_notional,
    plan_entry_sizing,
    source_position_after_fill,
)

ZERO = Decimal("0")
ONE = Decimal("1")
POSITION_EPSILON = Decimal("0.00000001")
ENTRY_ACTIONS = frozenset({"open", "add", "flip_open"})
# How long a source must stay flat before recovery closes the copy it left behind.
SOURCE_FLAT_CLOSE_GRACE_SECONDS = 60

# Engine-neutral reasons.
FIRST_OBSERVATION_MISSING = "first_observation_missing"
SOURCE_FILL_TOO_OLD = "source_fill_too_old"
INVALID_SOURCE_PRICE = "invalid_source_price"
PREEXISTING_SOURCE_POSITION = "preexisting_source_position"
OPPOSITE_POSITION = "opposite_position"
ALLOCATION_INACTIVE = "allocation_inactive"
ALLOCATION_INACTIVE_ADD = "allocation_inactive_add"
SOURCE_HOLD_BELOW_MINIMUM = "source_hold_below_minimum"
SOURCE_EQUITY_MISSING = "source_equity_missing"
EXECUTION_PRICE_UNAVAILABLE = "execution_price_unavailable"
PRICE_DRIFT_TOO_HIGH = "price_drift_too_high"
SOURCE_POSITION_UNKNOWN = "source_position_unknown"
MATCHING_POSITION_MISSING = "matching_position_missing"
CLOSE_ALREADY_PENDING = "close_already_pending"
CLOSE_RATIO_MISSING = "close_ratio_missing"
CLOSE_SIZE_ZERO = "close_size_zero"
CLOSE_BELOW_MIN_ORDER = "close_below_min_order_notional"
SOURCE_CLOSED = "source_position_already_closed"
SOURCE_HISTORY_UNKNOWN = "source_lifecycle_unknown"


@dataclass(frozen=True)
class SourceCheck:
    reason: str | None
    through: str

    @property
    def status(self) -> str:
        if self.reason is None:
            return "open"
        return "closed" if self.reason == SOURCE_CLOSED else "unknown"


def check_source_lifecycle(
    fill: dict[str, Any], part: SourceFillPart, history: list[dict[str, Any]]
) -> SourceCheck:
    """Follow one source side until the first flat boundary, even if it reopened."""
    candidate = str(fill["externalFillId"])
    held = part.start_position
    sign = ONE if part.side == "long" else -ONE
    if held is None or not held.is_finite() or held * sign < ZERO or part.source_size <= ZERO:
        return SourceCheck(SOURCE_HISTORY_UNKNOWN, candidate)
    held += sign * part.source_size
    through = candidate
    start = source_fill_order_key(fill)
    for event in sorted(history, key=source_fill_order_key):
        key = str(event["externalFillId"])
        if key == candidate or source_fill_order_key(event) <= start:
            continue
        parts = plan_source_fill(event)
        if not parts:
            return SourceCheck(SOURCE_HISTORY_UNKNOWN, key)
        current = parts[0]
        if current.start_position != held or current.side != part.side:
            return SourceCheck(SOURCE_HISTORY_UNKNOWN, key)
        if current.action == "open":
            held += sign * current.source_size
        elif current.source_size == abs(held):
            return SourceCheck(SOURCE_CLOSED, key)
        elif current.action == "close" and current.source_size < abs(held):
            held -= sign * current.source_size
        else:
            return SourceCheck(SOURCE_HISTORY_UNKNOWN, key)
        through = key
    return SourceCheck(None, through)


@dataclass(frozen=True)
class CopyPosition:
    """The engine's copied position for one source and coin."""

    side: str
    size: Decimal


@dataclass(frozen=True)
class EntryDecision:
    reason: str | None
    execution_context: ExecutionContext | None = None
    sizing: EntrySizingDecision | None = None
    action: str = ""
    size: Decimal = ZERO
    notional_usd: Decimal = ZERO
    margin_usd: Decimal = ZERO
    allocation_usd: Decimal = ZERO
    source_exposure_pct: Decimal = ZERO
    # Set when the entry opens a copy of a position the source held before it
    # was copied, which only a paper experiment does.
    joined: bool = False
    sizing_audit: dict[str, Any] | None = None

    @property
    def approved(self) -> bool:
        return self.reason is None


@dataclass(frozen=True)
class CloseDecision:
    reason: str | None
    execution_context: ExecutionContext | None = None
    close_size: Decimal = ZERO
    notional_usd: Decimal = ZERO
    final_close: bool = False
    # Set when a partial close is below the minimum order and may be combined
    # with earlier skipped partial closes before it can be sent.
    needs_aggregation: bool = False
    aggregated: bool = False

    @property
    def approved(self) -> bool:
        return self.reason is None and not self.needs_aggregation


def decision_expired(
    fill: dict[str, Any], settings: Settings, *, now: datetime | None = None
) -> bool:
    """Called for risk increases only, independently of first receipt and intent TTL."""
    limit = settings.trading_copy_max_decision_age_seconds
    if not limit:
        return False
    source = int(fill.get("timestampMs") or 0)
    return source <= 0 or int((now or datetime.now(UTC)).timestamp() * 1000) - source > limit * 1000


def entry_admission_reason(
    fill: dict[str, Any],
    *,
    first_observed_at: datetime | None,
    settings: Settings,
) -> str | None:
    """Judge an entry's age by when the source fill was first stored.

    The first observation is the durable `WalletFill.received_at`. A realtime
    fill and every later replay of it share that time, so a retry or a recovery
    pass never turns an entry that arrived on time into a late one, and a fill
    first fetched long after it happened is late however it is processed.
    """

    if first_observed_at is None:
        return FIRST_OBSERVATION_MISSING
    observed_at = (
        first_observed_at.replace(tzinfo=UTC)
        if first_observed_at.tzinfo is None
        else first_observed_at
    )
    if source_fill_age_exceeds_entry_limit(fill, settings=settings, now=observed_at):
        return SOURCE_FILL_TOO_OLD
    return None


def entry_follows_activation(
    *,
    source_timestamp_ms: int,
    first_observed_at: datetime | None,
    activated_at: datetime,
) -> bool:
    """Whether an entry fill falls in the time an account copies its source.

    ``activated_at`` is when the account began copying the source: the later of
    the account's start and the source's selection. The source must have traded
    at or after it, and the fill must have been first stored at or after it. A
    replay of stored fills therefore never opens what a source did before the
    account followed it, however promptly those fills were stored back then.
    """

    if first_observed_at is None:
        return False
    activation = activated_at.replace(tzinfo=UTC) if activated_at.tzinfo is None else activated_at
    observed_at = (
        first_observed_at.replace(tzinfo=UTC)
        if first_observed_at.tzinfo is None
        else first_observed_at
    )
    if observed_at < activation:
        return False
    return source_timestamp_ms >= int(activation.timestamp() * 1000)


def entry_margin_issue(leverage: Decimal | None, margin_mode: str | None) -> str | None:
    """An increase requires the source's actual leverage and margin mode."""
    if leverage is None or not leverage.is_finite() or leverage <= ZERO:
        return "source_leverage_missing"
    if leverage != leverage.to_integral_value():
        return "source_leverage_invalid"
    if margin_mode not in {"isolated", "cross"}:
        return "source_margin_mode_missing"
    return None


def entry_precheck(
    *,
    part: SourceFillPart,
    position: CopyPosition | None,
    allocation_active: bool,
    source_price: Decimal,
    join_preexisting: bool = False,
    source_hold_blocked: bool = False,
) -> str | None:
    """Entry rules that need no prices or exposure.

    Two paper experiment rules, which live never sets, change them:
    ``join_preexisting`` opens a copy on an add to a position the source held
    before it was copied instead of skipping it, and ``source_hold_blocked``
    skips every entry of a source that holds its positions too briefly.
    """

    if source_price <= ZERO:
        return INVALID_SOURCE_PRICE
    if (
        position is None
        and not join_preexisting
        and is_preexisting_source_add(part.start_position, side=part.side)
    ):
        return PREEXISTING_SOURCE_POSITION
    if position is not None and position.side != part.side:
        return OPPOSITE_POSITION
    if not allocation_active:
        # A source without an active allocation is reduce only: its copies
        # follow its exits but never open or grow.
        return ALLOCATION_INACTIVE if position is None else ALLOCATION_INACTIVE_ADD
    if source_hold_blocked:
        return SOURCE_HOLD_BELOW_MINIMUM
    return None


def entry_price_drift_blocked(execution_context: ExecutionContext, *, settings: Settings) -> bool:
    """Entries are blocked when the market moved adversely beyond the limit."""

    return execution_context.price_drift_bps > settings.trading_copy_max_price_drift_bps


def decide_entry(
    *,
    fill: dict[str, Any],
    part: SourceFillPart,
    position: CopyPosition | None,
    allocation: CopySourceAllocation,
    experiment: PaperExperimentRules | None = None,
    account_equity_usd: Decimal,
    source_equity_usd: Decimal,
    source_leverage: Decimal,
    market_prices: ExecutionMarketPrices,
    exposure: EntryExposure,
    settings: Settings,
    min_order_notional_usd: Decimal,
    slippage_bps: Decimal | None = None,
    latency_ms: int | None = None,
    join_preexisting: bool = False,
    follow_fill_only: bool = False,
    source_state: SourceAccountState | None,
) -> EntryDecision:
    """Decide whether to copy an entry part and size it against a target position.

    ``account_equity_usd`` is the account's equity at mark and ``exposure`` its
    positions at mark plus unfilled entry orders, the way the exchange values a
    live account.

    Two paper experiment rules, which live never sets, size by the fill alone:
    ``join_preexisting`` opens a copy of a position the source held before it
    was copied with the add's own share, and ``follow_fill_only`` sizes every
    later add of such a copy the same way.
    """

    reason = entry_precheck(
        part=part,
        position=position,
        allocation_active=allocation.active,
        source_price=decimal_or_zero(fill.get("price")),
        join_preexisting=join_preexisting,
        source_hold_blocked=(
            experiment is not None and experiment.blocks_source_hold(allocation.typical_hold_hours)
        ),
    )
    if reason is not None:
        return EntryDecision(reason=reason)
    if source_equity_usd <= ZERO:
        return EntryDecision(reason=SOURCE_EQUITY_MISSING)
    execution_context = build_execution_context(
        fill=fill,
        part=part,
        market_prices=market_prices,
        settings=settings,
        slippage_bps=slippage_bps,
        latency_ms=latency_ms,
    )
    if execution_context is None:
        return EntryDecision(reason=EXECUTION_PRICE_UNAVAILABLE)
    if entry_price_drift_blocked(execution_context, settings=settings):
        return EntryDecision(reason=PRICE_DRIFT_TOO_HIGH, execution_context=execution_context)
    if position is not None and part.start_position is None:
        return EntryDecision(reason=SOURCE_POSITION_UNKNOWN, execution_context=execution_context)

    coin = str(fill.get("coin") or "")
    if source_state is None:
        return EntryDecision(
            reason="source_account_state_missing", execution_context=execution_context
        )
    if reason := source_state.entry_block(coin):
        return EntryDecision(reason=reason, execution_context=execution_context)
    digits = source_state.size_decimals[coin]
    min_order_notional_usd = max(
        min_order_notional_usd, settings.live_trading_min_order_notional_usd
    )
    price = execution_context.execution_price
    equity_usd = max(account_equity_usd, ZERO)
    allocation_usd = equity_usd * allocation.allocation_pct
    joined = (
        position is None
        and join_preexisting
        and is_preexisting_source_add(part.start_position, side=part.side)
    )
    sizing = plan_entry_sizing(
        opening=position is None,
        fill_only=joined or (position is not None and follow_fill_only),
        allocation_usd=allocation_usd,
        account_equity_usd=equity_usd,
        source_equity_usd=source_equity_usd,
        source_fill_size=part.source_size,
        source_position_after=source_position_after_fill(
            start_position=part.start_position,
            fill_size=part.source_size,
        ),
        current_position_size=position.size if position is not None else ZERO,
        price=price,
        exposure=exposure,
        limits=entry_sizing_limits(settings, min_order_notional_usd=min_order_notional_usd),
    )
    source_exposure_pct = part.source_notional_usd / source_equity_usd
    if sizing.skip_reason is not None:
        return EntryDecision(
            reason=sizing.skip_reason,
            execution_context=execution_context,
            sizing=sizing,
            allocation_usd=allocation_usd,
            source_exposure_pct=source_exposure_pct,
        )
    room, cap_reason = entry_exposure_room(
        limits=entry_sizing_limits(settings),
        allocation_usd=allocation_usd,
        account_equity_usd=equity_usd,
        exposure=exposure,
    )
    # A sell can execute above its limit. Reserve at least the observed mid.
    size = min(sizing.notional_usd / price, room / execution_context.observed_price)
    try:
        wire = normalize_perp_entry(
            size=size,
            price=price,
            is_buy=part.side == "long",
            digits=digits,
            minimum=min_order_notional_usd,
            buffer=settings.live_trading_min_order_notional_buffer_usd,
        )
    except ValueError, ArithmeticError:
        return EntryDecision(
            reason="invalid_order_precision", execution_context=execution_context, sizing=sizing
        )
    if max(wire.notional_usd, wire.size * execution_context.observed_price) > room:
        return EntryDecision(
            reason=cap_reason,
            execution_context=execution_context,
            sizing=replace(sizing, capped=True),
            allocation_usd=allocation_usd,
            source_exposure_pct=source_exposure_pct,
        )
    size = wire.size
    notional_usd = wire.notional_usd
    execution_context = replace(execution_context, execution_price=wire.limit_price)
    # Keep changing observations separate from the account's stable policy.
    fees = source_state.fee_terms.get(coin, VALIDATOR_MARKET_FEES)
    inputs = {
        "coin": coin,
        "accountMode": source_state.account_mode,
        "dex": source_state.dex,
        "collateralToken": source_state.collateral_token,
        "sizeDecimals": digits,
        "deployerFeeScale": canonical_policy_value(fees.deployer_fee_scale),
        "growthMode": fees.growth_mode,
        "takerFeeRate": canonical_policy_value(
            settings.paper_copy_fee_rate * fees.taker_fee_multiplier
        ),
        "accountEquityUsd": canonical_policy_value(equity_usd),
        "sourceEquityUsd": canonical_policy_value(source_equity_usd),
        "sourceLeverage": canonical_policy_value(source_leverage),
        "sourceMarginMode": source_state.margin_mode_by_coin.get(coin),
        "direction": part.side,
        "observedPrice": canonical_policy_value(execution_context.observed_price),
        "sourceExposureUsd": canonical_policy_value(exposure.source_usd),
        "accountExposureUsd": canonical_policy_value(exposure.account_usd),
        "coinExposureUsd": canonical_policy_value(exposure.coin_usd),
        "sideNetExposureUsd": canonical_policy_value(exposure.side_net_usd),
        "allocationPct": canonical_policy_value(allocation.allocation_pct),
        "sourceRank": allocation.rank,
        "poolRank": allocation.pool_rank,
        "sourceScore": canonical_policy_value(allocation.score),
        "referenceEquityUsd": canonical_policy_value(
            settings.scoring_copyability_reference_equity_usd
        ),
    }
    policy = copy_policy_fingerprint(settings, experiment)
    audit = {
        **inputs,
        "policyFingerprint": policy,
        "inputFingerprint": policy_fingerprint(policy, inputs),
        "targetPositionUsd": str(sizing.target_notional_usd),
        "targetOrderUsd": str(sizing.desired_notional_usd),
        "wireNotionalUsd": str(notional_usd),
        "wireExcessUsd": str(max(notional_usd - sizing.desired_notional_usd, ZERO)),
        "estimatedFeeUsd": str(
            paper_fee_usd(
                notional_usd, coin=coin, fee_terms=source_state.fee_terms, settings=settings
            )
        ),
        "wireMarginFraction": str(margin_from_notional(notional_usd, source_leverage) / equity_usd),
    }
    return EntryDecision(
        reason=None,
        execution_context=execution_context,
        sizing=sizing,
        action="add" if position is not None and part.action == "open" else part.action,
        size=size,
        sizing_audit=audit,
        notional_usd=notional_usd,
        margin_usd=margin_from_notional(notional_usd, source_leverage),
        allocation_usd=allocation_usd,
        source_exposure_pct=source_exposure_pct,
        joined=joined,
    )


def source_position_is_final_close(
    source_account_state: SourceAccountState | None,
    *,
    coin: str,
    side: str,
) -> bool:
    """The source no longer holds the copied side, so the copy should close fully."""

    if not source_state_available_for_reconciliation(source_account_state):
        return False
    source_position = resolve_source_current_position(
        source_account_state.positions_by_coin,
        coin,
    )
    return source_position is None or source_position.side != side


def source_flat_close_due(*, observed_at: datetime, now: datetime) -> bool:
    """Recovery closes a copy once its source has been seen flat for the whole grace period.

    A close fill that is late, but on its way, gets the grace period to arrive.
    """

    return (now - observed_at).total_seconds() >= SOURCE_FLAT_CLOSE_GRACE_SECONDS


def copy_close_size(
    *,
    position_size: Decimal,
    part: SourceFillPart,
    final_close: bool,
    available_size: Decimal | None = None,
) -> Decimal | None:
    """Close everything on a final source close, otherwise the source's close ratio."""

    size = min(position_size, available_size) if available_size is not None else position_size
    if final_close:
        return size
    if part.close_ratio is None or part.close_ratio <= ZERO:
        return None
    return min(size, size * part.close_ratio)


def decide_close(
    *,
    fill: dict[str, Any],
    part: SourceFillPart,
    position: CopyPosition | None,
    available_size: Decimal,
    source_account_state: SourceAccountState | None,
    market_prices: ExecutionMarketPrices,
    settings: Settings,
    min_order_notional_usd: Decimal,
    slippage_bps: Decimal | None = None,
    latency_ms: int | None = None,
    size_epsilon: Decimal = POSITION_EPSILON,
) -> CloseDecision:
    """Decide how much of the copied position a source close part closes.

    Price drift never blocks an exit. A partial close below the minimum order is
    returned with ``needs_aggregation`` so the engine can add earlier skipped
    partial closes through :func:`aggregate_below_min_close`.
    """

    coin = str(fill.get("coin") or "")
    if position is None or position.side != part.side:
        return CloseDecision(reason=MATCHING_POSITION_MISSING)
    if available_size <= size_epsilon:
        return CloseDecision(reason=CLOSE_ALREADY_PENDING)
    execution_context = build_execution_context(
        fill=fill,
        part=part,
        market_prices=market_prices,
        settings=settings,
        slippage_bps=slippage_bps,
        latency_ms=latency_ms,
    )
    if execution_context is None:
        return CloseDecision(reason=EXECUTION_PRICE_UNAVAILABLE)
    final_close = source_position_is_final_close(
        source_account_state,
        coin=coin,
        side=part.side,
    )
    close_size = copy_close_size(
        position_size=position.size,
        part=part,
        final_close=final_close,
        available_size=available_size,
    )
    if close_size is None:
        return CloseDecision(reason=CLOSE_RATIO_MISSING, execution_context=execution_context)
    if close_size <= size_epsilon:
        return CloseDecision(reason=CLOSE_SIZE_ZERO, execution_context=execution_context)
    notional_usd = close_size * execution_context.execution_price
    return CloseDecision(
        reason=None,
        execution_context=execution_context,
        close_size=close_size,
        notional_usd=notional_usd,
        final_close=final_close,
        needs_aggregation=not final_close and notional_usd < min_order_notional_usd,
    )


def aggregate_below_min_close(
    decision: CloseDecision,
    *,
    previous_skipped_size: Decimal,
    available_size: Decimal,
    min_order_notional_usd: Decimal,
) -> CloseDecision:
    """Combine a small partial close with earlier skipped ones, or skip it again."""

    if not decision.needs_aggregation or decision.execution_context is None:
        return decision
    price = decision.execution_context.execution_price
    aggregate_size = min(max(decision.close_size + previous_skipped_size, ZERO), available_size)
    aggregate_notional = aggregate_size * price
    if aggregate_notional < min_order_notional_usd:
        return CloseDecision(
            reason=CLOSE_BELOW_MIN_ORDER,
            execution_context=decision.execution_context,
            close_size=decision.close_size,
            notional_usd=decision.notional_usd,
        )
    return CloseDecision(
        reason=None,
        execution_context=decision.execution_context,
        close_size=aggregate_size,
        notional_usd=aggregate_notional,
        aggregated=previous_skipped_size > ZERO,
    )
