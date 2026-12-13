"""List overdue paper funding or check a gap report against a restored archive."""

import argparse
import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.models import PaperFundingExposure as Exposure
from app.db.models import PaperFundingHour as Hour
from app.db.session import get_sessionmaker
from app.services.paper_funding import OBSERVATION_WINDOW, RATE_RETRY


async def gaps(session: AsyncSession, now: datetime) -> list[dict[str, Any]]:
    rows = await session.execute(
        select(Exposure.boundary, Exposure.coin, Hour.oracle, Hour.rate, func.count())
        .select_from(Exposure)
        .outerjoin(Hour, (Hour.coin == Exposure.coin) & (Hour.boundary == Exposure.boundary))
        .where(Exposure.status == "pending", Exposure.boundary <= now - RATE_RETRY)
        .group_by(Exposure.boundary, Exposure.coin, Hour.oracle, Hour.rate)
        .order_by(Exposure.boundary, Exposure.coin)
    )
    return [
        {
            "boundary": boundary.astimezone(UTC).isoformat(),
            "coin": coin,
            "payments": count,
            "missingOracle": oracle is None,
            "missingRate": rate is None,
        }
        for boundary, coin, oracle, rate, count in rows
    ]


async def check_archive(
    session: AsyncSession, report: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    results = []
    for row in report:
        if not row["missingOracle"]:
            continue
        boundary = datetime.fromisoformat(row["boundary"])
        if boundary.utcoffset() is None or boundary != boundary.astimezone(UTC).replace(
            minute=0, second=0, microsecond=0
        ):
            raise ValueError("Expected an hourly boundary with a timezone")
        hour = await session.get(Hour, (row["coin"], boundary))
        observed = hour.observed_at if hour else None
        candidate = (
            hour is not None
            and hour.oracle is not None
            and hour.oracle.is_finite()
            and hour.oracle > 0
            and observed is not None
            and boundary - OBSERVATION_WINDOW <= observed <= boundary
        )
        results.append(
            {
                **row,
                "archiveCandidate": candidate,
                "observedAt": observed.isoformat() if candidate and observed else None,
                "oracle": str(hour.oracle) if candidate and hour else None,
            }
        )
    return results


async def run(path: Path | None) -> None:
    factory = get_sessionmaker()
    if factory is None:
        raise ValueError("Database is not configured")
    network = get_settings().hyperliquid_network
    async with factory() as session:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        if path is None:
            rows = await gaps(session, datetime.now(UTC))
        else:
            report = json.loads(path.read_text(encoding="utf-8-sig"))
            if report["network"] != network:
                raise ValueError("Network mismatch")
            rows = await check_archive(session, report["rows"])
    print(json.dumps({"network": network, "rows": rows}, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-archive", type=Path, metavar="GAP_REPORT")
    asyncio.run(run(parser.parse_args().check_archive))
