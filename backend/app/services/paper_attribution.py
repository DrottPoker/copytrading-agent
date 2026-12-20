"""Sampled paper equity and cash reconciliation within one account balance epoch."""

import json
from collections import defaultdict, deque
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    PaperAttributionPoint,
    PaperCopyAllocation,
    PaperCopyFill,
    PaperPosition,
    PaperRiskQuote,
    PaperTradingAccount,
)
from app.services.decision_history import canonical
from app.services.paper_opportunities import events, execution_stats

ZERO = Decimal(0)


def valuation(
    account: PaperTradingAccount,
    positions: list[PaperPosition],
    marks: dict[str, Decimal],
    *,
    policy: str | None,
    issue: str | None = None,
) -> dict[str, Any]:
    inventory = []
    buckets: dict[str, dict[str, Decimal]] = {
        key: defaultdict(Decimal) for key in ("direction", "source", "coin", "underlying")
    }
    gross = net = retained = carried = margin = pnl = ZERO
    missing = []
    for p in positions:
        price = marks.get(p.coin)
        inventory.append(
            {
                "id": p.id,
                "source": p.source_wallet,
                "coin": p.coin,
                "side": p.side,
                "size": p.size,
                "entry": p.entry_price,
                "margin": p.margin_usd,
                "leverage": p.leverage,
                "mark": price,
                "funding": p.funding_usd,
                "fundingThrough": p.funding_through,
                "pendingClose": p.manual_close_requested_at,
                "retained": p.source_retained_at,
                "opened": p.opened_at,
                "originPolicy": p.origin_policy,
                "exitPolicy": policy,
            }
        )
        margin += p.margin_usd
        if price is None or not price.is_finite() or price <= 0:
            missing.append(p.coin)
            continue
        sign = 1 if p.side == "long" else -1
        value = p.size * price
        gross += value
        net += sign * value
        pnl += sign * p.size * (price - p.entry_price)
        if p.source_retained_at:
            retained += value
        if p.origin_policy and p.origin_policy != policy:
            carried += value
        for group, key in (
            ("direction", p.side),
            ("source", p.source_wallet),
            ("coin", p.coin),
            ("underlying", p.coin.split(":")[-1]),
        ):
            buckets[group][key] += value
    issue = issue or ("Missing marks" if missing else None)
    concentration = {
        group: {k: v / gross for k, v in values.items()}
        for group, values in buckets.items()
        if gross
    }
    return {
        "cash": account.cash_balance_usd,
        "realized": account.realized_pnl_usd,
        "funding": account.funding_usd,
        "fees": account.fee_usd,
        "unrealized": None if issue else pnl,
        "equity": None if issue else account.cash_balance_usd + pnl,
        "inventory": inventory,
        "margin": margin,
        "gross": None if issue else gross,
        "net": None if issue else net,
        "retained": None if issue else retained,
        "carried": None if issue or any(not p.origin_policy for p in positions) else carried,
        "concentration": None if issue else concentration,
        "missing": sorted(set(missing)),
        "issue": issue,
        "enabled": account.enabled,
        "copyStartedAt": account.copy_started_at,
        "exitOnly": account.exit_only_at,
        "reason": account.exit_only_reason,
        "ledgerBlocked": account.ledger_blocked_at,
        "peak": account.peak_equity_usd,
        "resets": {
            "day": account.daily_loss_reset_at,
            "week": account.weekly_loss_reset_at,
            "drawdown": account.drawdown_reset_at,
        },
    }


def selection_exposure(
    state: dict[str, Any], allocations: dict[str, bool], interval: int | None
) -> dict[str, Any] | None:
    """Keep the observed selection distinct from experiment exit timers."""
    if state.get("gross") is None or not isinstance(state.get("inventory"), list):
        return None
    gross = Decimal(state["gross"])
    outside = unknown = ZERO
    inactive = missing = 0
    for item in state["inventory"]:
        if item.get("size") is None or item.get("mark") is None:
            return None
        active = allocations.get(item.get("source", ""))
        value = Decimal(item["size"]) * Decimal(item["mark"])
        if active is False:
            outside += value
            inactive += 1
        elif active is None:
            unknown += value
            missing += 1
    weights = state.get("concentration") or {}
    markets = weights.get("coin", {})
    largest = max(markets, key=lambda key: Decimal(markets[key]), default=None)
    return {
        "positions": len(state["inventory"]),
        "gross": gross,
        "outside": outside,
        "outsideCount": inactive,
        "unknown": unknown,
        "unknownCount": missing,
        "outsideShare": outside / gross if gross and not missing else None,
        "largestSourceShare": max(weights.get("source", {}).values(), key=Decimal, default=None),
        "largestMarket": largest,
        "largestMarketShare": markets.get(largest),
        "intervalSeconds": interval,
    }


