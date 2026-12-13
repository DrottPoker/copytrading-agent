from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import blake2s
from typing import Any, Literal, cast, get_args

from app.core.config import Settings

ZERO = Decimal("0")

TradeAction = Literal["open", "add", "reduce", "close", "flip_close", "flip_open"]
TradeSide = Literal["long", "short"]
TradingAccountType = Literal["paper", "live"]
TradingAccountStatus = Literal["disabled", "enabled", "exit_only"]
MarginMode = Literal["cross", "isolated"]

TRADE_ACTIONS: frozenset[str] = frozenset(get_args(TradeAction))
TRADE_SIDES: frozenset[str] = frozenset(get_args(TradeSide))
MARGIN_MODES: frozenset[str] = frozenset(get_args(MarginMode))


def parse_trade_action(value: str) -> TradeAction:
    if value not in TRADE_ACTIONS:
        raise ValueError(f"Unsupported trade action: {value!r}.")
    return cast(TradeAction, value)


def parse_trade_side(value: str) -> TradeSide:
    if value not in TRADE_SIDES:
        raise ValueError(f"Unsupported trade side: {value!r}.")
    return cast(TradeSide, value)


def parse_margin_mode(value: str) -> MarginMode:
    if value not in MARGIN_MODES:
        raise ValueError(f"Unsupported margin mode: {value!r}.")
    return cast(MarginMode, value)


@dataclass(frozen=True)
class MinOrderAdjustment:
    original_notional_usd: Decimal
    adjusted_notional_usd: Decimal
    min_order_notional_usd: Decimal


@dataclass(frozen=True)
class TradeIntent:
    account_key: str
    account_type: TradingAccountType
    source_wallet: str
    source_fill_id: str
    sequence_index: int
    client_order_id: str
    coin: str
    action: TradeAction
    side: TradeSide
    is_buy: bool
    reduce_only: bool
    size: Decimal
    notional_usd: Decimal
    margin_usd: Decimal
    leverage: Decimal
    limit_price: Decimal
    source_price: Decimal | None
    observed_price: Decimal | None
    price_drift_bps: Decimal | None
    price_source: str | None
    allocation_pct: Decimal | None
    allocation_usd: Decimal | None
    source_perp_equity_usd: Decimal | None
    source_exposure_pct: Decimal | None
    created_at: datetime
    margin_mode: MarginMode = "cross"
    sizing_audit: dict[str, Any] | None = None
    execution_trace: dict[str, Any] | None = None


def build_client_order_id(
    *,
    account_key: str,
    source_wallet: str,
    source_fill_id: str,
    sequence_index: int,
    action: str,
) -> str:
    raw_key = "|".join(
        (
            account_key.lower(),
            source_wallet.lower(),
            source_fill_id,
            str(sequence_index),
            action,
        )
    )
    return "0x" + blake2s(raw_key.encode("utf-8"), digest_size=16).hexdigest()


