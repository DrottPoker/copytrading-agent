"""Paper copy analytics for one account over one period.

Accounts and resets never blend here: every number describes one paper account,
from the source fills it saw to the trades it closed. `copy_outcomes` decides
what became of each source fill part, and the round trips come from
`paper_performance_service`, so the trading page and analytics agree.
"""

from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from statistics import median
from typing import Any

from sqlalchemy import case, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PaperCopyAllocation, PaperCopyFill, PaperPosition, PaperTradingAccount
from app.schemas.analytics import (
    AnalyticsCopying,
    AnalyticsCopyOutcomeCounts,
    AnalyticsPaper,
    AnalyticsPaperResults,
    AnalyticsPaperSourceRow,
    AnalyticsPeriod,
    AnalyticsSkipReasonRow,
)
from app.services.copy_outcomes import (
    ENTRY_FILL_ACTIONS,
    ENTRY_PLANNED_ACTIONS,
    FOLLOWING_STOPPED_SKIP_REASONS,
    MANUAL_CLOSE_FILL_ID_PREFIX,
    RECOVERY_CLOSE_FILL_ID_PREFIX,
    TIME_LIMIT_CLOSE_FILL_ID_PREFIX,
    CopyIntent,
    SkipOutcome,
    copy_intent,
    is_known_skip_reason,
    skip_outcome,
)
from app.services.paper_performance_service import PaperRoundTrip, load_paper_round_trips
from app.services.paper_trading_service import load_paper_source_labels, paper_unrealized_pnl

ZERO = Decimal("0")
PERIOD_DAYS = {"7d": 7, "30d": 30}
# The per-source table lists the most active sources; the totals count them all.
MAX_SOURCE_ROWS = 60
SKIP_OUTCOME_ORDER: dict[str, int] = {"missed": 0, "blocked": 1, "nothing_to_copy": 2}

MarkPriceLoader = Callable[[list[PaperPosition]], Awaitable[dict[str, Decimal]]]

# A source trade was followed when its opening fill reached the account and the
# account was taking new trades from the source; it was captured when paper
# copied that fill. Source trades and paper fills share the source fill's
# millisecond timestamp, matched here within half a millisecond.
CAPTURE_SQL = """
with seen_sources as (
    select distinct fill.source_wallet
    from paper_copy_fills as fill
    where fill.account_key = :account_key
      {since_fill_clause}
),
openings as (
    select trade.wallet_address, trade.coin, trade.side, trade.opened_at_ms
    from source_trades as trade
    join seen_sources on seen_sources.source_wallet = trade.wallet_address
    {since_trade_clause}
)
select
    opening.wallet_address as source_wallet,
    count(*) filter (where opening_fill.followed) as followed_trade_count,
    count(*) filter (where opening_fill.followed and opening_fill.captured)
        as captured_trade_count
from openings as opening
join lateral (
    select
        bool_or(
            fill.action <> 'skip'
            or fill.skipped_reason is null
            or not (fill.skipped_reason = any(:stopped_reasons))
        ) as followed,
        bool_or(fill.action = any(:entry_fill_actions)) as captured
    from paper_copy_fills as fill
    where fill.account_key = :account_key
      and fill.source_wallet = opening.wallet_address
      and fill.coin = opening.coin
      and fill.side = opening.side
      and fill.planned_action = any(:entry_planned_actions)
      and fill.filled_at >= to_timestamp((opening.opened_at_ms - 0.5) / 1000.0)
      and fill.filled_at < to_timestamp((opening.opened_at_ms + 0.5) / 1000.0)
) as opening_fill on true
group by opening.wallet_address
"""


def analytics_period_since(
    account: PaperTradingAccount,
    period: AnalyticsPeriod,
    *,
    now: datetime,
) -> datetime | None:
    """Where the period starts. Every period but all history stays inside the last reset."""

    reset_at = account.balance_reset_at
    if period == "all":
        return None
    if period == "reset":
        return reset_at
    start = (
        account.policy_started_at
        if period == "policy"
        else now - timedelta(days=PERIOD_DAYS[period])
    )
    bounds = [value for value in (start, reset_at) if value is not None]
    return max(bounds) if bounds else None