def sample(
    session: AsyncSession,
    account: PaperTradingAccount,
    positions: list[PaperPosition],
    marks: dict[str, Decimal],
    now: datetime,
    issue: str | None = None,
    *,
    source_activity: dict[str, bool] | None = None,
    allocations: dict[str, bool] | None = None,
    interval: int | None = None,
    cash_through: datetime | None = None,
) -> None:
    state = valuation(account, positions, marks, policy=account.policy_fingerprint, issue=issue)
    if allocations is not None:
        state["selectionExposure"] = selection_exposure(state, allocations, interval)
    if cash_through is not None:
        state["cashThrough"] = cash_through
    session.add(
        PaperAttributionPoint(
            account_key=account.key,
            balance_epoch=account.balance_epoch,
            observed_at=now,
            policy=account.policy_fingerprint,
            boundary=False,
            state=json.loads(
                canonical(
                    dict(
                        state,
                        marks=marks if not issue else {},
                        sourceActivity={
                            p.source_wallet: source_activity.get(p.source_wallet) for p in positions
                        }
                        if source_activity is not None
                        else None,
                    )
                )
            ),
        )
    )


async def boundary(
    session: AsyncSession,
    account: PaperTradingAccount,
    policy: str | None,
    now: datetime,
    ttl: float,
) -> None:
    """Read only previously received quotes while holding the account lock."""
    positions = list(
        await session.scalars(
            select(PaperPosition)
            .where(PaperPosition.account_key == account.key)
            .order_by(PaperPosition.id)
        )
    )
    quotes = await session.scalars(
        select(PaperRiskQuote).where(PaperRiskQuote.coin.in_([p.coin for p in positions]))
    )
    marks = {}
    receipts = {}
    for q in quotes:
        if (
            q.mark
            and q.mark > 0
            and now - timedelta(seconds=ttl)
            <= (q.source_at or q.received_at)
            <= q.received_at
            <= now
        ):
            marks[q.coin] = q.mark
            receipts[q.coin] = q.received_at
    state = valuation(account, positions, marks, policy=policy)
    state["previousPolicy"] = account.policy_fingerprint
    snapshot = PaperAttributionPoint
    references = await session.execute(
        select(snapshot.observed_at, snapshot.state["equity"].astext)
        .where(
            snapshot.account_key == account.key,
            snapshot.balance_epoch == account.balance_epoch,
            snapshot.observed_at >= now - timedelta(days=7),
            snapshot.observed_at < now,
        )
        .order_by(snapshot.observed_at, snapshot.id)
    )
    state["lossWindow"] = [(at, value) for at, value in references]
    state["markReceipts"] = receipts
    selection = await session.execute(
        select(
            PaperCopyAllocation.source_wallet,
            PaperCopyAllocation.rank,
            PaperCopyAllocation.allocation_pct,
        )
        .where(PaperCopyAllocation.account_key == account.key, PaperCopyAllocation.active.is_(True))
        .order_by(PaperCopyAllocation.rank, PaperCopyAllocation.source_wallet)
    )
    state["selection"] = [dict(row) for row in selection.mappings()]
    f = PaperCopyFill
    pending = await session.execute(
        select(
            f.id, f.source_wallet, f.coin, f.pending_entry_until, f.retry_size, f.retry_position_id
        )
        .where(
            f.account_key == account.key,
            f.balance_epoch == account.balance_epoch,
            or_(f.pending_entry_until > now, f.retry_position_id.is_not(None)),
        )
        .order_by(f.id)
    )
    state["pending"] = [dict(row) for row in pending.mappings()]
    session.add(
        PaperAttributionPoint(
            account_key=account.key,
            balance_epoch=account.balance_epoch,
            observed_at=now,
            policy=policy,
            boundary=True,
            state=json.loads(canonical(state)),
        )
    )


