"""Read-only, reset-aware diagnostics for two paper accounts."""

from collections import Counter
from datetime import UTC, datetime, timedelta
from math import ceil
from typing import Any

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import CopyPolicy
from app.db.models import PaperAccountEquitySnapshot as Equity
from app.db.models import PaperCopyFill as Fill
from app.db.models import PaperFundingExposure as Exposure
from app.db.models import PaperFundingHour as Hour
from app.db.models import PaperTradingAccount as Account
from app.services.copy_outcomes import (
    BLOCKED_SKIP_REASONS,
    ENTRY_FILL_ACTIONS,
    MANUAL_CLOSE_FILL_ID_PREFIX,
    MISSED_SKIP_REASONS,
    NOTHING_TO_COPY_SKIP_REASONS,
    RECOVERY_CLOSE_FILL_ID_PREFIX,
    TIME_LIMIT_CLOSE_FILL_ID_PREFIX,
)
from app.services.paper_experiments import (
    EXPERIMENT_POLICY_PREFIX,
    SHARE_CROSS_MARKET,
    account_experiment_rules,
)
from app.services.paper_performance_service import equity_max_drawdown
from app.services.research_execution import elapsed, execution_report, positive, timestamp
from app.services.research_exposure import risk_report

type Row = dict[str, Any]
LIMIT = 10000
SYNTHETIC = (
    MANUAL_CLOSE_FILL_ID_PREFIX,
    RECOVERY_CLOSE_FILL_ID_PREFIX,
    TIME_LIMIT_CLOSE_FILL_ID_PREFIX,
    "liquidation:",
    "ioc-retry:",
)
MARKET = {"paper_ioc_unfilled", "price_drift_too_high"}
MINIMUM = {"below_min_order_notional", "close_below_min_order_notional", "waiting_for_minimum"}
TECHNICAL = (MISSED_SKIP_REASONS - MARKET) | {"paper_cash_mismatch", "recovery_entry_expired"}


def category(action: str, reason: str | None) -> str:
    if action != "skip":
        return "executed"
    if reason in TECHNICAL:
        return "technical"
    if reason in MARKET:
        return "market"
    if reason in MINIMUM:
        return "minimum"
    if reason in BLOCKED_SKIP_REASONS:
        return "policy"
    if reason in NOTHING_TO_COPY_SKIP_REASONS:
        return "noAction"
    return "unknown"


def latency(row: Row) -> float | None:
    if row["path"] != "realtime":
        return None
    return elapsed(timestamp(row["received"]), timestamp(row["decided"]))


def summary(rows: list[Row]) -> Row:
    counts = Counter(row["category"] for row in rows)
    times = sorted(ms for row in rows if (ms := latency(row)) is not None)
    return {
        "parts": len(rows),
        "signals": len({(r["source_wallet"], r["source_fill_id"]) for r in rows}),
        "sources": len({r["source_wallet"] for r in rows}),
        "days": len({r["filled_at"].astimezone(UTC).date() for r in rows}),
        "counts": dict(counts),
        "unknownPath": sum(r["path"] not in {"realtime", "recovery", "retry"} for r in rows),
        "timed": len(times),
        "realtime": sum(r["path"] == "realtime" for r in rows),
        "p95Ms": round(times[ceil(0.95 * len(times)) - 1], 1) if times else None,
    }


def market_comparison(rows: list[Row]) -> Row:
    entries = [r for r in rows if r["action"] in ENTRY_FILL_ACTIONS]
    exposure = [
        (gross, margin)
        for r in entries
        if (gross := positive(r.get("shared_gross")))
        and (margin := positive(r.get("shared_margin")))
    ]
    return {
        "reserved": len(rows),
        "increases": len(entries),
        "opposite": sum(r["skipped_reason"] == "paper_market_held_on_opposite_side" for r in rows),
        "isolated": sum(r["skipped_reason"] == "paper_shared_market_requires_cross" for r in rows),
        "measured": len(exposure),
        "peakGrossUsd": max((gross for gross, _ in exposure), default=None),
        "peakMarginUsd": max((margin for _, margin in exposure), default=None),
    }


