"""Spend simulated IOC depth under the same account lock as the resulting fill."""

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.db.models import PaperBookDepth, PaperPosition
from app.integrations.hyperliquid_client import HyperliquidClient
from app.services.paper_execution_simulator import (
    BookLevel,
    IocFill,
    OrderBook,
    ioc_limit_price,
    parse_order_book,
    simulate_ioc_fill,
)
from app.services.trading_core import safe_leverage

logger = logging.getLogger(__name__)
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
    normalized_limit: Decimal | None = None,
    locked_depth: dict[tuple[str, str], PaperBookDepth] | None = None,
) -> IocFill | None:
    """Only explicit model mode permits an execution without a book."""
    if not settings.paper_copy_order_book_fills:
        return None
    limit = (
        normalized_limit
        if normalized_limit is not None
        else ioc_limit_price(
            observed_price, is_buy=is_buy, slippage_bps=settings.live_trading_limit_slippage_bps
        )
    )
    key = (account_key, coin)
    state = locked_depth.get(key) if locked_depth is not None else None
    if state is None:
        state = await session.get(PaperBookDepth, key, with_for_update=True, populate_existing=True)
    if state is None:
        state = PaperBookDepth(
            account_key=account_key, coin=coin, bids=[], asks=[], unpriced_ms=0, depleted_orders=0
        )
        session.add(state)
    if locked_depth is not None:
        locked_depth[key] = state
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


async def load_paper_order_books(
    client: HyperliquidClient,
    *,
    coins: set[str],
    settings: Settings,
) -> dict[str, OrderBook]:
    """Fetch before acquiring locks. Unavailable depth never implies an execution."""

    if not settings.paper_copy_order_book_fills:
        return {}

    async def load(coin: str) -> tuple[str, OrderBook | None]:
        try:
            raw = await client.l2_book(coin=coin)
            if raw.get("coin", coin) != coin:
                return coin, None
            return coin, parse_order_book(raw)
        except Exception as exc:
            logger.warning("paper order book fetch failed coin=%s error=%s", coin, exc)
            return coin, None

    results = await asyncio.gather(*(load(coin) for coin in sorted(coin for coin in coins if coin)))
    return {coin: book for coin, book in results if book is not None}


async def reduce_paper_position(
    session: AsyncSession,
    position: PaperPosition,
    *,
    close_size: Decimal,
    realized_pnl: Decimal,
    fee: Decimal,
) -> Decimal:
    if not ZERO < close_size <= position.size:
        raise ValueError("Invalid reduce-only execution size")
    position.realized_pnl_usd += realized_pnl
    position.fee_usd += fee
    remaining = position.size - close_size
    if remaining == ZERO:
        await session.delete(position)
    else:
        ratio = remaining / position.size
        position.size = remaining
        position.notional_usd *= ratio
        position.margin_usd *= ratio
        position.released_funding_usd += (position.funding_usd - position.released_funding_usd) * (
            1 - ratio
        )
        position.leverage = effective_leverage(
            notional_usd=position.notional_usd,
            margin_usd=position.margin_usd,
            fallback=safe_leverage(position.leverage),
        )
    return remaining


def effective_leverage(
    *,
    notional_usd: Decimal,
    margin_usd: Decimal,
    fallback: Decimal,
) -> Decimal:
    if notional_usd <= ZERO or margin_usd <= ZERO:
        return safe_leverage(fallback)
    return safe_leverage(notional_usd / margin_usd)
