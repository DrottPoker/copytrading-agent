"""Spend simulated IOC depth under the same account lock as the resulting fill."""

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.db.models import PaperBookDepth
from app.services.paper_execution_simulator import (
    BookLevel,
    IocFill,
    OrderBook,
    ioc_limit_price,
    simulate_ioc_fill,
)

ZERO = Decimal("0")


def current_book(book: OrderBook | None, settings: Settings, now: datetime) -> bool:
    if not book or not book.exchange_ms or not book.received_at:
        return False
    ttl = settings.trading_copy_market_price_cache_stale_seconds
    age_ms = int(now.timestamp() * 1000) - book.exchange_ms
    return -1000 <= age_ms <= ttl * 1000 and 0 <= (now - book.received_at).total_seconds() <= ttl


def encode_levels(levels: tuple[BookLevel, ...], consumed: Decimal = ZERO) -> list[list[str]]:
    remaining = []
    for level in levels:
        take = min(consumed, level.size)
        consumed -= take
        if take < level.size:
            remaining.append([str(level.price), str(level.size - take)])
    return remaining


def decode_levels(levels: list[list[str]]) -> tuple[BookLevel, ...]:
    return tuple(BookLevel(Decimal(price), Decimal(size)) for price, size in levels)


async def consume_paper_book(
    session: AsyncSession,
    book: OrderBook | None,
    *,
    account_key: str,
    coin: str,
    is_buy: bool,
    size: Decimal,
    observed_price: Decimal,
    settings: Settings,
) -> IocFill | None:
    """Only explicit model mode permits an execution without a book."""
    if not settings.paper_copy_order_book_fills:
        return None
    limit = ioc_limit_price(
        observed_price, is_buy=is_buy, slippage_bps=settings.live_trading_limit_slippage_bps
    )
    state = await session.get(
        PaperBookDepth, (account_key, coin), with_for_update=True, populate_existing=True
    )
    if state is None:
        state = PaperBookDepth(
            account_key=account_key, coin=coin, bids=[], asks=[], unpriced_ms=0, depleted_orders=0
        )
        session.add(state)
    now = datetime.now(UTC)
    if (
        book is None
        or book.exchange_ms is None
        or not current_book(book, settings, now)
        or (state.exchange_ms is not None and book.exchange_ms < state.exchange_ms)
    ):
        if state.unpriced_since is None:
            state.unpriced_since = now
        return IocFill(
            size,
            ZERO,
            None,
            limit,
            book.exchange_ms if book else None,
            book.received_at if book else None,
            unavailable=True,
        )
    if state.unpriced_since:
        state.unpriced_ms += max(0, int((now - state.unpriced_since).total_seconds() * 1000))
        state.unpriced_since = None
    # l2Book exposes exchange time, not an incrementing event ID. Equal times share depth.
    if state.exchange_ms != book.exchange_ms:
        state.exchange_ms = book.exchange_ms
        state.received_at = book.received_at
        state.bids = encode_levels(book.bids)
        state.asks = encode_levels(book.asks)
    available = OrderBook(bids=decode_levels(state.bids), asks=decode_levels(state.asks))
    result = simulate_ioc_fill(available, is_buy=is_buy, size=size, limit_price=limit)
    levels = available.asks if is_buy else available.bids
    rest = encode_levels(levels, result.filled_size)
    if is_buy:
        state.asks = rest
    else:
        state.bids = rest
    # A previous order can leave only prices outside this order's limit.
    original = book.asks if is_buy else book.bids
    inside = bool(original) and (
        original[0].price <= limit if is_buy else original[0].price >= limit
    )
    depleted = result.residual > 0 and (result.filled_size > 0 or not levels or inside)
    if depleted:
        state.depleted_orders += 1
    return replace(
        result, exchange_ms=state.exchange_ms, received_at=state.received_at, depleted=depleted
    )