@dataclass
class OutcomeTally:
    copied: int = 0
    missed: int = 0
    blocked: int = 0
    nothing_to_copy: int = 0

    def add_skip(self, outcome: SkipOutcome, count: int) -> None:
        setattr(self, outcome, getattr(self, outcome) + count)

    def read(self) -> AnalyticsCopyOutcomeCounts:
        return AnalyticsCopyOutcomeCounts(
            copied=self.copied,
            missed=self.missed,
            blocked=self.blocked,
            nothing_to_copy=self.nothing_to_copy,
        )


@dataclass
class ReasonTally:
    reason: str
    intent: CopyIntent
    outcome: SkipOutcome
    known: bool
    count: int = 0
    last_seen_at: datetime | None = None


@dataclass
class CopyOutcomes:
    entries: OutcomeTally = field(default_factory=OutcomeTally)
    exits: OutcomeTally = field(default_factory=OutcomeTally)
    source_entries: dict[str, OutcomeTally] = field(default_factory=dict)
    source_last_fill_at: dict[str, datetime] = field(default_factory=dict)
    reasons: dict[tuple[str, CopyIntent], ReasonTally] = field(default_factory=dict)
    recovery_close_count: int = 0
    manual_close_count: int = 0
    time_limit_close_count: int = 0
    unknown_skip_count: int = 0
    unclassified_skip_count: int = 0

    @property
    def skip_count(self) -> int:
        return sum(tally.count for tally in self.reasons.values())


@dataclass
class SourceResult:
    closed_trade_count: int = 0
    closed_net_pnl_usd: Decimal = ZERO
    open_position_count: int = 0
    open_margin_usd: Decimal = ZERO
    open_net_pnl_usd: Decimal | None = ZERO


def tally_copy_outcomes(rows: Iterable[Mapping[Any, Any]]) -> CopyOutcomes:
    """Sort grouped fill rows into copied, missed, blocked, and nothing to copy."""

    outcomes = CopyOutcomes()
    for row in rows:
        source = str(row["source_wallet"] or "").lower()
        count = int(row["fill_count"] or 0)
        last_filled_at = row["last_filled_at"]
        if source and last_filled_at is not None:
            previous = outcomes.source_last_fill_at.get(source)
            if previous is None or last_filled_at > previous:
                outcomes.source_last_fill_at[source] = last_filled_at
        if row["origin"] == "manual":
            outcomes.manual_close_count += count
            continue
        if row["origin"] == "recovery":
            outcomes.recovery_close_count += count
            continue
        if row["origin"] == "time_limit":
            outcomes.time_limit_close_count += count
            continue

        action = str(row["action"])
        intent = copy_intent(action=action, planned_action=row["planned_action"])
        source_entries = outcomes.source_entries.setdefault(source, OutcomeTally())
        if action != "skip":
            if intent == "entry":
                outcomes.entries.copied += count
                source_entries.copied += count
            elif intent == "exit":
                outcomes.exits.copied += count
            continue

        reason = row["skipped_reason"]
        outcome = skip_outcome(reason)
        known = is_known_skip_reason(reason)
        if not known:
            outcomes.unclassified_skip_count += count
        key = (str(reason or "unknown"), intent)
        tally = outcomes.reasons.get(key)
        if tally is None:
            tally = ReasonTally(reason=key[0], intent=intent, outcome=outcome, known=known)
            outcomes.reasons[key] = tally
        tally.count += count
        if last_filled_at is not None and (
            tally.last_seen_at is None or last_filled_at > tally.last_seen_at
        ):
            tally.last_seen_at = last_filled_at
        if intent == "entry":
            outcomes.entries.add_skip(outcome, count)
            source_entries.add_skip(outcome, count)
        elif intent == "exit":
            outcomes.exits.add_skip(outcome, count)
        else:
            outcomes.unknown_skip_count += count
    return outcomes


