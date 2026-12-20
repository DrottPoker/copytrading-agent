"""Separate execution references, risk marks and settlement observations."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from app.integrations.hyperliquid_client import HyperliquidClient, InfoRequestTiming

type Tiers = tuple[tuple[Decimal, int], ...]
logger = logging.getLogger(__name__)


def number(value: Any, *, positive: bool = True) -> Decimal | None:
    try:
        result = Decimal(str(value))
    except ArithmeticError, ValueError:
        return None
    return result if result.is_finite() and (not positive or result > 0) else None


def margin_tiers(asset: dict[str, Any], tables: dict[int, Any]) -> Tiers:
    leverage = asset.get("maxLeverage")
    table_id = asset.get("marginTableId")
    if type(leverage) is not int or leverage <= 0:
        return ()
    if table_id is None or (table_id == leverage and table_id not in tables):
        return ((Decimal(0), leverage),)
    table = tables.get(table_id) if type(table_id) is int else None
    raw = table.get("marginTiers") if isinstance(table, dict) else None
    if not isinstance(raw, list):
        return ()
    result: Tiers = ()
    for row in raw:
        if not isinstance(row, dict):
            return ()
        lower = number(row.get("lowerBound"), positive=False)
        maximum = row.get("maxLeverage")
        if lower is None or type(maximum) is not int or maximum <= 0:
            return ()
        if not result and (lower != 0 or maximum != leverage):
            return ()
        if result and (lower <= result[-1][0] or maximum > result[-1][1]):
            return ()
        result += ((lower, maximum),)
    return result


@dataclass(frozen=True)
class RiskQuote:
    coin: str
    dex: str
    asset_id: int | None
    collateral_token: int | None
    mid: Decimal | None
    mark: Decimal | None
    oracle: Decimal | None
    funding_rate: Decimal | None
    tiers: Tiers
    source_at: datetime | None
    received_at: datetime
    requested_at: datetime

    def age_seconds(self, now: datetime) -> float:
        oldest = min(self.requested_at, self.source_at or self.received_at)
        return (now - oldest).total_seconds()

    def valid_timestamps(self, now: datetime) -> bool:
        return self.requested_at <= self.received_at <= now and (
            self.source_at is None or self.source_at <= self.received_at + timedelta(seconds=1)
        )

    def fresh(self, now: datetime, ttl: float) -> bool:
        return self.valid_timestamps(now) and self.age_seconds(now) <= ttl


def parse_contexts(
    payload: list[Any],
    *,
    dex: str,
    dex_index: int | None,
    received_at: datetime,
    requested_at: datetime,
) -> dict[str, RiskQuote]:
    if len(payload) != 2 or not isinstance(payload[0], dict) or not isinstance(payload[1], list):
        return {}
    meta, contexts = payload
    assets = meta.get("universe")
    if not isinstance(assets, list) or len(assets) != len(contexts):
        return {}
    tables = {
        row[0]: row[1]
        for row in (meta.get("marginTables") or [])
        if isinstance(row, list) and len(row) == 2 and type(row[0]) is int
    }
    collateral = meta.get("collateralToken")
    result = {}
    for index, (asset, ctx) in enumerate(zip(assets, contexts, strict=True)):
        if not isinstance(asset, dict) or not isinstance(ctx, dict) or asset.get("isDelisted"):
            continue
        coin = asset.get("name")
        if not isinstance(coin, str) or not coin or ctx.get("coin", coin) != coin:
            continue
        if (coin.partition(":")[0] if ":" in coin else "") != dex:
            continue
        if coin in result:
            return {}
        stamp = ctx.get("time", meta.get("time"))
        source = None
        if stamp is not None:
            if type(stamp) is not int or not 0 < stamp < 253402300800000:
                continue
            source = datetime.fromtimestamp(stamp / 1000, UTC)
        asset_id = index if not dex else (100000 + dex_index * 10000 + index if dex_index else None)
        result[coin] = RiskQuote(
            coin,
            dex,
            asset_id,
            collateral if type(collateral) is int else None,
            number(ctx.get("midPx")),
            number(ctx.get("markPx")),
            number(ctx.get("oraclePx")),
            number(ctx.get("funding"), positive=False),
            margin_tiers(asset, tables),
            source,
            received_at,
            requested_at,
        )
    return result


class QuoteCache:
    """One bounded-age fetch per DEX shared by concurrent source batches."""

    def __init__(self) -> None:
        self.quotes: dict[str, dict[str, RiskQuote]] = {}
        self.failures: dict[str, int] = {}
        self.locks: dict[str, asyncio.Lock] = {}
        self.indices: dict[str, int] = {}
        self.index_lock = asyncio.Lock()
        self.index_at: datetime | None = None

    async def load_indices(self, client: HyperliquidClient) -> None:
        async with self.index_lock:
            if self.index_at and datetime.now(UTC) - self.index_at < timedelta(minutes=10):
                return
            try:
                dexes = await client.perp_dexs()
                self.indices = {
                    row["name"]: index
                    for index, row in enumerate(dexes)
                    if isinstance(row, dict) and isinstance(row.get("name"), str)
                }
                self.index_at = datetime.now(UTC)
            except Exception:
                logger.warning("Cannot refresh DEX identifiers")

    async def fetch(
        self, client: HyperliquidClient, coins: set[str], ttl: float
    ) -> dict[str, RiskQuote]:
        dexes: dict[str, set[str]] = {}
        for coin in coins:
            dexes.setdefault(coin.partition(":")[0] if ":" in coin else "", set()).add(coin)
        if any(dexes):
            await self.load_indices(client)

        async def batch(dex: str) -> dict[str, RiskQuote]:
            previous = self.quotes.get(dex)
            failures = self.failures.get(dex, 0)
            async with self.locks.setdefault(dex, asyncio.Lock()):
                start = datetime.now(UTC)
                cached = self.quotes.get(dex)
                # Share one in-flight response even during a market outage.
                if cached is not None and cached is not previous:
                    return cached
                if cached and all(
                    (q := cached.get(coin)) is not None
                    and q.mark is not None
                    and q.fresh(start, ttl / 2)
                    for coin in dexes[dex]
                ):
                    return cached
                # Another waiter already attempted this refresh. A new call
                # can retry immediately without evicting other fresh marks.
                if self.failures.get(dex, 0) != failures:
                    return {}
                try:
                    timing = InfoRequestTiming()
                    data = await client.meta_and_asset_ctxs(dex=dex or None, timing=timing)
                    received = datetime.now(UTC)
                    if (received - start).total_seconds() >= ttl / 2:
                        logger.info(
                            "Slow risk quotes dex=%s attempts=%d budget_ms=%.1f "
                            "transport_ms=%.1f total_ms=%.1f",
                            dex or "default",
                            timing.attempts,
                            timing.budget_ms,
                            timing.transport_ms,
                            (received - start).total_seconds() * 1000,
                        )
                    result = parse_contexts(
                        data,
                        dex=dex,
                        dex_index=self.indices.get(dex),
                        received_at=received,
                        requested_at=timing.dispatched_at or start,
                    )
                except Exception:
                    self.failures[dex] = failures + 1
                    logger.warning("Risk quotes unavailable for dex=%s", dex or "default")
                    return {}
                self.quotes[dex] = result
                return result

        batches = await asyncio.gather(*(batch(dex) for dex in sorted(dexes)))
        return {coin: q for quotes in batches for coin, q in quotes.items() if coin in coins}


def fresh_marks(quotes: dict[str, RiskQuote], ttl: float) -> dict[str, Decimal]:
    now = datetime.now(UTC)
    return {coin: q.mark for coin, q in quotes.items() if q.mark is not None and q.fresh(now, ttl)}