def compare(left: list[Row], right: list[Row]) -> Row:
    def index(rows: list[Row]) -> dict[tuple[str, str, int], Row]:
        return {(r["source_wallet"], r["source_fill_id"], r["sequence_index"]): r for r in rows}

    a, b = index(left), index(right)
    common = a.keys() & b.keys()
    excluded: Counter[str] = Counter()
    groups: dict[str, Counter[str]] = {}
    sharing: dict[tuple[str, str], list[Row]] = {}
    for key in common:
        x, y = a[key], b[key]
        if not x["engine"] or not y["engine"]:
            excluded["unknownVersion"] += 1
        elif x["engine"] != y["engine"]:
            excluded["differentVersion"] += 1
        elif any(
            x[k] != y[k] for k in ("filled_at", "coin", "side", "source_price", "source_size")
        ):
            excluded["inputMismatch"] += 1
        else:
            group = groups.setdefault(x["engine"], Counter())
            group["matched"] += 1
            for name, candidate, control in (("A", x, y), ("B", y, x)):
                if (
                    candidate.get("sharing") is True
                    and control.get("standard")
                    and control["skipped_reason"] == "paper_market_reserved_by_other_source"
                    and all(
                        candidate[k] is not None for k in ("side", "source_price", "source_size")
                    )
                ):
                    sharing.setdefault((name, x["engine"]), []).append(candidate)
            first, second = x["turn"], y["turn"]
            if (
                x["batch"]
                and x["batch"] == y["batch"]
                and type(first) is int
                and type(second) is int
                and min(first, second) >= 0
                and first != second
            ):
                group["leftEarlier" if first < second else "rightEarlier"] += 1
            for name, row in (("left", x), ("right", y)):
                if row["category"] in {"executed", "technical"}:
                    group[name + row["category"].title()] += 1
            if (x["action"], x["skipped_reason"], x["size"]) != (
                y["action"],
                y["skipped_reason"],
                y["size"],
            ):
                group["different"] += 1
    return {
        "shared": len(common),
        "leftOnly": len(a) - len(common),
        "rightOnly": len(b) - len(common),
        "excluded": dict(excluded),
        "versions": [{"engine": v, **groups[v]} for v in sorted(groups)],
        "sharedMarket": [
            {"account": name, "engine": engine, **market_comparison(items)}
            for (name, engine), items in sorted(sharing.items())
        ],
    }


async def decisions(
    session: AsyncSession, account: Account, since: datetime, now: datetime
) -> list[Row]:
    payload = Fill.raw_payload
    query = (
        select(
            Fill.id,
            Fill.price,
            case((Fill.action.in_(ENTRY_FILL_ACTIONS), payload["depth"])).label("depth"),
            CopyPolicy.settings[EXPERIMENT_POLICY_PREFIX + SHARE_CROSS_MARKET].label("sharing"),
            payload[("sharedMarket", "grossUsd")].astext.label("shared_gross"),
            payload[("sharedMarket", "marginUsd")].astext.label("shared_margin"),
            payload["requestedSize"].astext.label("request"),
            payload["sourceCloseRatio"].astext.label("ratio"),
            payload[("trace", "simulatedAt")].astext.label("simulated"),
            payload[("diagnostics", "sourceCheck", "status")].astext.label("evidence"),
            Fill.source_wallet,
            Fill.source_fill_id,
            Fill.sequence_index,
            Fill.coin,
            Fill.side,
            Fill.filled_at,
            Fill.action,
            Fill.size,
            Fill.source_price,
            Fill.source_size,
            Fill.skipped_reason,
            Fill.policy_fingerprint,
            CopyPolicy.engine_version.label("policy_engine"),
            payload[("diagnostics", "batch", "id")].astext.label("batch"),
            payload[("diagnostics", "accountTurn")].label("turn"),
            payload[("diagnostics", "engineVersion")].astext.label("version"),
            payload[("diagnostics", "valuation", "reason")].astext.label("issue"),
            payload[("diagnostics", "valuation", "coin")].astext.label("market"),
            payload[("diagnostics", "valuation", "stage")].astext.label("stage"),
            payload[("trace", "firstReceivedAt")].astext.label("received"),
            payload[("trace", "decidedAt")].astext.label("decided"),
            payload[("trace", "paperPath")].astext.label("path"),
        )
        .outerjoin(CopyPolicy, CopyPolicy.fingerprint == Fill.policy_fingerprint)
        .where(
            Fill.account_key == account.key,
            Fill.filled_at.between(since, now),
            or_(Fill.balance_epoch == account.balance_epoch, Fill.balance_epoch.is_(None)),
        )
        .order_by(Fill.filled_at.desc(), Fill.id.desc())
        .limit(LIMIT + 1)
    )
    return [dict(row) for row in (await session.execute(query)).mappings()]


async def funding(session: AsyncSession, account: Account, since: datetime, now: datetime) -> Row:
    rows = await session.execute(
        select(
            Exposure.status,
            func.count(),
            func.count().filter(Hour.oracle.is_(None)),
            func.count().filter(Hour.rate.is_(None)),
        )
        .select_from(Exposure)
        .outerjoin(Hour, (Hour.coin == Exposure.coin) & (Hour.boundary == Exposure.boundary))
        .where(
            Exposure.account_key == account.key,
            Exposure.epoch == account.balance_epoch,
            Exposure.boundary.between(since, now),
            Exposure.status != "superseded",
        )
        .group_by(Exposure.status)
    )
    result: Counter[str] = Counter()
    for status, count, missing, rate in rows:
        result[status] += count
        if status in {"pending", "captured"}:
            result["missingOracle"] += missing
            result["missingRate"] += rate
    return dict(result)