async def load_copy_outcomes(
    session: AsyncSession,
    *,
    account_key: str,
    since: datetime | None,
) -> CopyOutcomes:
    origin = case(
        (PaperCopyFill.source_fill_id.startswith(MANUAL_CLOSE_FILL_ID_PREFIX), "manual"),
        (PaperCopyFill.source_fill_id.startswith(RECOVERY_CLOSE_FILL_ID_PREFIX), "recovery"),
        (PaperCopyFill.source_fill_id.startswith(TIME_LIMIT_CLOSE_FILL_ID_PREFIX), "time_limit"),
        else_="source",
    ).label("origin")
    stmt = (
        select(
            PaperCopyFill.source_wallet,
            origin,
            PaperCopyFill.action,
            PaperCopyFill.planned_action,
            PaperCopyFill.skipped_reason,
            func.count(PaperCopyFill.id).label("fill_count"),
            func.max(PaperCopyFill.filled_at).label("last_filled_at"),
        )
        .where(
            PaperCopyFill.account_key == account_key,
            # A paper liquidation answers no source fill; results count it.
            PaperCopyFill.action != "liquidation",
        )
        .group_by(
            PaperCopyFill.source_wallet,
            origin,
            PaperCopyFill.action,
            PaperCopyFill.planned_action,
            PaperCopyFill.skipped_reason,
        )
    )
    if since is not None:
        stmt = stmt.where(PaperCopyFill.filled_at >= since)
    return tally_copy_outcomes((await session.execute(stmt)).mappings().all())


async def load_source_capture(
    session: AsyncSession,
    *,
    account_key: str,
    since: datetime | None,
) -> dict[str, tuple[int, int]]:
    """Followed and captured source trades per source, by when the trade opened."""

    params: dict[str, Any] = {
        "account_key": account_key,
        "stopped_reasons": sorted(FOLLOWING_STOPPED_SKIP_REASONS),
        "entry_fill_actions": sorted(ENTRY_FILL_ACTIONS),
        "entry_planned_actions": sorted(ENTRY_PLANNED_ACTIONS),
    }
    since_fill_clause = ""
    since_trade_clause = ""
    if since is not None:
        params["since"] = since
        params["since_ms"] = int(since.timestamp() * 1000)
        since_fill_clause = "and fill.filled_at >= :since"
        since_trade_clause = "where trade.opened_at_ms >= :since_ms"
    result = await session.execute(
        text(
            CAPTURE_SQL.format(
                since_fill_clause=since_fill_clause,
                since_trade_clause=since_trade_clause,
            )
        ),
        params,
    )
    return {
        str(row["source_wallet"]).lower(): (
            int(row["followed_trade_count"] or 0),
            int(row["captured_trade_count"] or 0),
        )
        for row in result.mappings().all()
    }


def position_net_pnl(position: PaperPosition, mark_price: Decimal | None) -> Decimal | None:
    """What the open position has made so far at its mark, before the closing fee."""

    unrealized = paper_unrealized_pnl(position=position, mark_price=mark_price)
    if unrealized is None:
        return None
    return position.realized_pnl_usd - position.fee_usd + position.funding_usd + unrealized


