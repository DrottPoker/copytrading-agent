"""Private, read-only attribution over observed paper marks in one balance epoch."""

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PaperAttributionPoint as Point
from app.db.models import PaperCashEvent, PaperCopyFill, PaperPosition, PaperTradingAccount
from app.services.paper_attribution import reconcile, selection_exposure
from app.services.paper_ledger import MAX_DIFFERENCE

type Row = dict[str, Any]
ZERO = Decimal(0)
SELECTION_FIELDS = (
    "positions",
    "gross",
    "outside",
    "outsideCount",
    "unknown",
    "unknownCount",
    "outsideShare",
    "largestSourceShare",
    "largestMarket",
    "largestMarketShare",
)

# Aggregate before returning rows. A closed lifecycle retains its identity in
# the fill payload and funding payments even after the position is deleted.
MOVEMENTS = text("""
WITH movements AS (
    SELECT raw_payload->>'positionId' AS position, action IN ('open','flip_open') opened,
           realized_pnl_usd AS realized, fee_usd AS fees, 0::numeric AS funding
    FROM paper_copy_fills
    WHERE account_key=:key AND balance_epoch=:epoch AND action <> 'skip'
      AND created_at > :start AND created_at <= :stop
    UNION ALL
    SELECT p.position_id::text, false, 0, 0, c.amount_usd
    FROM paper_cash_events c
    JOIN paper_funding_payments p ON c.event_key='funding:' || p.id AND p.account_key=:key
    WHERE c.account_id=:account_id AND c.epoch=:epoch AND c.kind='funding'
      AND c.created_at > :start AND c.created_at <= :stop
)
SELECT position, bool_or(opened) opened, sum(realized) realized, sum(fees) fees,
       sum(funding) funding
FROM movements GROUP BY position
""")


def inventory(state: Row) -> dict[str, Decimal] | None:
    result: dict[str, Decimal] = {}
    if not isinstance(state.get("inventory"), list):
        return None
    for item in state["inventory"]:
        identity = item.get("id")
        if not identity or identity in result or item.get("side") not in {"long", "short"}:
            return None
        if any(item.get(k) is None for k in ("size", "entry", "mark")):
            return None
        sign = 1 if item["side"] == "long" else -1
        result[identity] = (
            sign * Decimal(item["size"]) * (Decimal(item["mark"]) - Decimal(item["entry"]))
        )
    return result


def breakdown(start: Row, end: Row, movements: list[Row], external: Decimal) -> Row | None:
    keys = ("realized", "unrealized", "fees", "funding", "equity")
    if any(point.get(k) is None for point in (start, end) for k in keys):
        return None
    totals = reconcile(start, end)
    if not totals:
        return None
    totals["external"] = external
    totals["residual"] -= external
    opening_equity = Decimal(start["equity"])
    net_return = (
        (totals["equityChange"] - external) / opening_equity
        if opening_equity > 0 and abs(totals["residual"]) <= MAX_DIFFERENCE
        else None
    )
    before, after = inventory(start), inventory(end)
    linked = before is not None and after is not None
    # Never distribute a timing or legacy discrepancy across known positions.
    for key in ("realized", "fees", "funding"):
        if abs(sum((r[key] for r in movements), ZERO) - totals[key]) > MAX_DIFFERENCE:
            linked = False
    carried = new = ZERO
    incomplete = False
    if linked and before is not None and after is not None:
        opened = after.keys() - before.keys()
        opened.update(r["position"] for r in movements if r["opened"] and r["position"])
        if opened.intersection(before):
            linked = False
        else:
            carried = sum((after.get(k, ZERO) - pnl for k, pnl in before.items()), ZERO)
            new = sum((after.get(k, ZERO) for k in opened), ZERO)
            for row in movements:
                contribution = row["realized"] - row["fees"] + row["funding"]
                if row["position"] in before:
                    carried += contribution
                elif row["position"] in opened:
                    new += contribution
                else:
                    incomplete = True
    unassigned = totals["equityChange"] - external - totals["residual"] - carried - new
    return {
        **totals,
        "netTradingReturn": net_return,
        "carried": carried if linked else None,
        "new": new if linked else None,
        "unassigned": unassigned,
        "partial": incomplete or not linked or abs(unassigned) > MAX_DIFFERENCE,
    }


async def matched_endpoints(
    session: AsyncSession, account: PaperTradingAccount, matched: list[datetime]
) -> list[Point]:
    if not matched:
        return []
    times = sorted({matched[0], matched[-1]})
    endpoints = list(
        await session.scalars(
            select(Point)
            .where(
                Point.account_key == account.key,
                Point.balance_epoch == account.balance_epoch,
                Point.boundary.is_(False),
                Point.observed_at.in_(times),
            )
            .order_by(Point.observed_at, Point.id)
        )
    )
    return endpoints if [p.observed_at for p in endpoints] == times else []


