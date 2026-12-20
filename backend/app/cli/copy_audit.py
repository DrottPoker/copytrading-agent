"""Aggregate paper decisions and reconstructed closes in a fixed, private snapshot."""

import argparse
import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_sessionmaker
from app.services.decision_history import canonical, digest
from app.services.paper_ledger import MAX_DIFFERENCE
from app.services.paper_recovery import pending_exit_summary

# Receipt times are historical evidence, not proof of transaction visibility.
ENTRY_AUDIT = text("""
WITH entries AS (
    SELECT source_wallet, coin, side, source_fill_id,
           round(extract(epoch FROM filled_at) * 1000)::bigint AS source_ms,
           CASE WHEN raw_payload #>> '{trace,decidedAt}' ~ '(Z|[+-][0-9]{2}:[0-9]{2})$'
                     AND pg_input_is_valid(raw_payload #>> '{trace,decidedAt}','timestamptz')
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
           floor(extract(epoch FROM created_at - CAST(:start AS timestamptz)) / 86400) day_offset,
           raw_payload #>> '{diagnostics,valuation,reason}' valuation_issue,
           source_wallet, source_fill_id,
           CASE WHEN action IN ('open','add','flip_open') THEN 'increase'
                WHEN action IN ('close','reduce','flip_close') THEN 'exit'
                ELSE action END kind,
           skipped_reason reason,
           CASE WHEN t->>'firstReceivedAt' ~ '(Z|[+-][0-9]{2}:[0-9]{2})$'
                     AND pg_input_is_valid(t->>'firstReceivedAt','timestamptz')
                THEN (t->>'firstReceivedAt')::timestamptz END received,
           CASE WHEN t->>'queueAdmittedAt' ~ '(Z|[+-][0-9]{2}:[0-9]{2})$'
                     AND pg_input_is_valid(t->>'queueAdmittedAt','timestamptz')
                THEN (t->>'queueAdmittedAt')::timestamptz END admitted,
           CASE WHEN t->>'claimedAt' ~ '(Z|[+-][0-9]{2}:[0-9]{2})$'
                     AND pg_input_is_valid(t->>'claimedAt','timestamptz')
                THEN (t->>'claimedAt')::timestamptz END claimed,
           CASE WHEN t->>'decidedAt' ~ '(Z|[+-][0-9]{2}:[0-9]{2})$'
                     AND pg_input_is_valid(t->>'decidedAt','timestamptz')
                THEN (t->>'decidedAt')::timestamptz END decided
    FROM paper_copy_fills CROSS JOIN LATERAL (SELECT raw_payload->'trace' t) tr
    WHERE created_at >= :start AND created_at < :stop
), measured AS (
    SELECT *, isfinite(received) AND isfinite(decided) AND received <= decided timed,
           isfinite(admitted) AND isfinite(claimed) AND isfinite(decided)
               AND admitted <= claimed AND claimed <= decided ordered_claim
    FROM attempts
), spread AS (
    SELECT *, max(decided) OVER signal - min(decided) OVER signal AS elapsed,
           row_number() OVER signal AS part_number, count(*) OVER signal AS signal_size,
           count(decided) OVER signal AS decided_count
    FROM measured WINDOW signal AS (PARTITION BY engine,path,source_wallet,source_fill_id)
)
SELECT engine,path,CASE WHEN grouping(kind)=1 THEN 'all' ELSE kind END AS kind,
       count(*) parts,
       count(DISTINCT day_offset) active_days,
       count(DISTINCT (source_wallet,source_fill_id))
           FILTER (WHERE path IN ('realtime','recovery')) source_signals,
       count(*) FILTER (WHERE reason='source_position_already_closed') prevented,
       count(*) FILTER (WHERE reason='source_lifecycle_unknown') inconclusive,
       count(*) FILTER (WHERE reason='paper_valuation_unavailable') valuation_gaps,
       count(DISTINCT (source_wallet,source_fill_id))
           FILTER (WHERE reason='paper_valuation_unavailable') valuation_signals,
       count(DISTINCT (source_wallet,source_fill_id))
           FILTER (WHERE valuation_issue='stale_mark') stale_signals,
       count(*) FILTER (WHERE reason='recovery_entry_expired') expired,
       count(DISTINCT (source_wallet,source_fill_id))
           FILTER (WHERE reason='recovery_entry_expired') expired_signals,
       count(*) FILTER (WHERE timed) timed,
       count(*) FILTER (WHERE received > decided) reversed,
       count(*) FILTER (WHERE ordered_claim) claims,
       count(*) FILTER (WHERE timed AND ordered_claim AND received <= admitted) complete_clocks,
       CASE WHEN grouping(kind)=1 THEN
           percentile_disc(0.95) WITHIN GROUP (ORDER BY extract(epoch FROM elapsed))
               FILTER (WHERE part_number=1 AND signal_size>1 AND decided_count=signal_size
                       AND path IN ('realtime','recovery'))
       END signal_spread_p95_seconds,
       percentile_disc(0.95) WITHIN GROUP (ORDER BY extract(epoch FROM claimed-admitted))
           FILTER (WHERE ordered_claim) queue_p95_seconds,
       percentile_disc(ARRAY[0.5,0.95,0.99]) WITHIN GROUP (
           ORDER BY extract(epoch FROM decided-received)
       ) FILTER (WHERE timed) decision_seconds
FROM spread GROUP BY engine,path,ROLLUP(kind) ORDER BY engine,path,kind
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


SKIPS = text("""
SELECT raw_payload #>> '{diagnostics,engineVersion}' engine,
       raw_payload #>> '{trace,paperPath}' path, skipped_reason reason, count(*) parts,
       count(DISTINCT (source_wallet,source_fill_id)) signals
FROM paper_copy_fills
WHERE created_at >= :start AND created_at < :stop AND action='skip'
GROUP BY 1,2,3 ORDER BY 1,2,3
""")

EVENTS = text("""
WITH cohort AS (
    SELECT id::text id, action, skipped_reason, raw_payload->'trace' trace
    FROM paper_copy_fills WHERE created_at >= :start AND created_at < :stop
), observations AS (
    SELECT data->>'id' id, observed_at, data FROM paper_execution_events
    WHERE observed_at >= :start
)
SELECT count(DISTINCT c.id) parts, count(e.id) events,
       count(*) FILTER (WHERE e.id IS NULL) missing,
       count(*) FILTER (WHERE e.observed_at >= :stop) recorded_after_window,
       count(*) FILTER (WHERE e.id IS NOT NULL AND (
           c.action IS DISTINCT FROM e.data->>'action'
           OR c.skipped_reason IS DISTINCT FROM e.data->>'reason'
           OR c.trace IS DISTINCT FROM e.data->'trace')) changed
FROM cohort c LEFT JOIN observations e USING(id)
""")

FUNDING_COVERAGE = text("""
SELECT count(DISTINCT e.boundary) held_hours, count(*) exposures,
       (SELECT count(*) FROM paper_funding_payments x
        WHERE x.funding_time >= :start AND x.funding_time < :stop
          AND NOT EXISTS (SELECT 1 FROM paper_funding_exposures y
              WHERE (y.position_id,y.boundary)=(x.position_id,x.funding_time))) orphan_payments,
       count(*) FILTER (WHERE e.status IN ('captured','pending')) unresolved,
       count(*) FILTER (WHERE e.status IN ('captured','pending')
           AND e.boundary <= CAST(:stop AS timestamptz) - interval '1 minute') overdue,
       count(*) FILTER (WHERE e.status NOT IN ('captured','pending','settled')) excluded,
       count(*) FILTER (WHERE h.oracle IS NULL) missing_oracles,
       count(*) FILTER (WHERE h.oracle IS NOT NULL AND (
           h.oracle <= 0 OR h.oracle >= 'Infinity'::numeric OR h.observed_at IS NULL
           OR h.observed_at NOT BETWEEN e.boundary - interval '30 seconds' AND e.boundary
       )) invalid_oracles,
       count(*) FILTER (WHERE h.rate IS NULL) missing_rates,
       count(*) FILTER (WHERE e.status='settled') settled,
       count(p.id) payments,
       count(*) FILTER (WHERE (e.status='settled') <> (p.id IS NOT NULL)
           OR (p.id IS NOT NULL AND (
               (p.account_key,p.coin,p.side,p.source_wallet,p.size,p.price,p.funding_rate)
               IS DISTINCT FROM
               (e.account_key,e.coin,e.side,e.source_wallet,e.size,h.oracle,h.rate)
           ))) mismatches
FROM paper_funding_exposures e
LEFT JOIN paper_funding_hours h USING(coin,boundary)
LEFT JOIN paper_funding_payments p ON p.position_id=e.position_id AND p.funding_time=e.boundary
WHERE e.boundary >= :start AND e.boundary < :stop
""")

LEDGER = text("""
WITH totals AS (
    SELECT account_id, epoch, sum(amount_usd) cash,
           coalesce(sum(amount_usd) FILTER (WHERE kind='funding'),0) funding
    FROM paper_cash_events GROUP BY account_id,epoch
)
SELECT count(*) accounts, count(*) FILTER (WHERE a.ledger_blocked_at IS NOT NULL) blocked,
       count(*) FILTER (WHERE t.cash IS NULL OR t.cash IS DISTINCT FROM e.cash_usd
           OR abs(a.cash_balance_usd-t.cash) > :tolerance) cash_mismatches,
       count(*) FILTER (WHERE t.funding IS DISTINCT FROM a.funding_usd) funding_differences,
       count(*) FILTER (WHERE t.funding IS NULL
           OR abs(t.funding-a.funding_usd) > :tolerance) funding_mismatches,
       (SELECT count(*) FROM paper_funding_payments p
        JOIN paper_trading_accounts owner ON owner.key = p.account_key
        LEFT JOIN paper_cash_events ce ON ce.account_id=owner.account_id
           AND ce.kind='funding' AND ce.event_key='funding:' || p.id
        WHERE ce.amount_usd IS DISTINCT FROM p.amount_usd) payment_event_mismatches
FROM paper_trading_accounts a
LEFT JOIN paper_cash_epochs e ON (e.account_id,e.epoch)=(a.account_id,a.balance_epoch)
LEFT JOIN totals t ON (t.account_id,t.epoch)=(a.account_id,a.balance_epoch)
WHERE a.archived_at IS NULL
""")


def weekly_latency(result: dict[str, Any], engine: str) -> dict[str, Any]:
    rows = {
        r["kind"]: r for r in result["timing"] if r["engine"] == engine and r["path"] == "realtime"
    }
    week = result["stop"] - result["start"] == timedelta(days=7)
    groups = {}
    for kind in ("all", "increase", "exit"):
        row = rows.get(kind)
        if not row:
            groups[kind] = {"parts": 0, "status": "no_samples"}
            continue
        if row["complete_clocks"] != row["parts"]:
            status = "incomplete_clocks"
        elif row["decision_seconds"][1] >= 2:
            status = "above_or_at_target"
        elif not week:
            status = "partial_window"
        elif row["active_days"] < 7:
            status = "inactive_days"
        else:
            status = "observed_below_target"
        groups[kind] = {**row, "status": status}
    return {"engine": engine, "sevenDays": week, "groups": groups}


def next_boundary(t: datetime) -> datetime:
    hour = t.replace(minute=0, second=0, microsecond=0)
    return hour if hour == t else hour + timedelta(hours=1)


async def report(
    session: AsyncSession, start: datetime, stop: datetime, *, engine: str | None = None
) -> dict[str, Any]:
    if start.utcoffset() is None or stop.utcoffset() is None or start >= stop:
        raise ValueError("Provide an increasing interval with explicit UTC offsets")
    params = {"start": start.astimezone(UTC), "stop": stop.astimezone(UTC)}
    await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    await session.execute(text("SET LOCAL lock_timeout='500ms'"))
    await session.execute(text("SET LOCAL statement_timeout='30s'"))
    await session.execute(text("SET LOCAL timezone='UTC'"))
    if engine is not None and params["stop"] > await session.scalar(
        text("SELECT current_timestamp")
    ):
        raise ValueError("The engine review must end at or before the snapshot")
    result: dict[str, Any] = {"version": 3, **params}
    for key, query in (
        ("entries", ENTRY_AUDIT),
        ("timing", TIMING),
        ("valuation", GAPS),
        ("skips", SKIPS),
        ("pendingFunding", FUNDING),
    ):
        result[key] = [dict(row) for row in (await session.execute(query, params)).mappings()]
    for key, query in (
        ("executionEvents", EVENTS),
        ("fundingCoverage", FUNDING_COVERAGE),
        ("currentLedger", LEDGER),
    ):
        row = await session.execute(query, {**params, "tolerance": MAX_DIFFERENCE})
        result[key] = dict(row.mappings().one())
    span = next_boundary(params["stop"]) - next_boundary(params["start"])
    funding = result["fundingCoverage"]
    funding["hours_without_exposures"] = span // timedelta(hours=1) - funding["held_hours"]
    exits, oldest = await pending_exit_summary(session)
    result["currentPendingExits"] = {"count": exits, "oldest": oldest}
    if engine is not None:
        result["weeklyLatency"] = weekly_latency(result, engine)
    return {**result, "digest": digest(result)}


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=datetime.fromisoformat, required=True)
    parser.add_argument("--stop", type=datetime.fromisoformat, required=True)
    parser.add_argument("--engine", help="Include the paper week latency check for this engine")
    args = parser.parse_args()
    factory = get_sessionmaker()
    if factory is None:
        raise ValueError("Database is not configured")
    async with factory() as session:
        result = await report(session, args.start, args.stop, engine=args.engine)
        print(json.dumps(json.loads(canonical(result)), indent=2))


if __name__ == "__main__":
    asyncio.run(main())
