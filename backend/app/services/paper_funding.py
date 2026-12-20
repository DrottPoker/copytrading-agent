"""Settlement inputs for positions held immediately before an hourly boundary."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import monotonic_ns

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PaperFundingExposure as Exposure
from app.db.models import PaperFundingHour as Hour
from app.db.models import PaperPosition, PaperRiskQuote, PaperTradingAccount
from app.integrations.hyperliquid_client import HyperliquidClient
from app.services.market_price_cache import dex_from_coin
from app.services.risk_quotes import RiskQuote, number

logger = logging.getLogger(__name__)
OBSERVATION_WINDOW = timedelta(seconds=30)
RATE_RETRY = timedelta(minutes=1)


async def store_quotes(
    session: AsyncSession, quotes: dict[str, RiskQuote], ttl: float, now: datetime
) -> None:
    """Keep mark metadata separate from L2 depth. Never backdate a later oracle."""
    for coin, q in sorted(quotes.items()):
        if not q.fresh(now, ttl):
            continue
        row = insert(PaperRiskQuote).values(
            coin=coin,
            dex=q.dex,
            asset_id=q.asset_id,
            collateral_token=q.collateral_token,
            mid=q.mid,
            mark=q.mark,
            oracle=q.oracle,
            funding_rate=q.funding_rate,
            source_at=q.source_at,
            received_at=q.received_at,
            tiers=[[str(lower), str(leverage)] for lower, leverage in q.tiers],
        )
        await session.execute(
            row.on_conflict_do_update(
                index_elements=["coin"],
                set_={
                    c.name: row.excluded[c.name]
                    for c in PaperRiskQuote.__table__.columns
                    if c.name != "coin"
                },
                where=PaperRiskQuote.received_at < q.received_at,
            )
        )
        await store_oracle(session, q)


def observation_boundary(q: RiskQuote) -> datetime | None:
    observed = q.source_at or q.received_at
    boundary = observed.replace(minute=0, second=0, microsecond=0)
    if observed > boundary:
        boundary += timedelta(hours=1)
    if q.oracle is None or boundary - observed > OBSERVATION_WINDOW or q.received_at > boundary:
        return None
    return boundary


async def store_oracle(session: AsyncSession, q: RiskQuote) -> bool:
    boundary = observation_boundary(q)
    if boundary is None:
        return False
    observed = q.source_at or q.received_at
    quote = insert(Hour).values(
        coin=q.coin, boundary=boundary, oracle=q.oracle, observed_at=observed
    )
    written = await session.scalar(
        quote.on_conflict_do_update(
            index_elements=["coin", "boundary"],
            set_={"oracle": q.oracle, "observed_at": observed},
            where=and_(
                Hour.checked_at.is_(None),
                Hour.rate.is_(None),
                or_(Hour.observed_at.is_(None), Hour.observed_at < observed),
            ),
        ).returning(Hour.coin)
    )
    return written is not None


async def stage_hours(
    session: AsyncSession, *, now: datetime, enabled: bool
) -> dict[str, datetime]:
    """The database freezes crossed hours on every size change, close and sweep."""
    boundary = now.replace(minute=0, second=0, microsecond=0)
    await session.execute(
        update(PaperPosition)
        .where(PaperPosition.funding_through < boundary)
        .values(funding_through=boundary, updated_at=PaperPosition.updated_at)
    )
    await session.execute(
        update(Exposure)
        .where(Exposure.status == "captured")
        .values(status="pending" if enabled else "disabled")
    )
    if not enabled:
        return {}
    await session.execute(
        update(Exposure)
        .where(
            Exposure.status == "pending",
            Exposure.account_key == PaperTradingAccount.key,
            or_(
                Exposure.epoch != PaperTradingAccount.balance_epoch,
                PaperTradingAccount.archived_at.is_not(None),
            ),
        )
        .values(status="superseded")
        .execution_options(synchronize_session=False)
    )
    due = select(Exposure.coin, Exposure.boundary).where(Exposure.status == "pending").distinct()
    await session.execute(
        insert(Hour).from_select(["coin", "boundary"], due).on_conflict_do_nothing()
    )
    rows = await session.execute(
        select(
            Hour.coin,
            func.coalesce(
                func.min(Hour.boundary).filter(Hour.checked_at.is_(None)), func.min(Hour.boundary)
            ),
        )
        .join(Exposure, and_(Exposure.coin == Hour.coin, Exposure.boundary == Hour.boundary))
        .where(
            Exposure.status == "pending",
            Hour.boundary <= now - RATE_RETRY,
            Hour.rate.is_(None),
            or_(Hour.checked_at.is_(None), Hour.checked_at <= now - RATE_RETRY),
        )
        .group_by(Hour.coin)
        .order_by(func.min(Hour.checked_at).asc().nullsfirst(), Hour.coin)
        .limit(64)
    )
    return {coin: hour for coin, hour in rows}


async def fetch_rates(
    client: HyperliquidClient, due: dict[str, datetime], *, log_requests: bool = False
) -> dict[str, dict[datetime, Decimal]]:
    limit = asyncio.Semaphore(6)

    async def history(coin: str) -> dict[datetime, Decimal]:
        queued = monotonic_ns()
        try:
            async with limit:
                started = monotonic_ns()
                requested_at = datetime.now(UTC)
                rows = await client.funding_history(
                    coin=coin, start_time_ms=int(due[coin].timestamp() * 1000)
                )
                received_at = datetime.now(UTC)
                elapsed = (monotonic_ns() - started) / 1e6
        except Exception as exc:
            logger.warning(
                "Funding unavailable for %s boundary=%s dex=%s error=%s elapsed_ms=%.1f",
                coin,
                due[coin],
                dex_from_coin(coin) or "default",
                type(exc).__name__,
                (monotonic_ns() - queued) / 1e6,
            )
            return {}
        rates = {}
        for row in rows:
            if not isinstance(row, dict) or row.get("coin", coin) != coin:
                continue
            stamp = row.get("time")
            if type(stamp) is not int or not 0 < stamp < 253402300800000:
                continue
            at = datetime.fromtimestamp(stamp / 1000, UTC)
            rate = number(row.get("fundingRate"), positive=False)
            if at.minute == 0 and rate is not None:
                rates[at.replace(second=0, microsecond=0)] = rate
        if log_requests:
            logger.info(
                "Funding history boundary=%s dex=%s requested=%s received=%s "
                "queue_ms=%.1f request_ms=%.1f published=%s",
                due[coin],
                dex_from_coin(coin) or "default",
                requested_at,
                received_at,
                (started - queued) / 1e6,
                elapsed,
                due[coin] in rates,
            )
        return rates

    batches = await asyncio.gather(*(history(c) for c in due))
    return dict(zip(due, batches, strict=True))


async def record_rates(
    session: AsyncSession,
    rates: dict[str, dict[datetime, Decimal]],
    due: dict[str, datetime],
    now: datetime,
) -> None:
    if not rates:
        return
    hours = await session.scalars(
        select(Hour)
        .where(Hour.coin.in_(rates), Hour.rate.is_(None), Hour.boundary <= now - RATE_RETRY)
        .order_by(Hour.coin, Hour.boundary)
        .with_for_update()
    )
    for hour in hours:
        hour.rate = rates[hour.coin].get(hour.boundary)
        if hour.rate is not None or hour.boundary == due[hour.coin]:
            hour.checked_at = now