def build_copy_trade_intent(
    *,
    account_key: str,
    account_type: TradingAccountType,
    source_wallet: str,
    source_fill_id: str,
    sequence_index: int,
    coin: str,
    action: TradeAction,
    side: TradeSide,
    size: Decimal,
    notional_usd: Decimal,
    margin_usd: Decimal,
    leverage: Decimal,
    limit_price: Decimal,
    source_price: Decimal | None,
    observed_price: Decimal | None,
    price_drift_bps: Decimal | None,
    price_source: str | None,
    allocation_pct: Decimal | None,
    allocation_usd: Decimal | None,
    source_perp_equity_usd: Decimal | None,
    source_exposure_pct: Decimal | None,
    sizing_audit: dict[str, Any] | None = None,
    created_at: datetime | None = None,
    margin_mode: MarginMode = "cross",
) -> TradeIntent:
    reduce_only = action in {"reduce", "close", "flip_close"}
    is_buy = trade_is_buy(side=side, reduce_only=reduce_only)
    return TradeIntent(
        account_key=account_key,
        account_type=account_type,
        source_wallet=source_wallet.lower(),
        source_fill_id=source_fill_id,
        sequence_index=sequence_index,
        client_order_id=build_client_order_id(
            account_key=account_key,
            source_wallet=source_wallet,
            source_fill_id=source_fill_id,
            sequence_index=sequence_index,
            action=action,
        ),
        coin=coin,
        action=action,
        side=side,
        is_buy=is_buy,
        reduce_only=reduce_only,
        size=size,
        notional_usd=notional_usd,
        margin_usd=margin_usd,
        leverage=leverage,
        limit_price=limit_price,
        source_price=source_price,
        observed_price=observed_price,
        price_drift_bps=price_drift_bps,
        price_source=price_source,
        allocation_pct=allocation_pct,
        allocation_usd=allocation_usd,
        source_perp_equity_usd=source_perp_equity_usd,
        source_exposure_pct=source_exposure_pct,
        created_at=created_at or datetime.now(UTC),
        sizing_audit=sizing_audit,
        margin_mode=margin_mode,
    )


def trade_is_buy(*, side: TradeSide, reduce_only: bool) -> bool:
    if side == "long":
        return not reduce_only
    return reduce_only


def safe_leverage(leverage: Decimal | None) -> Decimal:
    return (
        leverage
        if leverage is not None and leverage.is_finite() and leverage > ZERO
        else Decimal("1")
    )


def margin_from_notional(notional_usd: Decimal, leverage: Decimal | None) -> Decimal:
    resolved_leverage = safe_leverage(leverage)
    if notional_usd <= ZERO:
        return ZERO
    return notional_usd / resolved_leverage


def side_sign(side: str) -> Decimal:
    """+1 for a long and -1 for a short, so net exposure is long minus short."""

    return Decimal("1") if side == "long" else Decimal("-1")


@dataclass(frozen=True)
class EntrySizingLimits:
    min_order_notional_usd: Decimal
    min_order_round_up_ratio: Decimal
    max_source_exposure_multiple: Decimal
    max_total_exposure_multiple: Decimal
    max_net_exposure_multiple: Decimal
    max_coin_exposure_multiple: Decimal


@dataclass(frozen=True)
class EntryExposure:
    """Current exposure an entry counts against the caps, as notional in USD.

    Each engine values positions at the current mark and adds its unfilled entry
    orders. ``side_net_usd`` is the account's net exposure in the entry's
    direction: long minus short for a long entry, short minus long for a short
    one, so an entry against the account's lean is never held back by it.
    """

    source_usd: Decimal
    account_usd: Decimal
    side_net_usd: Decimal
    coin_usd: Decimal


SOURCE_EXPOSURE_CAP_REACHED = "source_exposure_cap_reached"
TOTAL_EXPOSURE_CAP_REACHED = "total_exposure_cap_reached"
NET_EXPOSURE_CAP_REACHED = "net_exposure_cap_reached"
COIN_EXPOSURE_CAP_REACHED = "coin_exposure_cap_reached"


def entry_exposure_room(
    *,
    limits: EntrySizingLimits,
    allocation_usd: Decimal,
    account_equity_usd: Decimal,
    exposure: EntryExposure,
) -> tuple[Decimal, str]:
    """Notional an entry may still add under every exposure cap, and the cap that binds.

    On a tie the cap listed first is named, so a reason never depends on order of
    evaluation.
    """

    rooms = (
        (
            limits.max_source_exposure_multiple * allocation_usd - exposure.source_usd,
            SOURCE_EXPOSURE_CAP_REACHED,
        ),
        (
            limits.max_total_exposure_multiple * account_equity_usd - exposure.account_usd,
            TOTAL_EXPOSURE_CAP_REACHED,
        ),
        (
            limits.max_net_exposure_multiple * account_equity_usd - exposure.side_net_usd,
            NET_EXPOSURE_CAP_REACHED,
        ),
        (
            limits.max_coin_exposure_multiple * account_equity_usd - exposure.coin_usd,
            COIN_EXPOSURE_CAP_REACHED,
        ),
    )
    return min(rooms, key=lambda item: item[0])