def build_paper_results(
    trips: Sequence[PaperRoundTrip],
    positions: Sequence[PaperPosition],
    *,
    mark_prices: Mapping[str, Decimal],
    source_labels: Mapping[str, str],
) -> tuple[AnalyticsPaperResults, dict[str, SourceResult]]:
    """Closed results, their dependence on single sources, and open positions at mark."""

    by_source: dict[str, SourceResult] = {}
    nets = [trip.net_pnl_usd for trip in trips]
    long_nets = [trip.net_pnl_usd for trip in trips if trip.side == "long"]
    short_nets = [trip.net_pnl_usd for trip in trips if trip.side == "short"]
    for trip in trips:
        source = by_source.setdefault(trip.source_wallet.lower(), SourceResult())
        source.closed_trade_count += 1
        source.closed_net_pnl_usd += trip.net_pnl_usd

    source_nets = {
        wallet: result.closed_net_pnl_usd
        for wallet, result in by_source.items()
        if result.closed_trade_count > 0
    }
    best_wallet = (
        max(source_nets, key=lambda wallet: (source_nets[wallet], wallet)) if source_nets else None
    )
    closed_net = sum(nets, ZERO)
    gross_profit = sum((value for value in nets if value > ZERO), ZERO)
    gross_loss = -sum((value for value in nets if value < ZERO), ZERO)

    open_nets: list[Decimal] = []
    unpriced = 0
    for position in positions:
        source = by_source.setdefault(position.source_wallet.lower(), SourceResult())
        source.open_position_count += 1
        source.open_margin_usd += position.margin_usd
        net = position_net_pnl(position, mark_prices.get(position.coin))
        if net is None:
            unpriced += 1
            source.open_net_pnl_usd = None
            continue
        open_nets.append(net)
        if source.open_net_pnl_usd is not None:
            source.open_net_pnl_usd += net
    for source in by_source.values():
        if source.open_position_count == 0:
            source.open_net_pnl_usd = None

    priced = unpriced == 0
    with_open = [*nets, *open_nets]
    results = AnalyticsPaperResults(
        closed_trade_count=len(nets),
        closed_net_pnl_usd=closed_net,
        gross_profit_usd=gross_profit,
        gross_loss_usd=gross_loss,
        worst_trade_usd=min(nets) if nets else None,
        long_trade_count=len(long_nets),
        long_net_pnl_usd=sum(long_nets, ZERO),
        short_trade_count=len(short_nets),
        short_net_pnl_usd=sum(short_nets, ZERO),
        source_count=len(source_nets),
        profitable_source_count=sum(1 for value in source_nets.values() if value > ZERO),
        best_source_wallet=best_wallet,
        best_source_label=source_labels.get(best_wallet) if best_wallet else None,
        best_source_net_pnl_usd=source_nets[best_wallet] if best_wallet else None,
        net_without_best_source_usd=(
            closed_net - source_nets[best_wallet] if best_wallet else None
        ),
        median_source_net_pnl_usd=median(source_nets.values()) if source_nets else None,
        open_position_count=len(positions),
        unpriced_open_position_count=unpriced,
        open_net_pnl_usd=sum(open_nets, ZERO) if priced else None,
        gross_profit_with_open_usd=(
            gross_profit + sum((value for value in open_nets if value > ZERO), ZERO)
            if priced
            else None
        ),
        gross_loss_with_open_usd=(
            gross_loss - sum((value for value in open_nets if value < ZERO), ZERO)
            if priced
            else None
        ),
        worst_trade_with_open_usd=(min(with_open) if with_open else None) if priced else None,
    )
    return results, by_source


def copying_read(
    outcomes: CopyOutcomes,
    capture: Mapping[str, tuple[int, int]],
) -> AnalyticsCopying:
    followed = sum(value[0] for value in capture.values())
    captured = sum(value[1] for value in capture.values())
    entries = outcomes.entries
    return AnalyticsCopying(
        entries=entries.read(),
        exits=outcomes.exits.read(),
        recovery_close_count=outcomes.recovery_close_count,
        manual_close_count=outcomes.manual_close_count,
        time_limit_close_count=outcomes.time_limit_close_count,
        unknown_skip_count=outcomes.unknown_skip_count,
        unclassified_skip_count=outcomes.unclassified_skip_count,
        missed_entry_rate_pct=ratio(entries.missed, entries.copied + entries.missed),
        followed_trade_count=followed,
        captured_trade_count=captured,
        capture_rate_pct=ratio(captured, followed),
    )


def skip_reason_reads(outcomes: CopyOutcomes) -> list[AnalyticsSkipReasonRow]:
    total = outcomes.skip_count
    tallies = sorted(
        outcomes.reasons.values(),
        key=lambda tally: (SKIP_OUTCOME_ORDER[tally.outcome], -tally.count, tally.reason),
    )
    return [
        AnalyticsSkipReasonRow(
            reason=tally.reason,
            intent=tally.intent,
            outcome=tally.outcome,
            known=tally.known,
            count=tally.count,
            pct=ratio(tally.count, total),
            last_seen_at=tally.last_seen_at,
        )
        for tally in tallies
    ]


