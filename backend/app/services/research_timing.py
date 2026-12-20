"""Descriptive source holding times and matched paper decisions. Never rank sources."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.research_execution import percentile, timestamp

type Row = dict[str, Any]
LIMIT = 10_000
THRESHOLDS = (500, 1000, 2000, 5000, 10000, 30000, 60000, 300000)
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

# One statement keeps current membership, reconstructed positions and clocks consistent.
# Probe opening times via the (source_wallet, filled_at) index before reading payloads.
SAMPLE = text("""
WITH active AS MATERIALIZED (
    SELECT w.address, w.fill_revision=s.fill_revision AS synced
    FROM watched_wallets w LEFT JOIN source_trade_sync_states s ON s.wallet_address=w.address
    WHERE w.enabled AND w.archived_at IS NULL
), recent AS MATERIALIZED (
    SELECT t.id,t.wallet_address,t.coin,t.side,t.opened_at_ms,t.closed_at_ms,
           t.duration_ms,t.net_pnl_usd
    FROM active a JOIN source_trades t ON t.wallet_address=a.address
    WHERE a.synced AND t.status='closed' AND t.closed_at_ms>=:start AND t.closed_at_ms<:stop
    ORDER BY t.closed_at_ms DESC,t.id DESC LIMIT :take
), population AS (
    SELECT count(*) enabled, count(*) FILTER(WHERE synced) synced FROM active
)
SELECT p.enabled,p.synced,t.wallet_address,t.opened_at_ms,t.closed_at_ms,
       t.duration_ms,t.net_pnl_usd,m.signals,m.observations,
       CASE WHEN m.signals>0 THEN EXISTS (
           SELECT 1 FROM source_trades other WHERE other.wallet_address=t.wallet_address
             AND other.coin=t.coin AND other.side=t.side AND other.opened_at_ms=t.opened_at_ms
             AND other.id<>t.id
       ) END AS ambiguous
FROM population p LEFT JOIN recent t ON true
LEFT JOIN LATERAL (
    SELECT count(DISTINCT (f.source_fill_id,f.sequence_index)) signals,
           jsonb_agg(jsonb_build_object(
               'exchange',f.raw_payload#>>'{trace,exchangeMs}',
               'received',f.raw_payload#>>'{trace,firstReceivedAt}',
               'decision',f.raw_payload#>>'{trace,decidedAt}',
               'depth',jsonb_typeof(f.raw_payload->'depth')='object',
               'executed',f.action IN ('open','flip_open','add')
           )) observations
    FROM paper_copy_fills f
    WHERE f.source_wallet=t.wallet_address AND f.coin=t.coin AND f.side=t.side
      AND f.filled_at=to_timestamp(t.opened_at_ms/1000.0)
      AND f.raw_payload->'opening'='true'::jsonb
      AND f.raw_payload#>>'{trace,paperPath}'='realtime'
) m ON true
ORDER BY t.closed_at_ms DESC,t.id DESC
""")


def milliseconds(at: datetime) -> int:
    return (at - EPOCH) // timedelta(milliseconds=1)


def clocks(row: Row, now: datetime) -> tuple[float, float] | None:
    """An incomplete account fan-out cannot establish the first decision."""
    opened = EPOCH + timedelta(milliseconds=row["opened_at_ms"])
    first = receipt = None
    for part in row["observations"]:
        received = timestamp(part["received"])
        decision = timestamp(part["decision"])
        if (
            part["exchange"] != str(row["opened_at_ms"])
            or received is None
            or decision is None
            or not opened <= received <= decision <= now
            or (receipt is not None and receipt != received)
        ):
            return None
        receipt = received
        first = min(first, decision) if first else decision
    if not first or not receipt:
        return None
    microsecond = timedelta(microseconds=1)
    return (receipt - opened) // microsecond / 1000, (first - opened) // microsecond / 1000


def distribution(values: list[float]) -> Row:
    return {"p50Ms": percentile(values, 0.5), "p95Ms": percentile(values, 0.95)}


def summarize(rows: list[Row], now: datetime) -> Row:
    holds = []
    receipts: list[float] = []
    decisions: list[float] = []
    observed_sources: set[str] = set()
    matched = ambiguous = missing_clocks = books = executed = 0
    before_receipt = before_decision = late_with_entry = 0
    for row in rows:
        duration = row["duration_ms"]
        if (
            duration is None
            or duration < 0
            or row["opened_at_ms"] <= 0
            or row["closed_at_ms"] - row["opened_at_ms"] != duration
        ):
            continue
        holds.append((duration, max(Decimal(0), row["net_pnl_usd"])))
        if not row["signals"]:
            continue
        if row["ambiguous"] or row["signals"] != 1:
            ambiguous += 1
            continue
        matched += 1
        books += any(o["depth"] for o in row["observations"])
        timing = clocks(row, now)
        if timing is None:
            missing_clocks += 1
            continue
        observed_sources.add(row["wallet_address"])
        received, decided = timing
        receipts.append(received)
        decisions.append(decided)
        before_receipt += duration < received
        before_decision += duration < decided
        if any(o["executed"] for o in row["observations"]):
            executed += 1
            late_with_entry += duration < decided

    profit = sum((amount for _, amount in holds), Decimal(0))
    thresholds = []
    for ms in THRESHOLDS:
        gains = [amount for duration, amount in holds if duration <= ms]
        thresholds.append(
            {
                "ms": ms,
                "closed": len(gains),
                "positiveShare": float(sum(gains, Decimal(0)) / profit) if profit else None,
            }
        )
    return {
        "closures": len(rows),
        "sources": len({r["wallet_address"] for r in rows}),
        "valid": len(holds),
        "holding": distribution([duration for duration, _ in holds]),
        "thresholds": thresholds,
        "matched": matched,
        "ambiguous": ambiguous,
        "missingClocks": missing_clocks,
        "timed": len(receipts),
        "timedSources": len(observed_sources),
        "withDepth": books,
        "executed": executed,
        "lateWithEntry": late_with_entry,
        "beforeReceipt": before_receipt,
        "beforeDecision": before_decision,
        "receipt": distribution(receipts),
        "processing": distribution([d - r for d, r in zip(decisions, receipts, strict=True)]),
        "decision": distribution(decisions),
    }


async def timing_report(session: AsyncSession, days: int) -> Row:
    now = datetime.now(UTC)
    result = await session.execute(
        SAMPLE,
        {
            "start": milliseconds(now - timedelta(days=days)),
            "stop": milliseconds(now),
            "take": LIMIT + 1,
        },
    )
    sample = result.mappings().all()
    counts = sample[0]
    rows = [dict(r) for r in sample[:LIMIT] if r["wallet_address"] is not None]
    return {
        "days": days,
        "asOf": now,
        "enabled": counts["enabled"],
        "synced": counts["synced"],
        "limit": LIMIT,
        "truncated": len(sample) > LIMIT,
        **summarize(rows, now),
    }
