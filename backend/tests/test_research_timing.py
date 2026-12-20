from datetime import UTC, datetime, timedelta

import pytest

from app.services.research_timing import milliseconds, summarize

NOW = datetime(2026, 12, 20, 2, tzinfo=UTC)
OPEN = NOW - timedelta(seconds=10)
PART = {
    "exchange": str(milliseconds(OPEN)),
    "received": (OPEN + timedelta(seconds=1)).isoformat(),
    "decision": (OPEN + timedelta(seconds=2)).isoformat(),
    "executed": True,
    "depth": False,
}


def sample(*parts):
    return {
        "wallet_address": "sample",
        "opened_at_ms": milliseconds(OPEN),
        "closed_at_ms": milliseconds(OPEN) + 1100,
        "duration_ms": 1100,
        "net_pnl_usd": 3,
        "signals": 1,
        "ambiguous": False,
        "observations": list(parts),
    }


@pytest.mark.parametrize(
    "change",
    [
        {"received": None},
        {"received": "unknown"},
        {"received": OPEN.replace(tzinfo=None).isoformat()},
        {"received": (OPEN - timedelta(milliseconds=1)).isoformat()},
        {"received": OPEN.isoformat()},
        {"exchange": "123"},
        {"decision": OPEN.isoformat()},
        {"decision": (NOW + timedelta(milliseconds=1)).isoformat()},
    ],
)
def test_one_missing_or_conflicting_clock_keeps_the_opening_out_of_latency(change):
    report = summarize([sample(PART, PART | change)], NOW)
    assert report["matched"] == report["missingClocks"] == 1
    assert report["timed"] == report["beforeDecision"] == report["executed"] == 0
    assert report["processing"]["p95Ms"] is None


def test_earliest_decision_can_be_a_skip_even_if_another_account_entered():
    early_skip = PART | {
        "decision": (OPEN + timedelta(milliseconds=1100)).isoformat(),
        "executed": False,
    }
    report = summarize([sample(PART, early_skip)], NOW)
    assert report["executed"] == report["timed"] == 1
    assert report["beforeDecision"] == report["lateWithEntry"] == 0
    assert report["decision"]["p50Ms"] == 1100
