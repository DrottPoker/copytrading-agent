"""Sampled exposure outside the active set and costs of time-limit executions."""

from datetime import datetime, timedelta
from decimal import Decimal

from app.services.copy_outcomes import TIME_LIMIT_CLOSE_FILL_ID_PREFIX
from app.services.decision_study import number
from app.services.paired_study import Row

ZERO = Decimal(0)


def retained_metrics(evidence: Row, hours: int, issues: set[str]) -> Row:
    points = evidence["points"]
    limit = timedelta(hours=hours)
    duration = notional_hours = peak = ZERO
    held: set[str] = set()
    overdue = remaining = 0
    for index, point in enumerate(points):
        state = point["state"]
        at = datetime.fromisoformat(point["at"])
        activity = state.get("sourceActivity") or {}
        # The last mark measures remaining risk but supplies no future holding time.
        next_at = datetime.fromisoformat(points[index + 1]["at"]) if index + 1 < len(points) else at
        elapsed = Decimal(str((next_at - at).total_seconds())) / 3600
        gross = ZERO
        remaining = 0
        for position in state["inventory"]:
            active = activity.get(position["source"])
            if not isinstance(active, bool):
                issues.add("missing_selection")
                continue
            if active:
                continue
            remaining += 1
            held.add(position["id"])
            duration += elapsed
            if position["mark"] is None or number(position["mark"]) <= ZERO:
                issues.add("missing_retained_mark")
            else:
                gross += number(position["size"]) * number(position["mark"])
            if position["retained"] and at - datetime.fromisoformat(position["retained"]) >= limit:
                overdue += 1
        notional_hours += gross * elapsed
        peak = max(peak, gross)

    fees = shortfall = turnover = ZERO
    forced: set[str] = set()
    executions = completed = 0
    delays = []
    for row in evidence["events"]:
        if not row["sourceId"].startswith(TIME_LIMIT_CLOSE_FILL_ID_PREFIX):
            continue
        retained = (row.get("research") or {}).get("retainedAt")
        executed = (row.get("trace") or {}).get("simulatedAt")
        if not retained or not executed:
            issues.add("missing_timeout_clock")
            continue
        start = datetime.fromisoformat(retained)
        fill = datetime.fromisoformat(executed)
        delay = fill - start - limit
        if (
            delay < timedelta(0)
            or start < datetime.fromisoformat(points[0]["at"])
            or fill > datetime.fromisoformat(points[-1]["at"])
        ):
            issues.add("invalid_timeout_clock")
            continue
        if (
            row["action"] not in {"reduce", "close"}
            or row["side"] not in {"long", "short"}
            or (row.get("execution") or {}).get("priceSource") != "time_limit_live_mid"
            or row["fee"] is None
            or any(number(row[k] or 0) <= 0 for k in ("price", "sourcePrice", "size"))
        ):
            issues.add("invalid_timeout_execution")
            continue
        mid, price, size = (number(row[k]) for k in ("sourcePrice", "price", "size"))
        fees += number(row["fee"])
        shortfall += (mid - price) * size * (1 if row["side"] == "long" else -1)
        turnover += price * size
        delays.append(delay.total_seconds())
        executions += 1
        completed += int(row["action"] == "close")
        forced.add(row["sourceId"])
    coverage = not issues.intersection(
        {"missing_selection", "missing_retained_mark", "incomplete_window", "invalid_clock"}
    )
    priced = not issues.intersection(
        {"missing_timeout_clock", "invalid_timeout_clock", "invalid_timeout_execution"}
    )
    return {
        "retainedPositions": len(held) if coverage else None,
        "retainedAtCutoff": remaining if coverage else None,
        "retainedPositionHours": duration if coverage else None,
        "retainedNotionalHoursUsd": notional_hours if coverage else None,
        "peakRetainedNotionalUsd": peak if coverage else None,
        "overdueSamples": overdue,
        "forcedPositions": len(forced),
        "forcedExecutions": executions,
        "forcedCompletions": completed,
        "forcedNotionalUsd": turnover if priced else None,
        "forcedFeesUsd": fees if priced else None,
        "forcedShortfallUsd": shortfall if priced else None,
        "forcedExitCostUsd": fees + shortfall if priced else None,
        "maxExitDelaySeconds": max(delays, default=None) if priced else None,
    }
