"""Offline single-market IOC stress test on one frozen sequence of book arrivals."""

from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.services.decision_history import digest
from app.services.order_precision import normalize_order, wire_price
from app.services.paper_execution_simulator import (
    BookLevel,
    OrderBook,
    SimulatedPosition,
    ioc_limit_price,
    isolated_liquidation_due,
    liquidation_realized_pnl,
    position_pnl,
    simulate_ioc_fill,
)
from app.services.paper_liquidity import decode_levels, encode_levels

type Positive = Annotated[Decimal, Field(gt=0)]
ZERO = Decimal(0)
TIERS = (250, 1000, 2000, 10000)


class Book(BaseModel):
    model_config = ConfigDict(extra="forbid")
    exchange: int = Field(gt=0)
    received: AwareDatetime
    bids: list[tuple[Positive, Positive]]
    asks: list[tuple[Positive, Positive]]

    def levels(self) -> OrderBook:
        return OrderBook(
            tuple(BookLevel(*row) for row in self.bids),
            tuple(BookLevel(*row) for row in self.asks),
            self.exchange,
            self.received,
        )


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    at: AwareDatetime
    action: Literal["open", "mark", "exit"]
    mark: Positive
    mid: Positive
    book: Book


class Tape(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evidence: Literal["recorded", "synthetic"]
    market: str = Field(min_length=1)
    side: Literal["long", "short"]
    size_decimals: int = Field(ge=0, le=6)
    max_leverage: int = Field(ge=1)
    leverage: Positive
    fee_rate: Decimal = Field(ge=0, lt=1)
    slippage_bps: Decimal = Field(ge=0, lt=10000)
    minimum_usd: Positive
    max_age_ms: int = Field(gt=0)
    observations: list[Observation] = Field(min_length=2)

    @model_validator(mode="after")
    def check_inputs(self) -> Self:
        first = self.observations[0]
        if first.action != "open" or not 1 <= self.leverage <= self.max_leverage:
            raise ValueError("Expected one opening and valid market leverage")
        prior = first
        exiting = False
        for index, row in enumerate(self.observations):
            book = row.book
            if (
                (index and row.action == "open")
                or row.at < prior.at
                or book.exchange < prior.book.exchange
            ):
                raise ValueError("Out-of-order book, arrival or opening")
            if int(row.at.timestamp() // 3600) != int(first.at.timestamp() // 3600):
                raise ValueError("Short capacity tapes must stay inside one UTC funding hour")
            age_ms = (row.at - book.received).total_seconds() * 1000
            exchange_age = int(row.at.timestamp() * 1000) - book.exchange
            if not 0 <= age_ms <= self.max_age_ms or not 0 <= exchange_age <= self.max_age_ms:
                raise ValueError("Future or stale book")
            if book.exchange == prior.book.exchange and (
                book.bids != prior.book.bids or book.asks != prior.book.asks
            ):
                raise ValueError("Conflicting depth for the same exchange time")
            for levels, reverse in [(book.bids, True), (book.asks, False)]:
                prices = [p for p, _ in levels]
                if prices != sorted(set(prices), reverse=reverse) or any(
                    q != q.quantize(Decimal(1).scaleb(-self.size_decimals)) for _, q in levels
                ):
                    raise ValueError("Invalid book order or lot size")
            if book.bids and book.asks and book.bids[0][0] >= book.asks[0][0]:
                raise ValueError("Crossed order book")
            exiting |= row.action == "exit"
            prior = row
        if not exiting:
            raise ValueError("An exit attempt is required")
        return self


def replay(tape: Tape, capital: int, cap: Decimal | None) -> dict[str, Any]:
    rows = tape.observations
    opening = rows[0]
    target = min(Decimal(capital), cap) if cap is not None else Decimal(capital)
    buy = tape.side == "long"
    order = normalize_order(
        size=target / opening.mid,
        limit_price=ioc_limit_price(opening.mid, is_buy=buy, slippage_bps=tape.slippage_bps),
        is_buy=buy,
        reduce_only=False,
        size_decimals=tape.size_decimals,
        price_decimals=6 - tape.size_decimals,
        min_order_notional_usd=tape.minimum_usd,
        min_order_notional_buffer_usd=ZERO,
        adjust_to_min_order=False,
    )
    depth = opening.book.levels()
    fill = simulate_ioc_fill(depth, is_buy=buy, size=order.size, limit_price=order.limit_price)
    size = fill.filled_size
    entry = fill.average_price or ZERO
    margin = entry * size / tape.leverage
    fees = entry * size * tape.fee_rate
    if margin + fees > capital:
        raise ValueError("Insufficient capital at the requested leverage and fee rate")
    held = SimulatedPosition(
        tape.market, tape.side, size, entry, margin, "isolated", ZERO, tape.max_leverage
    )
    realized = exit_value = ZERO
    attempts = partials = liquidations = 0
    due_at: datetime | None = None
    flat_ms = None
    for row in rows[1:]:
        if not held.size:
            break
        if row.book.exchange != depth.exchange_ms:
            depth = row.book.levels()
        forced = isolated_liquidation_due(held, mark_price=row.mark)
        if not forced and row.action != "exit":
            continue
        due_at = due_at or row.at
        attempts += 1
        limit = wire_price(
            ioc_limit_price(row.mid, is_buy=not buy, slippage_bps=tape.slippage_bps),
            is_buy=not buy,
            max_decimal_places=6 - tape.size_decimals,
        )
        result = simulate_ioc_fill(depth, is_buy=not buy, size=held.size, limit_price=limit)
        if result.average_price is None:
            continue
        quantity = result.filled_size
        partials += result.partial
        sold = replace(held, size=quantity, margin_usd=held.margin_usd * quantity / held.size)
        if forced:
            liquidations += 1
            realized += liquidation_realized_pnl(sold, mark_price=result.average_price)
        else:
            realized += position_pnl(
                side=tape.side, entry_price=entry, exit_price=result.average_price, size=quantity
            )
        exit_value += quantity * result.average_price
        fees += quantity * result.average_price * tape.fee_rate
        held = replace(held, size=result.residual, margin_usd=held.margin_usd - sold.margin_usd)
        # Exits always spend the side opposite to the one used by the opening.
        remaining = decode_levels(encode_levels(depth.bids if buy else depth.asks, quantity))
        depth = replace(depth, bids=remaining) if buy else replace(depth, asks=remaining)
        if not held.size:
            flat_ms = round((row.at - due_at).total_seconds() * 1000, 3)
    exited = size - held.size
    unrealized = position_pnl(
        side=tape.side, entry_price=entry, exit_price=rows[-1].mark, size=held.size
    )
    return {
        "capitalUsd": capital,
        "targetUsd": target,
        "requested": order.size,
        "filled": size,
        "unfilledEntry": fill.residual,
        "entryVwap": fill.average_price,
        "marginUsd": margin,
        "exitAttempts": attempts,
        "partialExits": partials,
        "exited": exited,
        "exitVwap": exit_value / exited if exited else None,
        "residual": held.size,
        "liquidationFills": liquidations,
        "timeToFlatMs": flat_ms,
        "feesUsd": fees,
        "markedPnlUsd": realized + unrealized - fees,
    }


def compare(tape: Tape, cap: Decimal | None = None) -> dict[str, Any]:
    if cap is not None and (not cap.is_finite() or cap <= 0):
        raise ValueError("Expected a positive size cap")
    return {
        "evidence": tape.evidence,
        "market": tape.market,
        "inputHash": digest(tape.model_dump(mode="json")),
        "capUsd": cap,
        "tiers": [replay(tape, capital, cap) for capital in TIERS],
    }