@dataclass(frozen=True)
class EntrySizingDecision:
    notional_usd: Decimal
    skip_reason: str | None
    target_notional_usd: Decimal
    fill_target_notional_usd: Decimal
    desired_notional_usd: Decimal = ZERO
    rounded_up: bool = False
    capped: bool = False


def copy_min_order_notional_usd(settings: Settings) -> Decimal:
    return max(
        settings.trading_copy_min_order_notional_usd, settings.live_trading_min_order_notional_usd
    )


def entry_sizing_limits(
    settings: Settings,
    *,
    min_order_notional_usd: Decimal | None = None,
) -> EntrySizingLimits:
    return EntrySizingLimits(
        min_order_notional_usd=(
            settings.trading_copy_min_order_notional_usd
            if min_order_notional_usd is None
            else min_order_notional_usd
        ),
        min_order_round_up_ratio=settings.trading_copy_min_order_round_up_ratio,
        max_source_exposure_multiple=settings.trading_copy_max_source_exposure_multiple,
        max_total_exposure_multiple=settings.trading_copy_max_total_exposure_multiple,
        max_net_exposure_multiple=settings.trading_copy_max_net_exposure_multiple,
        max_coin_exposure_multiple=settings.trading_copy_max_coin_exposure_multiple,
    )


def copy_allocation_pct(settings: Settings) -> Decimal:
    """Equal-weight share of the allocation budget for each copied source."""

    return settings.trading_copy_max_total_allocation_pct / Decimal(
        settings.trading_copy_top_wallet_count
    )


def plan_entry_sizing(
    *,
    opening: bool,
    allocation_usd: Decimal,
    account_equity_usd: Decimal,
    source_equity_usd: Decimal,
    source_fill_size: Decimal,
    source_position_after: Decimal,
    current_position_size: Decimal,
    price: Decimal,
    exposure: EntryExposure,
    limits: EntrySizingLimits,
    fill_only: bool = False,
) -> EntrySizingDecision:
    """Size one copied entry against the proportional target position.

    Orders are placed at the source fill, so prices stay close to the source. The
    position tracks allocation / source equity times the source position, rounded
    to the exchange minimum: an opening order is always at least the minimum,
    later adds round to the nearest minimum step, and an add never chases more
    than its own fill plus one minimum order. Exposure caps, per source, in total,
    net in the entry's direction and per coin, are never exceeded.

    ``fill_only`` sizes the entry by its own fill alone and rounds it like an add,
    whatever ``opening`` says. A paper experiment uses it for a position that
    joined the source late, so the part the source held before is never copied.
    """

    if allocation_usd <= ZERO or source_equity_usd <= ZERO or price <= ZERO:
        return EntrySizingDecision(ZERO, "sizing_inputs_unavailable", ZERO, ZERO)

    copy_ratio = allocation_usd / source_equity_usd
    fill_target = copy_ratio * max(source_fill_size, ZERO) * price
    target = copy_ratio * max(source_position_after, ZERO) * price
    current = max(current_position_size, ZERO) * price
    min_order = limits.min_order_notional_usd
    room, cap_reason = entry_exposure_room(
        limits=limits,
        allocation_usd=allocation_usd,
        account_equity_usd=account_equity_usd,
        exposure=exposure,
    )

    def decision(
        notional: Decimal,
        desired: Decimal,
        *,
        skip_reason: str | None = None,
        rounded_up: bool = False,
        capped: bool = False,
    ) -> EntrySizingDecision:
        return EntrySizingDecision(
            notional_usd=notional if skip_reason is None else ZERO,
            skip_reason=skip_reason,
            target_notional_usd=target,
            fill_target_notional_usd=fill_target,
            desired_notional_usd=desired,
            rounded_up=rounded_up,
            capped=capped,
        )

    if opening and not fill_only:
        desired = max(target - current, ZERO)
        if desired < min_order:
            if min_order <= room:
                return decision(min_order, desired, rounded_up=True)
            return decision(ZERO, desired, skip_reason=cap_reason, capped=True)
        if desired <= room:
            return decision(desired, desired)
        if room >= min_order:
            return decision(room, desired, capped=True)
        return decision(ZERO, desired, skip_reason=cap_reason, capped=True)

    if fill_only:
        desired = fill_target
    else:
        delta = target - current
        if delta <= ZERO:
            return decision(ZERO, ZERO, skip_reason="target_position_reached")
        desired = min(delta, fill_target + min_order)
    allowed = min(desired, max(room, ZERO))
    capped = allowed < desired
    if allowed >= min_order and allowed > ZERO:
        return decision(allowed, desired, capped=capped)
    if (
        allowed > ZERO
        and allowed >= limits.min_order_round_up_ratio * min_order
        and min_order <= room
    ):
        return decision(min_order, desired, rounded_up=True, capped=capped)
    return decision(
        ZERO,
        desired,
        skip_reason=cap_reason if capped else "below_min_order_notional",
        capped=capped,
    )


