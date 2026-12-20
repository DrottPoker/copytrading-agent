"""Aggregate paper decisions and reconstructed closes in a fixed, private snapshot."""

import argparse
import asyncio
import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_sessionmaker
from app.services.decision_history import canonical, digest

# Receipt times are historical evidence, not proof of transaction visibility.
ENTRY_AUDIT = text("""
WITH entries AS (
    SELECT source_wallet, coin, side, source_fill_id,
           round(extract(epoch FROM filled_at) * 1000)::bigint AS source_ms,
           CASE WHEN pg_input_is_valid(raw_payload #>> '{trace,decidedAt}','timestamptz')
                THEN (raw_payload #>> '{trace,decidedAt}')::timestamptz END AS decision,
           raw_payload #>> '{diagnostics,engineVersion}' AS engine,
           raw_payload #>> '{diagnostics,sourceCheck,status}' AS evidence
    FROM paper_copy_fills
    WHERE created_at >= :start AND created_at < :stop
      AND action IN ('open','add','flip_open')
), matched AS (
    SELECT e.*, t.n, t.trade_key, t.closed_ms, r.last_receipt,
           to_timestamp(t.closed_ms / 1000.0) < e.decision AS late
    FROM entries e
    CROSS JOIN LATERAL (
        SELECT count(*) n, min(trade_key) trade_key, min(closed_at_ms) closed_ms
        FROM source_trades s
        WHERE s.wallet_address=e.source_wallet AND s.coin=e.coin AND s.side=e.side
          AND s.opened_at_ms <= e.source_ms
          AND (s.closed_at_ms IS NULL OR s.closed_at_ms >= e.source_ms)
    ) t
    CROSS JOIN LATERAL (
        SELECT max(received_at) last_receipt FROM wallet_fills w
        WHERE w.wallet_address=e.source_wallet AND w.coin=e.coin AND w.timestamp_ms=t.closed_ms
    ) r
)
SELECT engine, count(*) parts, count(DISTINCT (source_wallet,source_fill_id)) signals,
       count(DISTINCT trade_key) FILTER (WHERE n=1) positions,
       count(*) FILTER (WHERE n<>1 OR decision IS NULL) unclassified,
       count(*) FILTER (WHERE n=1 AND late) late_parts,
       count(DISTINCT trade_key) FILTER (WHERE n=1 AND late) late_positions,
       count(*) FILTER (WHERE evidence='open') checked_open,
       count(*) FILTER (WHERE evidence IS NULL) missing_evidence,
       count(*) FILTER (WHERE evidence='closed') visible_close_violations,
       count(*) FILTER (WHERE n=1 AND late AND last_receipt < decision) received_before,
       count(*) FILTER (WHERE n=1 AND late AND last_receipt >= decision) received_later,
       count(*) FILTER (WHERE n=1 AND late AND last_receipt IS NULL) receipt_unknown
FROM matched GROUP BY engine ORDER BY engine
""")

