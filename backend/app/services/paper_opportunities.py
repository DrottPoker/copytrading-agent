"""Audit what happened to each eligible source opening, including skipped paths."""

from collections import Counter
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PaperExecutionEvent
from app.services.copy_outcomes import ENTRY_FILL_ACTIONS, FOLLOWING_STOPPED_SKIP_REASONS

ZERO = Decimal(0)


async def events(
    session: AsyncSession,
    account_key: str,
    epoch: int,
    *,
    until: datetime | None = None,
    books: bool = False,
) -> list[dict[str, Any]]:
    table = PaperExecutionEvent
    payload = table.data if books else table.data.op("-")("book")
    query = select(table.observed_at, payload).where(
        table.account_key == account_key, table.balance_epoch == epoch
    )
    if until:
        query = query.where(table.observed_at <= until)
    rows = await session.execute(query.order_by(table.id))
    recorded = []
    followups = {}
    for at, item in rows:
        if "followup" in item:
            followups[item["followup"]] = item.get("book")
        else:
            recorded.append(dict(item, recorded=at.isoformat()))
    return lifecycles([dict(row, nextBook=followups.get(row["id"])) for row in recorded])


def lifecycles(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    current = {}
    result = []
    for row in rows:
        key = (row["source"], row["coin"], row["side"])
        if row.get("opening"):
            current[key] = row["id"]
        result.append(dict(row, lifecycle=current.get(key)))
        if row["action"] in {"close", "flip_close", "liquidation"}:
            current.pop(key, None)
    return result


def execution_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    eligible = set()
    filled = set()
    partial = 0
    missing = 0
    missed_trace = 0
    reasons: Counter[str] = Counter()
    turnover = drift = slippage = shortfall = ZERO
    delay = []
    missing_observed = 0
    for row in rows:
        key = row["lifecycle"]
        if row.get("opening") and row["reason"] not in FOLLOWING_STOPPED_SKIP_REASONS:
            eligible.add(key)
        if row["reason"]:
            reasons[row["reason"]] += 1
        if row["action"] == "skip":
            continue
        if row["action"] in ENTRY_FILL_ACTIONS and key in eligible:
            filled.add(key)
        trace = row.get("trace") or {}
        if trace.get("firstReceivedAt") and trace.get("simulatedAt"):
            duration = datetime.fromisoformat(trace["simulatedAt"]) - datetime.fromisoformat(
                trace["firstReceivedAt"]
            )
            if duration.total_seconds() >= 0:
                delay.append(duration.total_seconds() * 1000)
            else:
                missed_trace += 1
        else:
            missed_trace += 1
        turnover += Decimal(row.get("notional") or 0)
        if row.get("request") and Decimal(row["request"]) > Decimal(row.get("size") or 0):
            partial += 1
        if (
            not all(row.get(field) for field in ("price", "size", "sourcePrice", "side"))
            or Decimal(row["sourcePrice"]) <= ZERO
        ):
            missing += 1
            continue
        is_buy = (row["side"] == "long") == (row["action"] in ENTRY_FILL_ACTIONS)
        signed_size = Decimal(row["size"]) * (1 if is_buy else -1)
        source = Decimal(row["sourcePrice"])
        price = Decimal(row["price"])
        shortfall += signed_size * (price - source)
        observed = (row.get("execution") or {}).get("observedPrice")
        if observed:
            drift += signed_size * (Decimal(observed) - source)
            slippage += signed_size * (price - Decimal(observed))
        else:
            missing_observed += 1
    count = len(eligible)
    rejected = len(eligible - filled)
    return {
        "openings": count,
        "filled": len(filled),
        "rejected": rejected,
        "fillRate": Decimal(len(filled)) / count if count else None,
        "rejectionRate": Decimal(rejected) / count if count else None,
        "partialExecutions": partial,
        "skipEvents": dict(reasons),
        "turnover": turnover,
        "shortfall": shortfall if not missing else None,
        "missingPrices": missing,
        "arrivalDrift": drift if not missing and not missing_observed else None,
        "slippage": slippage if not missing and not missing_observed else None,
        "receiptToSimulationMeanMs": sum(delay) / len(delay) if delay else None,
        "missingTimes": missed_trace,
    }