def source_position_after_fill(
    *,
    start_position: Decimal | None,
    fill_size: Decimal,
) -> Decimal:
    """Absolute source position size right after a same-side opening fill."""

    start = start_position.copy_abs() if start_position is not None else ZERO
    return start + max(fill_size, ZERO)


def trade_intent_payload(intent: TradeIntent | None) -> dict[str, Any] | None:
    if intent is None:
        return None
    return {
        "accountKey": intent.account_key,
        "accountType": intent.account_type,
        "sourceWallet": intent.source_wallet,
        "sourceFillId": intent.source_fill_id,
        "sequenceIndex": intent.sequence_index,
        "clientOrderId": intent.client_order_id,
        "coin": intent.coin,
        "action": intent.action,
        "side": intent.side,
        "isBuy": intent.is_buy,
        "reduceOnly": intent.reduce_only,
        "size": str(intent.size),
        "notionalUsd": str(intent.notional_usd),
        "marginUsd": str(intent.margin_usd),
        "leverage": str(intent.leverage),
        "marginMode": intent.margin_mode,
        "limitPrice": str(intent.limit_price),
        "sourcePrice": str(intent.source_price) if intent.source_price is not None else None,
        "observedPrice": (
            str(intent.observed_price) if intent.observed_price is not None else None
        ),
        "priceDriftBps": (
            str(intent.price_drift_bps) if intent.price_drift_bps is not None else None
        ),
        "priceSource": intent.price_source,
        "allocationPct": (
            str(intent.allocation_pct) if intent.allocation_pct is not None else None
        ),
        "allocationUsd": (
            str(intent.allocation_usd) if intent.allocation_usd is not None else None
        ),
        "sourcePerpEquityUsd": (
            str(intent.source_perp_equity_usd)
            if intent.source_perp_equity_usd is not None
            else None
        ),
        "sourceExposurePct": (
            str(intent.source_exposure_pct) if intent.source_exposure_pct is not None else None
        ),
        **({"executionTrace": intent.execution_trace} if intent.execution_trace else {}),
        **({"sizing": intent.sizing_audit} if intent.sizing_audit is not None else {}),
        "createdAt": intent.created_at.isoformat(),
    }


def executed_sizing(
    audit: dict[str, Any] | None, notional: Decimal, margin: Decimal
) -> dict[str, Any] | None:
    if not audit:
        return None
    equity = Decimal(audit["accountEquityUsd"])
    return {
        **audit,
        "executedNotionalUsd": str(notional),
        "executedExcessUsd": str(max(notional - Decimal(audit["targetOrderUsd"]), Decimal(0))),
        "executedMarginFraction": str(margin / equity) if equity > 0 else None,
    }
