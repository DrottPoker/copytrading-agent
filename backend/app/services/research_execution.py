"""Execution evidence for a reset-aware account window. Never return individual fills."""

from collections import defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from math import ceil
from statistics import median
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PaperTradingAccount
from app.services.copy_outcomes import ENTRY_FILL_ACTIONS, EXIT_FILL_ACTIONS

type Row = dict[str, Any]
PATHS = ("realtime", "recovery", "retry")

# Match the same inclusive source interval as the weekly audit. Only entries
# already inside the bounded decision sample can participate.
CLOSES = text("""
SELECT f.id, count(s.id) matches, min(s.closed_at_ms) closed_ms
FROM paper_copy_fills f
LEFT JOIN source_trades s ON s.wallet_address=f.source_wallet
    AND s.coin=f.coin AND s.side=f.side
    AND s.opened_at_ms <= round(extract(epoch FROM f.filled_at)*1000)
    AND (s.closed_at_ms IS NULL OR s.closed_at_ms >= round(extract(epoch FROM f.filled_at)*1000))
WHERE f.id = ANY(CAST(:ids AS uuid[]))
GROUP BY f.id
""")

# Funding follows the opening policy, even for an opening before this window.
# An old position without an unambiguous link gets its own unknown bucket.
FUNDING = text("""
WITH openings AS (
    SELECT f.raw_payload->>'positionId' id,
           CASE WHEN p.engine_version IS NULL
                     OR f.raw_payload#>>'{diagnostics,engineVersion}' IS NULL
                     OR p.engine_version=f.raw_payload#>>'{diagnostics,engineVersion}'
                THEN coalesce(p.engine_version,f.raw_payload#>>'{diagnostics,engineVersion}')
           END engine,
           f.raw_payload#>>'{trace,paperPath}' path
    FROM paper_copy_fills f LEFT JOIN copy_policies p ON p.fingerprint=f.policy_fingerprint
    WHERE f.account_key=:key AND f.balance_epoch=:epoch AND f.action IN ('open','flip_open')
      AND f.raw_payload->>'positionId' IS NOT NULL
), origins AS (
    SELECT id, min(engine) engine, min(path) path FROM openings GROUP BY id HAVING count(*)=1
)
SELECT engine, CASE WHEN path IN ('realtime','recovery','retry') THEN path ELSE 'unknown' END path,
       count(*) enabled, count(*) FILTER(WHERE e.status <> 'settled') unresolved,
       count(DISTINCT e.boundary) FILTER(WHERE e.status <> 'settled') hours
FROM paper_funding_exposures e LEFT JOIN origins ON origins.id=e.position_id::text
WHERE e.account_key=:key AND e.epoch=:epoch AND e.boundary BETWEEN :start AND :stop
  AND e.status IN ('settled','captured','pending')
GROUP BY 1,2 ORDER BY 1,2
""")


def timestamp(value: Any) -> datetime | None:
    try:
        at = datetime.fromisoformat(value)
        return at if at.tzinfo else None
    except ValueError, TypeError, OverflowError:
        return None


def elapsed(start: datetime | None, end: datetime | None) -> float | None:
    if start and end and end >= start:
        return (end - start).total_seconds() * 1000
    return None


def percentile(values: list[float], quantile: float) -> float | None:
    return round(sorted(values)[ceil(len(values) * quantile) - 1], 3) if values else None


def positive(value: Any) -> Decimal | None:
    try:
        amount = Decimal(value)
        return amount if amount.is_finite() and amount > 0 else None
    except TypeError, InvalidOperation:
        return None