TIMING = text("""
WITH attempts AS (
    SELECT raw_payload #>> '{diagnostics,engineVersion}' engine,
           raw_payload #>> '{trace,paperPath}' path,
           source_wallet, source_fill_id,
           CASE WHEN action IN ('open','add','flip_open') THEN 'increase'
                WHEN action IN ('close','reduce','flip_close') THEN 'exit'
                ELSE action END kind,
           skipped_reason reason,
           CASE WHEN pg_input_is_valid(t->>'firstReceivedAt','timestamptz')
                THEN (t->>'firstReceivedAt')::timestamptz END received,
           CASE WHEN pg_input_is_valid(t->>'queueAdmittedAt','timestamptz')
                THEN (t->>'queueAdmittedAt')::timestamptz END admitted,
           CASE WHEN pg_input_is_valid(t->>'claimedAt','timestamptz')
                THEN (t->>'claimedAt')::timestamptz END claimed,
           CASE WHEN pg_input_is_valid(t->>'decidedAt','timestamptz')
                THEN (t->>'decidedAt')::timestamptz END decided
    FROM paper_copy_fills CROSS JOIN LATERAL (SELECT raw_payload->'trace' t) tr
    WHERE created_at >= :start AND created_at < :stop
)
SELECT engine,path,CASE WHEN grouping(kind)=1 THEN 'all' ELSE kind END AS kind,
       count(*) parts,
       count(DISTINCT (source_wallet,source_fill_id))
           FILTER (WHERE path IN ('realtime','recovery')) source_signals,
       count(*) FILTER (WHERE reason='source_position_already_closed') prevented,
       count(*) FILTER (WHERE reason='source_lifecycle_unknown') inconclusive,
       count(*) FILTER (WHERE reason='paper_valuation_unavailable') valuation_gaps,
       count(DISTINCT (source_wallet,source_fill_id))
           FILTER (WHERE reason='paper_valuation_unavailable') valuation_signals,
       count(*) FILTER (WHERE reason='recovery_entry_expired') expired,
       count(DISTINCT (source_wallet,source_fill_id))
           FILTER (WHERE reason='recovery_entry_expired') expired_signals,
       count(*) FILTER (WHERE received <= decided) timed,
       count(*) FILTER (WHERE received > decided) reversed,
       count(*) FILTER (WHERE admitted <= claimed AND claimed <= decided) claims,
       percentile_disc(0.95) WITHIN GROUP (ORDER BY extract(epoch FROM claimed-admitted))
           FILTER (WHERE admitted <= claimed AND claimed <= decided) queue_p95_seconds,
       percentile_disc(ARRAY[0.5,0.95,0.99]) WITHIN GROUP (
           ORDER BY extract(epoch FROM decided-received)
       ) FILTER (WHERE received <= decided) decision_seconds
FROM attempts GROUP BY engine,path,ROLLUP(kind) ORDER BY engine,path,kind
""")

GAPS = text("""
SELECT raw_payload #>> '{diagnostics,engineVersion}' engine,
       raw_payload #>> '{trace,paperPath}' path,
       raw_payload #>> '{diagnostics,valuation,stage}' stage,
       raw_payload #>> '{diagnostics,valuation,reason}' reason,
       raw_payload #>> '{diagnostics,valuation,coin}' market,
       count(*) parts, count(DISTINCT (source_wallet,source_fill_id)) signals
FROM paper_copy_fills
WHERE created_at >= :start AND created_at < :stop
  AND skipped_reason='paper_valuation_unavailable'
GROUP BY 1,2,3,4,5 ORDER BY 1,2,3,4,5
""")

FUNDING = text("""
SELECT CASE WHEN e.boundary < :start THEN 'prior' ELSE 'window' END AS period,
       count(DISTINCT e.boundary) hours, count(*) exposures,
       count(*) FILTER (WHERE h.oracle IS NULL) missing_oracles,
       count(*) FILTER (WHERE h.rate IS NULL) missing_rates
FROM paper_funding_exposures e
LEFT JOIN paper_funding_hours h USING(coin,boundary)
WHERE e.status='pending' AND e.boundary < :stop
GROUP BY 1 ORDER BY 1
""")


async def report(session: AsyncSession, start: datetime, stop: datetime) -> dict[str, Any]:
    if start.utcoffset() is None or stop.utcoffset() is None or start >= stop:
        raise ValueError("Provide an increasing interval with explicit UTC offsets")
    params = {"start": start.astimezone(UTC), "stop": stop.astimezone(UTC)}
    await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    await session.execute(text("SET LOCAL lock_timeout='500ms'"))
    await session.execute(text("SET LOCAL statement_timeout='30s'"))
    await session.execute(text("SET LOCAL timezone='UTC'"))
    result: dict[str, Any] = {"version": 2, **params}
    for key, query in (
        ("entries", ENTRY_AUDIT),
        ("timing", TIMING),
        ("valuation", GAPS),
        ("pendingFunding", FUNDING),
    ):
        result[key] = [dict(row) for row in (await session.execute(query, params)).mappings()]
    return {**result, "digest": digest(result)}


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=datetime.fromisoformat, required=True)
    parser.add_argument("--stop", type=datetime.fromisoformat, required=True)
    args = parser.parse_args()
    factory = get_sessionmaker()
    if factory is None:
        raise ValueError("Database is not configured")
    async with factory() as session:
        result = await report(session, args.start, args.stop)
        print(json.dumps(json.loads(canonical(result)), indent=2))


if __name__ == "__main__":
    asyncio.run(main())
