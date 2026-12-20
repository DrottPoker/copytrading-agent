"""Transient clocks and JSON-safe observations for paper decisions."""

from datetime import datetime
from time import monotonic_ns
from typing import Any

from app.services.copy_policy import COPY_ENGINE_VERSION
from app.services.decision_history import digest
from app.services.risk_quotes import RiskQuote


class StageClock:
    def __init__(self, stage: str) -> None:
        self.stage = stage
        self.start = monotonic_ns()
        self.elapsed: dict[str, float] = {}

    def snapshot(self) -> dict[str, float]:
        return {**self.elapsed, self.stage: (monotonic_ns() - self.start) / 1e6}

    def advance(self, stage: str) -> None:
        now = monotonic_ns()
        self.elapsed[self.stage] = (now - self.start) / 1e6
        self.start = now
        self.stage = stage


def signal_id(wallet: str, external_id: str) -> str | None:
    return digest([wallet.lower(), external_id]) if external_id else None


def diagnostics(fill: dict[str, Any]) -> dict[str, Any]:
    clock: StageClock | None = fill.get("_part_clock")
    return {
        "engineVersion": COPY_ENGINE_VERSION,
        "signalId": fill.get("_signal_id"),
        "batch": fill.get("_batch_metrics"),
        "batchElapsedAtPartMs": fill.get("_part_offset"),
        "accountTurn": fill.get("_account_turn"),
        "accountScopeMs": fill.get("_scope_ms"),
        "partMs": clock.snapshot() if clock else None,
        "valuation": fill.get("_valuation"),
        "sourceCheck": fill.get("_source_check"),
    }


def valuation(
    reason: str, stage: str, coin: str, quote: RiskQuote | None, now: datetime, ttl: float
) -> dict[str, Any]:
    return {
        "reason": reason,
        "stage": stage,
        "coin": coin,
        "checkedAt": now.isoformat(),
        "requestedAt": quote.requested_at.isoformat() if quote else None,
        "sourceAt": quote.source_at.isoformat() if quote and quote.source_at else None,
        "receivedAt": quote.received_at.isoformat() if quote else None,
        "maxAgeMs": ttl * 1000,
        "ageMs": quote.age_seconds(now) * 1000 if quote else None,
    }
