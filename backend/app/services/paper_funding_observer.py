"""Capture hourly paper oracles independently of risk passes and account locks."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from time import monotonic_ns

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.db.models import PaperPosition
from app.integrations.hyperliquid_client import HyperliquidClient
from app.services.paper_funding import OBSERVATION_WINDOW, observation_boundary, store_oracle
from app.services.risk_quotes import parse_contexts

logger = logging.getLogger(__name__)
type Sessions = async_sessionmaker[AsyncSession]
INTERVAL = timedelta(seconds=8)


def next_sample(now: datetime, last: datetime | None) -> tuple[datetime, datetime]:
    boundary = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    start = boundary - OBSERVATION_WINDOW
    # Join immediately on startup. Skip missed attempts after a slow pass.
    at = max(now, start)
    if last is not None and start <= last < boundary:
        at = max(at, last + INTERVAL)
    if at >= boundary:
        boundary += timedelta(hours=1)
        at = boundary - OBSERVATION_WINDOW
    return at, boundary


async def observe_markets(
    sessions: Sessions,
    client: HyperliquidClient,
    boundary: datetime,
    ttl: float,
    *,
    scheduled: datetime | None = None,
) -> None:
    started = datetime.now(UTC)
    discovery = monotonic_ns()
    async with sessions() as session:
        coins = set(await session.scalars(select(PaperPosition.coin).distinct()))
    logger.info(
        "Funding boundary=%s scheduled=%s started=%s lag_ms=%.1f held=%d discovery_ms=%.1f",
        boundary,
        scheduled or started,
        started,
        (started - (scheduled or started)).total_seconds() * 1000,
        len(coins),
        (monotonic_ns() - discovery) / 1e6,
    )
    groups: dict[str, set[str]] = {}
    for coin in coins:
        groups.setdefault(coin.partition(":")[0] if ":" in coin else "", set()).add(coin)

    async def sample(dex: str, markets: set[str]) -> None:
        start = datetime.now(UTC)
        if not boundary - OBSERVATION_WINDOW <= start < boundary:
            logger.warning(
                "Funding outside window boundary=%s dex=%s start=%s held=%d",
                boundary,
                dex or "default",
                start,
                len(markets),
            )
            return
        stage = "request"
        request = monotonic_ns()
        try:
            async with asyncio.timeout(min(ttl, (boundary - start).total_seconds(), 5)):
                data = await client.meta_and_asset_ctxs(dex=dex or None)
            received = datetime.now(UTC)
            request_ms = (monotonic_ns() - request) / 1e6
            stage = "parse"
            quotes = parse_contexts(
                data, dex=dex, dex_index=None, received_at=received, requested_at=start
            )
            valid = []
            rejected = {}
            for coin in sorted(markets):
                q = quotes.get(coin)
                if q is None:
                    rejected[coin] = "missing_context"
                elif q.oracle is None:
                    rejected[coin] = "missing_oracle"
                elif not q.fresh(received, ttl):
                    rejected[coin] = "stale_or_invalid"
                elif observation_boundary(q) != boundary:
                    rejected[coin] = "outside_window"
                else:
                    valid.append(q)
            stage = "commit"
            storing = monotonic_ns()
            written = 0
            if valid:
                async with sessions.begin() as session:
                    for q in valid:
                        written += int(await store_oracle(session, q))
            logger.log(
                logging.WARNING if rejected else logging.INFO,
                "Funding boundary=%s dex=%s fresh=%d held=%d rejected=%s requested=%s "
                "received=%s request_ms=%.1f written=%d unchanged=%d storage_ms=%.1f",
                boundary,
                dex or "default",
                len(valid),
                len(markets),
                rejected,
                start,
                received,
                request_ms,
                written,
                len(valid) - written,
                (monotonic_ns() - storing) / 1e6,
            )
        except Exception as exc:
            logger.warning(
                "Funding sample failed boundary=%s dex=%s error=%s stage=%s elapsed_ms=%.1f",
                boundary,
                dex or "default",
                type(exc).__name__,
                stage,
                (monotonic_ns() - request) / 1e6,
            )

    async with asyncio.TaskGroup() as tasks:
        for dex, markets in groups.items():
            tasks.create_task(sample(dex, markets))


async def run_funding_observer(sessions: Sessions, stop: asyncio.Event, settings: Settings) -> None:
    last = None
    scheduled = None
    async with HyperliquidClient(settings) as client:
        while not stop.is_set():
            now = datetime.now(UTC)
            at, boundary = next_sample(now, last)
            if at > now:
                scheduled = at
                try:
                    await asyncio.wait_for(stop.wait(), (at - now).total_seconds())
                except TimeoutError:
                    if datetime.now(UTC) >= boundary:
                        logger.warning(
                            "Funding window missed boundary=%s scheduled=%s", boundary, at
                        )
                continue
            last = now
            try:
                async with asyncio.timeout(INTERVAL.total_seconds()):
                    await observe_markets(
                        sessions,
                        client,
                        boundary,
                        settings.trading_copy_market_price_cache_stale_seconds,
                        scheduled=scheduled,
                    )
            except TimeoutError:
                logger.warning("Funding observation timed out boundary=%s", boundary)
            scheduled = None