def reconcile(start: dict[str, Any], end: dict[str, Any]) -> dict[str, Any] | None:
    if start["equity"] is None or end["equity"] is None:
        return None

    def delta(key: str) -> Decimal:
        return Decimal(end[key]) - Decimal(start[key])

    change = delta("equity")
    explained = delta("realized") + delta("unrealized") - delta("fees") + delta("funding")
    return {
        "equityChange": change,
        "realized": delta("realized"),
        "unrealizedChange": delta("unrealized"),
        "fees": delta("fees"),
        "funding": delta("funding"),
        "residual": change - explained,
        "return": change / Decimal(start["equity"]) if Decimal(start["equity"]) > 0 else None,
    }


def curve_stats(points: list[tuple[datetime, Decimal | None]], interval: int) -> dict[str, Any]:
    peak = None
    drawdown = None
    worst = None
    underwater = 0.0
    gaps = 0
    previous = None
    below = False
    history: deque[tuple[datetime, Decimal]] = deque()
    for at, value in points:
        if previous is not None and (at - previous).total_seconds() > 2 * interval:
            history.clear()
            previous = None
            gaps += 1
        if value is None:
            previous = None
            history.clear()
            gaps += 1
            continue
        if previous and below:
            underwater += (at - previous).total_seconds()
        peak = max(peak, value) if peak is not None else value
        below = value < peak
        if peak > 0:
            drawdown = max(drawdown or ZERO, 1 - value / peak)
        cutoff = at - timedelta(days=1)
        while len(history) > 1 and history[1][0] <= cutoff:
            history.popleft()
        if history and history[0][0] <= cutoff and history[0][1] > 0:
            worst = min(worst or ZERO, value / history[0][1] - 1)
        previous = at
        history.append((at, value))
    return {
        "maxDrawdown": drawdown,
        "worst24h": worst,
        "underwaterSeconds": underwater,
        "gaps": gaps,
    }


async def attribution(
    session: AsyncSession, account: PaperTradingAccount, interval: int
) -> dict[str, Any] | None:
    p = PaperAttributionPoint
    scope = (p.account_key == account.key, p.balance_epoch == account.balance_epoch)
    last = await session.scalar(
        select(p).where(*scope).order_by(p.observed_at.desc(), p.id.desc()).limit(1)
    )
    if not last:
        return None
    start = await session.scalar(
        select(p)
        .where(*scope, p.boundary.is_(True))
        .order_by(p.observed_at.desc(), p.id.desc())
        .limit(1)
    )
    rows = await session.execute(
        select(p.observed_at, p.state["equity"].astext).where(*scope).order_by(p.observed_at, p.id)
    )
    points = [(at, Decimal(value) if value is not None else None) for at, value in rows]
    equity = last.state["equity"]
    balance = account.starting_balance_usd
    valid = start and start.policy == last.policy == account.policy_fingerprint
    policy_at = start.observed_at if valid and start else None
    execution_rows = await events(
        session, account.key, account.balance_epoch, until=last.observed_at
    )
    return json.loads(
        canonical(
            {
                "at": last.observed_at,
                "portfolio": {
                    k: v for k, v in last.state.items() if k not in {"lossWindow", "marks"}
                },
                "history": [{"at": at, "equity": v} for at, v in points[-96:]],
                "execution": execution_stats(execution_rows),
                "policyExecution": execution_stats(
                    [
                        row
                        for row in execution_rows
                        if datetime.fromisoformat(row["recorded"]) >= policy_at
                    ]
                )
                if policy_at
                else None,
                "totalReturn": Decimal(equity) / balance - 1
                if equity is not None and balance > 0
                else None,
                "policyStart": start.observed_at if valid and start else None,
                "policyResult": reconcile(start.state, last.state) if valid and start else None,
                **curve_stats(points, interval),
            }
        )
    )