def visible_depth(row: Row, decision: datetime | None) -> Decimal | None:
    """Total visible opposite-side notional at receipt, before consumption."""
    book = row.get("depth")
    if not isinstance(book, dict) or not decision or row["side"] not in {"long", "short"}:
        return None
    received = timestamp(book.get("received"))
    exchange = book.get("exchange")
    if (
        not received
        or received > decision
        or type(exchange) is not int
        or not 0 < exchange <= received.timestamp() * 1000
    ):
        return None
    buying = row["side"] == "long"
    levels = book.get("asks" if buying else "bids")
    if not isinstance(levels, list):
        return None
    notional = Decimal(0)
    last = None
    for level in levels:
        if (
            not isinstance(level, list)
            or len(level) != 2
            or not all(isinstance(v, str) for v in level)
        ):
            return None
        price, size = map(positive, level)
        if not price or not size:
            return None
        if last is not None and (price <= last if buying else price >= last):
            return None
        notional += price * size
        last = price
    return notional


def metrics(rows: list[Row]) -> Row:
    delays: list[float] = []
    depths: list[Decimal] = []
    flat: list[float] = []
    increases = classified = late = verified = violations = 0
    executed = priced = requested = partial = closes = 0
    shortfall = Decimal(0)
    for row in rows:
        decision = timestamp(row["decided"])
        delta = elapsed(timestamp(row["received"]), decision)
        if delta is not None:
            delays.append(delta)
        action = row["action"]
        entry = action in ENTRY_FILL_ACTIONS
        if entry:
            increases += 1
            depth = visible_depth(row, decision)
            if depth is not None:
                depths.append(depth)
            verified += row["evidence"] == "open"
            violations += row["evidence"] == "closed"
            if decision and row.get("matches") == 1:
                classified += 1
                closed = row["closed_ms"]
                if closed is not None and closed < decision.timestamp() * 1000:
                    late += 1
        elif action not in EXIT_FILL_ACTIONS:
            continue
        executed += 1
        if action in ("close", "flip_close"):
            closes += 1
            if action == "flip_close" or positive(row["ratio"]) == 1:
                duration = elapsed(row["filled_at"], timestamp(row["simulated"]))
                if duration is not None:
                    flat.append(duration)
        size = positive(row["size"])
        request = positive(row["request"])
        if size and request and size <= request:
            requested += 1
            partial += size < request
        price = positive(row["price"])
        source = positive(row["source_price"])
        if size and price and source and row["side"] in {"long", "short"}:
            priced += 1
            buy = (row["side"] == "long") == entry
            shortfall += (price - source) * size * (1 if buy else -1)
    return {
        "parts": len(rows),
        "prevented": sum(r["skipped_reason"] == "source_position_already_closed" for r in rows),
        "uncertain": sum(r["skipped_reason"] == "source_lifecycle_unknown" for r in rows),
        "entries": increases,
        "bookEntries": len(depths),
        "medianDepthUsd": median(depths) if depths else None,
        "verifiedOpen": verified,
        "closedEvidence": violations,
        "classified": classified,
        "late": late,
        "timed": len(delays),
        "p50Ms": percentile(delays, 0.5),
        "p95Ms": percentile(delays, 0.95),
        "p99Ms": percentile(delays, 0.99),
        "fullCloses": closes,
        "flatTimed": len(flat),
        "flatP95Ms": percentile(flat, 0.95),
        "executed": executed,
        "priced": priced,
        "shortfallUsd": shortfall if priced else None,
        "requested": requested,
        "partial": partial,
    }


async def execution_report(
    session: AsyncSession,
    account: PaperTradingAccount,
    rows: list[Row],
    since: datetime,
    now: datetime,
) -> Row:
    entries = {r["id"]: r for r in rows if r["action"] in ENTRY_FILL_ACTIONS}
    if entries:
        for identity, matches, closed in await session.execute(CLOSES, {"ids": list(entries)}):
            entries[identity].update(matches=matches, closed_ms=closed)
    groups: dict[tuple[str | None, str], list[Row]] = defaultdict(list)
    for row in rows:
        path = row["path"] if row["path"] in PATHS else "unknown"
        groups[row["engine"], path].append(row)
    funding = await session.execute(
        FUNDING, {"key": account.key, "epoch": account.balance_epoch, "start": since, "stop": now}
    )
    return {
        "execution": [
            {"engine": engine, "path": path, **metrics(items)}
            for (engine, path), items in groups.items()
        ],
        "fundingOrigins": [dict(r) for r in funding.mappings()],
    }
