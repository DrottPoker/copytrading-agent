"""Read-only post-restart checks inside the API container."""

import asyncio
import sys
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.db.models import PaperPosition, PaperRiskQuote
from app.db.session import get_sessionmaker
from app.services.ops_monitoring_service import load_worker_heartbeats
from app.services.paper_risk_service import BENCHMARK_COIN
from app.services.paper_trading_service import get_paper_trading_summary


async def deployment_issues(
    session: AsyncSession, settings: Settings, since: datetime, now: datetime
) -> list[str]:
    issues = []
    workers = await load_worker_heartbeats(session, settings=settings, now=now)
    paper = settings.paper_trading_enabled and settings.paper_copy_enabled
    required = set()
    if paper:
        required.add("paper-copy-recovery")
    if settings.live_trading_enabled:
        required.add("live-copy-recovery")
    for worker in workers:
        if worker.status != "ok" or not worker.started_at or not since <= worker.started_at <= now:
            issues.append(f"{worker.role} heartbeat")
            continue
        if worker.trading_loops:
            for loop in worker.loops:
                if (
                    loop.status == "running"
                    and loop.last_success_at
                    and worker.started_at <= loop.last_success_at <= now
                ):
                    required.discard(loop.name)
    issues.extend(sorted(required))
    if paper:
        markets = set(await session.scalars(select(PaperPosition.coin).distinct()))
        markets.add(BENCHMARK_COIN)
        # Risk marks are persisted on a slower cadence than the in-memory price cache.
        cutoff = max(since, now - timedelta(seconds=2 * settings.paper_copy_risk_check_seconds))
        marked = set(
            await session.scalars(
                select(PaperRiskQuote.coin).where(
                    PaperRiskQuote.received_at.between(cutoff, now),
                    PaperRiskQuote.mark > 0,
                )
            )
        )
        if missing := markets - marked:
            issues.append(f"{len(missing)} markets without fresh risk marks")
    if settings.paper_trading_enabled and not issues:
        # Exercise the dashboard schema with actual pre-upgrade positions.
        await get_paper_trading_summary(
            session,
            settings=settings,
            recent_fill_limit=250,
            include_market_prices=False,
            refresh_allocations=False,
        )
    return issues


async def check(since: datetime) -> int:
    settings = get_settings()
    sessions = get_sessionmaker(settings)
    if sessions is None:
        return 1
    async with sessions() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        issues = await deployment_issues(session, settings, since, datetime.now(UTC))
    if issues:
        print("Waiting for " + ", ".join(issues))
    return int(bool(issues))


if __name__ == "__main__":
    try:
        result = asyncio.run(check(datetime.fromtimestamp(int(sys.argv[1]), UTC)))
    except Exception as exc:
        print(f"Deployment check failed ({type(exc).__name__})")
        result = 1
    sys.exit(result)