async def window_result(
    session: AsyncSession, account: PaperTradingAccount, first: Point, last: Point
) -> Row | None:
    start, stop = [
        datetime.fromisoformat(p.state["cashThrough"])
        if p.state.get("cashThrough")
        else p.observed_at
        for p in (first, last)
    ]
    if start >= stop:
        return None
    rows = await session.execute(
        MOVEMENTS,
        {
            "account_id": account.account_id,
            "key": account.key,
            "epoch": account.balance_epoch,
            "start": start,
            "stop": stop,
        },
    )
    movements = [dict(row) for row in rows.mappings()]
    external = await session.scalar(
        select(func.sum(PaperCashEvent.amount_usd)).where(
            PaperCashEvent.account_id == account.account_id,
            PaperCashEvent.epoch == account.balance_epoch,
            PaperCashEvent.created_at > start,
            PaperCashEvent.created_at <= stop,
            PaperCashEvent.kind.in_(("external", "adjustment")),
        )
    )
    return breakdown(first.state, last.state, movements, external or ZERO)


def exposure_summary(samples: list[tuple[datetime, Row | None]]) -> Row | None:
    if not samples:
        return None
    covered = outside = weighted = ZERO
    intervals = 0
    for (at, state), (next_at, following) in zip(samples, samples[1:], strict=False):
        if not state or not following or state["unknownCount"] or following["unknownCount"]:
            continue
        seconds = (next_at - at).total_seconds()
        interval = state.get("intervalSeconds")
        if not interval or not 0 < seconds <= interval * 2:
            continue
        hours = Decimal(str(seconds)) / 3600
        intervals += 1
        covered += hours
        if state["outsideCount"]:
            outside += hours
            weighted += hours * Decimal(state["outside"])
    span = Decimal(str((samples[-1][0] - samples[0][0]).total_seconds())) / 3600
    latest = samples[-1][1]
    return {
        "at": samples[-1][0],
        "latest": {k: latest.get(k) for k in SELECTION_FIELDS} if latest else None,
        "sampleHours": span,
        "gaps": intervals < len(samples) - 1,
        "coveredHours": covered,
        "outsideHours": outside if covered else None,
        "notionalHours": weighted if covered else None,
    }


async def risk_report(
    session: AsyncSession,
    account: PaperTradingAccount,
    since: datetime,
    now: datetime,
    points: list[tuple[datetime, Decimal]],
) -> Row:
    samples = await session.execute(
        select(
            Point.observed_at,
            Point.state["equity"].astext,
            Point.state["selectionExposure"],
            Point.state["issue"].astext,
        )
        .where(
            Point.account_key == account.key,
            Point.balance_epoch == account.balance_epoch,
            Point.observed_at.between(since, now),
            Point.boundary.is_(False),
        )
        .order_by(Point.observed_at, Point.id)
    )
    # Equity history can predate the first inventory sample. Keep the full
    # return window, but attribute only the part with matching book values.
    equities = dict(points)
    selection: dict[datetime, Row | None] = dict.fromkeys(equities)
    matched = []
    missing = stale = unmatched = 0
    for at, equity, observed, issue in samples:
        selection[at] = None
        if equity is None:
            missing += 1
            stale += (issue or "").startswith("Stale mark for ")
        elif equities.get(at) == Decimal(equity):
            matched.append(at)
            selection[at] = observed
        else:
            unmatched += 1
    endpoints = await matched_endpoints(session, account, matched)
    if endpoints:
        latest = endpoints[-1]
        if latest.observed_at == max(selection) and "selectionExposure" not in latest.state:
            # Legacy inventory retains its marked value, but no allocation evidence.
            selection[latest.observed_at] = selection_exposure(latest.state, {}, None)
    result = None
    if len(endpoints) == 2:
        result = await window_result(session, account, endpoints[0], endpoints[1])
        if result is not None:
            first, last = matched[0], matched[-1]
            result.update(
                firstMark=first,
                lastMark=last,
                partialWindow=first != min(selection) or last != max(selection),
            )
    manual = select(func.count(PaperPosition.manual_close_requested_at)).where(
        PaperPosition.account_key == account.key
    )
    retries = (
        select(func.count())
        .select_from(PaperCopyFill)
        .where(
            PaperCopyFill.account_key == account.key, PaperCopyFill.retry_position_id.is_not(None)
        )
    )
    pending = await session.scalar(select(manual.scalar_subquery() + retries.scalar_subquery()))
    return {
        "result": result,
        "valuations": {
            "samples": len(matched) + missing + unmatched,
            "missing": missing,
            "stale": stale,
            "unmatched": unmatched,
        },
        "exposure": exposure_summary(sorted(selection.items())),
        "pendingExits": pending,
        "exitOnly": account.exit_only_at is not None,
        "exitOnlyReason": account.exit_only_reason,
    }
