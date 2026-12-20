"""Bounded diagnostics for paper execution and source coverage."""

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.db.models import (
    PaperExecutionEvent,
    PaperFundingExposure,
    PaperPosition,
    PaperRecoveryCursor,
    PaperTradingAccount,
)
from app.schemas.ops import OpsCopyHealth, OpsDecisionLatency
from app.services.paper_recovery import pending_exit_summary
from app.services.realtime_subscription_state_service import (
    load_realtime_subscription_state,
    realtime_subscription_stale_after_seconds,
)
from app.services.research_execution import percentile

EVENT_LIMIT = 1000
WINDOW = timedelta(minutes=15)


def decision_latencies(traces: Iterable[Any]) -> tuple[dict[str, OpsDecisionLatency], int]:
    groups: dict[str, list[float]] = {"realtime": [], "recovery": [], "retry": []}
    invalid = dict.fromkeys(groups, 0)
    unknown = 0
    for trace in traces:
        path = trace.get("paperPath") if isinstance(trace, dict) else None
        if not isinstance(path, str) or path not in groups:
            unknown += 1
            continue
        try:
            start = datetime.fromisoformat(trace["firstReceivedAt"])
            end = datetime.fromisoformat(trace["decidedAt"])
            if not start.tzinfo or not end.tzinfo or end < start:
                raise ValueError
            groups[path].append((end - start).total_seconds() * 1000)
        except KeyError, TypeError, ValueError, OverflowError:
            invalid[path] += 1
    return {
        path: OpsDecisionLatency(
            samples=len(values),
            invalid=invalid[path],
            p50_ms=percentile(values, 0.5),
            p95_ms=percentile(values, 0.95),
            p99_ms=percentile(values, 0.99),
        )
        for path, values in groups.items()
    }, unknown


async def load_copy_health(
    session: AsyncSession, settings: Settings, now: datetime
) -> OpsCopyHealth:
    def age(when: datetime | None) -> float | None:
        return max(0.0, (now - when).total_seconds()) if when else None

    # Limit by indexed id before filtering time. Idle periods must not scan the archive.
    event = PaperExecutionEvent
    latest = (
        select(
            func.row_number().over(order_by=event.id.desc()).label("rank"),
            event.observed_at,
            event.data,
        )
        .order_by(event.id.desc())
        .limit(EVENT_LIMIT + 1)
        .subquery()
    )
    observations = list(
        await session.execute(
            select(
                latest.c.data["trace"],
                latest.c.data["reason"].astext,
                latest.c.data.has_key("action"),
                latest.c.rank,
            ).where(latest.c.observed_at.between(now - WINDOW, now))
        )
    )
    decisions = [
        (trace, reason)
        for trace, reason, action, rank in observations
        if action and rank <= EVENT_LIMIT
    ]
    latency, unknown = decision_latencies(t for t, _ in decisions)
    reasons = [reason for _, reason in decisions]
    funding, blocks = (
        await session.execute(
            select(
                select(func.count())
                .select_from(PaperFundingExposure)
                .where(
                    PaperFundingExposure.status.in_(("pending", "captured")),
                    PaperFundingExposure.boundary <= now - timedelta(minutes=1),
                )
                .scalar_subquery(),
                select(func.count())
                .select_from(PaperTradingAccount)
                .where(
                    PaperTradingAccount.archived_at.is_(None),
                    PaperTradingAccount.ledger_blocked_at.is_not(None),
                )
                .scalar_subquery(),
            )
        )
    ).one()
    subscription = await load_realtime_subscription_state(
        session,
        stale_after_seconds=realtime_subscription_stale_after_seconds(
            settings.realtime_subscription_refresh_seconds
        ),
        now=now,
    )
    exposed = set(await session.scalars(select(PaperPosition.source_wallet).distinct()))
    uncovered = exposed - subscription.monitored_wallets - subscription.exit_watched_wallets
    exits, oldest = await pending_exit_summary(session)
    cursor = PaperRecoveryCursor
    stalled, since = (
        await session.execute(
            select(func.count().filter(cursor.stalled_passes > 0), func.min(cursor.pending_since))
        )
    ).one()
    waiters = await session.scalar(
        text("""
        SELECT count(*) FROM pg_stat_activity
        WHERE datname=current_database() AND wait_event_type='Lock'
    """)
    )
    notes = []
    if oldest and now - oldest > timedelta(seconds=10):
        notes.append(f"{exits} pending paper exits. Oldest exceeds 10 seconds.")
    if (latency["realtime"].p95_ms or 0) >= 2000:
        notes.append("Realtime paper decisions reached or exceeded two seconds at p95.")
    if stalled:
        notes.append(f"Paper recovery stalled for {stalled} sources.")
    if uncovered:
        notes.append(
            f"{len(uncovered)} open paper sources have no fresh realtime or polling coverage."
        )
    return OpsCopyHealth(
        closed_skips=reasons.count("source_position_already_closed"),
        uncertain_skips=reasons.count("source_lifecycle_unknown"),
        valuation_skips=reasons.count("paper_valuation_unavailable"),
        funding_overdue=funding,
        ledger_blocks=blocks,
        event_limit_reached=any(row.rank > EVENT_LIMIT for row in observations),
        realtime=latency["realtime"],
        recovery=latency["recovery"],
        retries=latency["retry"],
        unclassified=unknown,
        pending_exits=exits,
        oldest_exit_seconds=age(oldest),
        stalled_sources=stalled,
        oldest_page_seconds=age(since),
        desired_sources=len(subscription.desired_wallets),
        connected_sources=len(subscription.monitored_wallets),
        polled_sources=len(subscription.exit_watched_wallets),
        uncovered_sources=len(uncovered),
        subscription_status=subscription.status,
        subscription_age_seconds=age(subscription.updated_at),
        reconnect_reason=subscription.reconnect_reason,
        recovery_seconds=subscription.recovery_seconds,
        outage_seconds=age(subscription.disconnected_at),
        lock_waiters=waiters,
        notes=notes,
    )
