"""UTC events for correlation and monotonic durations within one processing attempt."""

from collections.abc import Awaitable
from datetime import UTC, datetime
from time import monotonic_ns
from typing import Any


def utc_stamp() -> str:
    return datetime.now(UTC).isoformat()


class PricingClock:
    def __init__(self) -> None:
        self.priced_at: str | None = None
        self.elapsed_ms: float | None = None
        self.finished_ns: int | None = None

    async def measure[T](self, prices: Awaitable[T]) -> T:
        start = monotonic_ns()
        result = await prices
        self.finished_ns = monotonic_ns()
        self.elapsed_ms = (self.finished_ns - start) / 1e6
        self.priced_at = utc_stamp()
        return result


def decision_trace(fill: dict[str, Any]) -> dict[str, Any]:
    pricing: PricingClock | None = fill.get("_pricing_clock")
    observed = fill.get("_first_observed")
    return {
        "exchangeMs": fill.get("timestampMs"),
        "firstReceivedAt": observed.isoformat() if observed else None,
        "queueAdmittedAt": fill.get("queueAdmittedAt"),
        "claimedAt": fill.get("_claimed_at"),
        **({"sourceCheck": fill["_source_check"]} if "_source_check" in fill else {}),
        "pricedAt": pricing.priced_at if pricing else None,
        "pricingMs": pricing.elapsed_ms if pricing else None,
        "pricedToDecisionMs": (monotonic_ns() - pricing.finished_ns) / 1e6
        if pricing and pricing.finished_ns
        else None,
        "decidedAt": utc_stamp(),
    }


def paper_decision(fill: dict[str, Any]) -> None:
    fill["_decision"] = decision_trace(fill)
    fill["_decision_ns"] = monotonic_ns()


def paper_trace(fill: dict[str, Any], *, executed: bool) -> dict[str, Any]:
    data = fill.get("_decision") or decision_trace(fill)
    start = fill.get("_decision_ns")
    return {
        **data,
        "paperPath": fill.get("_paper_path"),
        "simulatedAt": utc_stamp() if executed else None,
        "decisionToSimulationMs": (monotonic_ns() - start) / 1e6 if executed and start else None,
    }