def source_reads(
    outcomes: CopyOutcomes,
    capture: Mapping[str, tuple[int, int]],
    results: Mapping[str, SourceResult],
    *,
    source_labels: Mapping[str, str],
) -> list[AnalyticsPaperSourceRow]:
    sources = set(outcomes.source_entries) | set(outcomes.source_last_fill_at) | set(results)
    sources.discard("")
    rows: list[AnalyticsPaperSourceRow] = []
    for source in sources:
        entries = outcomes.source_entries.get(source, OutcomeTally())
        followed, captured = capture.get(source, (0, 0))
        result = results.get(source, SourceResult(open_net_pnl_usd=None))
        rows.append(
            AnalyticsPaperSourceRow(
                source_wallet=source,
                source_label=source_labels.get(source),
                copied_entry_count=entries.copied,
                missed_entry_count=entries.missed,
                blocked_entry_count=entries.blocked,
                followed_trade_count=followed,
                captured_trade_count=captured,
                capture_rate_pct=ratio(captured, followed),
                closed_trade_count=result.closed_trade_count,
                closed_net_pnl_usd=result.closed_net_pnl_usd,
                open_position_count=result.open_position_count,
                open_margin_usd=result.open_margin_usd,
                open_net_pnl_usd=result.open_net_pnl_usd,
                last_fill_at=outcomes.source_last_fill_at.get(source),
            )
        )
    # The best and the worst closed results first, then the busiest sources.
    rows.sort(
        key=lambda row: (
            -row.closed_net_pnl_usd.copy_abs(),
            -row.open_margin_usd,
            -(row.copied_entry_count + row.missed_entry_count + row.blocked_entry_count),
            row.source_wallet,
        )
    )
    return rows[:MAX_SOURCE_ROWS]


async def load_paper_analytics(
    session: AsyncSession,
    *,
    account: PaperTradingAccount,
    period: AnalyticsPeriod,
    since: datetime | None,
    load_mark_prices: MarkPriceLoader,
) -> AnalyticsPaper:
    """Copy outcomes, capture, and results of one paper account in one period."""

    outcomes = await load_copy_outcomes(session, account_key=account.key, since=since)
    capture = await load_source_capture(session, account_key=account.key, since=since)
    # Round trips are whole from the last reset on; a period keeps the ones it closed.
    trips = await load_paper_round_trips(
        session,
        account_key=account.key,
        since=None if period == "all" else account.balance_reset_at,
    )
    if since is not None:
        trips = [trip for trip in trips if trip.closed_at >= since]
    positions = list(
        await session.scalars(
            select(PaperPosition)
            .where(PaperPosition.account_key == account.key)
            .order_by(PaperPosition.source_wallet.asc(), PaperPosition.coin.asc())
        )
    )
    mark_prices = await load_mark_prices(positions) if positions else {}
    followed_source_count = int(
        await session.scalar(
            select(func.count(PaperCopyAllocation.id)).where(
                PaperCopyAllocation.account_key == account.key,
                PaperCopyAllocation.active.is_(True),
            )
        )
        or 0
    )
    source_labels = await load_paper_source_labels(
        session,
        source_wallets=[
            *outcomes.source_last_fill_at,
            *(trip.source_wallet for trip in trips),
            *(position.source_wallet for position in positions),
        ],
    )
    results, source_results = build_paper_results(
        trips,
        positions,
        mark_prices=mark_prices,
        source_labels=source_labels,
    )
    return AnalyticsPaper(
        followed_source_count=followed_source_count,
        open_source_count=len({position.source_wallet.lower() for position in positions}),
        open_position_count=len(positions),
        open_margin_usd=sum((position.margin_usd for position in positions), ZERO),
        copying=copying_read(outcomes, capture),
        results=results,
        sources=source_reads(outcomes, capture, source_results, source_labels=source_labels),
        skip_reasons=skip_reason_reads(outcomes),
    )


def ratio(numerator: int, denominator: int) -> Decimal | None:
    if denominator <= 0:
        return None
    return Decimal(numerator) / Decimal(denominator)
