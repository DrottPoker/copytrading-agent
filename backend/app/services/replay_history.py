"""The stored history a strategy replay needs, as one compressed file.

The export only streams rows out of the database, so the heavy work runs on
another machine than production. The file is gzip text with one record a line:
a header, ``w`` wallets, ``s`` daily score snapshots, ``f`` source fills in any
order, and an end marker that proves the export finished.
"""

import gzip
from array import array
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import IO, Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

HEADER = "strategy-replay,1"
END = "end"
EPOCH_ORDINAL = date(1970, 1, 1).toordinal()
DAY_MS = 86_400_000
MISSING = float("nan")

# Only wallets with a daily score can have been a copy source. Spot markets are
# never copied: their coins are written as "@1" or "BASE/QUOTE".
EXPORT_QUERIES = (
    """
    select 'w', address, (extract(epoch from archived_at) * 1000)::bigint
    from watched_wallets
    where address in (select wallet_address from wallet_score_snapshots)
    """,
    """
    select 's', snapshot_date, wallet_address, score,
      score_payload->>'pnlScore', score_payload->>'consistencyScore',
      score_payload->>'riskScore', score_payload->>'copyabilityScore',
      score_payload->>'recencyScore',
      coalesce(score_payload->>'accountValueUsd', score_payload->>'currentAccountValueUsd')
    from wallet_score_snapshots
    """,
    """
    select 'f', wallet_address, coin, timestamp_ms,
      case when side in ('buy', 'long') then size else -size end, price,
      raw_json->>'startPosition'
    from wallet_fills
    where wallet_address in (select wallet_address from wallet_score_snapshots)
      and coin not like '@%' and coin not like '%/%'
    """,
)


@dataclass(frozen=True, slots=True)
class ScoreSnapshot:
    """What was known about one wallet at the end of one UTC day."""

    wallet: str
    # Scores by ranking name; see RANKINGS.
    ranks: tuple[float, ...]
    account_value: float


# The order of the scores in ScoreSnapshot.ranks and in the export.
RANKINGS = ("score", "pnl", "consistency", "risk", "copyability", "recency")


@dataclass(slots=True)
class FillSeries:
    """The fills of one wallet in one coin. Sizes are signed, buys positive."""

    times: array[int] = field(default_factory=lambda: array("q"))
    sizes: array[float] = field(default_factory=lambda: array("d"))
    prices: array[float] = field(default_factory=lambda: array("d"))
    # The signed position before the fill, NaN when it was not reported.
    starts: array[float] = field(default_factory=lambda: array("d"))


@dataclass(slots=True)
class ReplayHistory:
    archived_ms: dict[str, int] = field(default_factory=dict)
    # Snapshots by UTC day number since 1970.
    snapshots: dict[int, list[ScoreSnapshot]] = field(default_factory=dict)
    fills: dict[str, dict[str, FillSeries]] = field(default_factory=dict)
    fill_count: int = 0


def day_number(value: date) -> int:
    return value.toordinal() - EPOCH_ORDINAL


def day_date(day: int) -> date:
    return date.fromordinal(day + EPOCH_ORDINAL)


async def export_history(session: AsyncSession, output: IO[bytes]) -> None:
    """Stream the history from one read-only database snapshot into ``output``."""

    await session.execute(text("set transaction isolation level repeatable read, read only"))
    connection = await session.connection()
    raw: Any = (await connection.get_raw_connection()).driver_connection
    # A low level keeps the export cheap for a server that also trades.
    with gzip.GzipFile(fileobj=output, mode="wb", compresslevel=3, mtime=0) as packed:
        packed.write(f"{HEADER}\n".encode())
        for query in EXPORT_QUERIES:
            await raw.copy_from_query(query, output=packed, format="csv")
        packed.write(f"{END}\n".encode())


def read_history(path: Path) -> ReplayHistory:
    history = ReplayHistory()
    finished = False
    with gzip.open(path, "rt", encoding="utf-8", newline="\n") as lines:
        if next(lines, "").rstrip() != HEADER:
            raise ValueError(f"{path} is not a strategy replay export of this version.")
        for line in lines:
            kind = line[0]
            if kind == "f":
                _, wallet, coin, time, size, price, start = line.rstrip("\n").split(",")
                by_wallet = history.fills.setdefault(coin, {})
                series = by_wallet.get(wallet)
                if series is None:
                    series = by_wallet[wallet] = FillSeries()
                series.times.append(int(time))
                series.sizes.append(float(size))
                series.prices.append(float(price))
                series.starts.append(float(start) if start else MISSING)
                history.fill_count += 1
            elif kind == "s":
                _, day, wallet, *scores, account_value = line.rstrip("\n").split(",")
                history.snapshots.setdefault(day_number(date.fromisoformat(day)), []).append(
                    ScoreSnapshot(
                        wallet=wallet,
                        ranks=tuple(float(score) if score else MISSING for score in scores),
                        account_value=float(account_value) if account_value else 0.0,
                    )
                )
            elif kind == "w":
                _, wallet, archived = line.rstrip("\n").split(",")
                if archived:
                    history.archived_ms[wallet] = int(archived)
            else:
                finished = line.rstrip() == END
    if not finished:
        raise ValueError(f"{path} is incomplete; export it again.")
    return history