async def account_report(
    session: AsyncSession, account: Account, since: datetime, now: datetime
) -> tuple[Row, list[Row]]:
    if account.balance_reset_at:
        since = max(since, account.balance_reset_at)
    raw = await decisions(session, account, since, now)
    rows = []
    attempts = []
    standard = account_experiment_rules(account) is None
    versions: dict[str | None, list[Row]] = {}
    reasons: Counter[str] = Counter()
    for r in raw[:LIMIT]:
        engine = r["version"] or r["policy_engine"]
        if r["version"] and r["policy_engine"] and r["version"] != r["policy_engine"]:
            engine = None
        r["engine"] = engine
        r["standard"] = standard
        if r["source_fill_id"].startswith("ioc-retry:"):
            attempts.append(r)
            continue
        if r["source_fill_id"].startswith(SYNTHETIC) or r["action"] == "liquidation":
            continue
        attempts.append(r)
        r["category"] = category(r["action"], r["skipped_reason"])
        if r["category"] in {"technical", "unknown"}:
            reason = r["skipped_reason"] or "unclassified"
            if reason == "paper_valuation_unavailable" and r["issue"]:
                reason = " / ".join(filter(None, (r["issue"], r["market"], r["stage"])))
            reasons[reason] += 1
        rows.append(r)
        versions.setdefault(engine, []).append(r)
    points = [
        (at, value)
        for at, value in await session.execute(
            select(Equity.recorded_at, Equity.equity_usd)
            .where(Equity.account_key == account.key, Equity.recorded_at.between(since, now))
            .order_by(Equity.recorded_at, Equity.id)
        )
    ]
    measured = len(points) >= 2 and points[0][1] > 0 and points[-1][0] > points[0][0]
    closes = [r for r in raw[:LIMIT] if r["action"] in {"close", "flip_close", "liquidation"}]
    return {
        "key": account.key,
        "startingBalanceUsd": account.starting_balance_usd,
        "since": since,
        "truncated": len(raw) > LIMIT,
        "blocked": account.ledger_blocked_at is not None,
        "valuationIssue": account.valuation_issue,
        "closes": len(closes),
        "closeDays": len({r["filled_at"].astimezone(UTC).date() for r in closes}),
        "excluded": min(len(raw), LIMIT) - len(rows),
        "funding": await funding(session, account, since, now),
        **await execution_report(session, account, attempts, since, now),
        "returnPct": float(points[-1][1] / points[0][1] - 1) if measured else None,
        "drawdownPct": float(equity_max_drawdown(points).max_drawdown_pct or 0)
        if measured
        else None,
        "firstMark": points[0][0] if points else None,
        "lastMark": points[-1][0] if points else None,
        **await risk_report(session, account, since, now, points),
        "reasons": reasons.most_common(10),
        "versions": [
            {
                "engine": v,
                "policies": len(
                    {r["policy_fingerprint"] for r in items if r["policy_fingerprint"]}
                ),
                "first": items[-1]["filled_at"],
                "last": items[0]["filled_at"],
                **summary(items),
            }
            for v, items in versions.items()
        ],
        **summary(rows),
    }, rows


async def quality_report(
    session: AsyncSession, days: int, left: str | None, right: str | None
) -> Row:
    now = datetime.now(UTC)
    accounts = list(
        await session.scalars(
            select(Account).where(Account.archived_at.is_(None)).order_by(Account.key)
        )
    )
    accounts.sort(key=lambda a: account_experiment_rules(a) is None)
    available = {a.key: a for a in accounts}
    if (left and left not in available) or (right and right not in available):
        raise ValueError("Unknown paper account")
    if left and left == right:
        raise ValueError("Select two different accounts")
    if right and not left:
        left = next((k for k in available if k != right), None)
        if not left:
            raise ValueError("A second account is required")
    keys = [k for k in (left, right) if k]
    keys.extend(k for k in available if k not in keys)
    reports = []
    groups = []
    for key in keys[:2]:
        report, rows = await account_report(
            session, available[key], now - timedelta(days=days), now
        )
        reports.append(report)
        groups.append(rows)
    return {
        "asOf": now,
        "days": days,
        "limit": LIMIT,
        "options": [
            {"key": a.key, "label": a.label, "experiment": account_experiment_rules(a) is not None}
            for a in accounts
        ],
        "accounts": reports,
        "comparison": compare(groups[0], groups[1])
        if len(groups) == 2 and not any(r["truncated"] for r in reports)
        else None,
    }
