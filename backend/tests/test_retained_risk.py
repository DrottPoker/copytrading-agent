"""Verify signed time-limit costs and exposure estimates without a database."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from app.services.retained_risk import retained_metrics


def at(hours):
    return (datetime(2026, 12, 1, tzinfo=UTC) + timedelta(hours=hours)).isoformat()


def sample(hour, size, active=False):
    return {
        "at": at(hour),
        "state": {
            "sourceActivity": {"a": active},
            "inventory": [
                {"id": "p", "source": "a", "size": size, "mark": "100", "retained": at(0)}
            ]
            if size
            else [],
        },
    }


def exit_order(action, side, price, size, hour):
    return {
        "sourceId": "time-limit:p",
        "action": action,
        "side": side,
        "price": price,
        "size": size,
        "sourcePrice": "100",
        "fee": "0.05",
        "research": {"retainedAt": at(0)},
        "trace": {"simulatedAt": at(hour)},
        "execution": {"priceSource": "time_limit_live_mid"},
    }


@pytest.mark.parametrize(
    ("side", "adverse", "better"), [("long", "98", "101"), ("short", "102", "99")]
)
def test_partial_timeout_fills_share_one_position_and_preserve_price_improvement(
    side, adverse, better
):
    study = {
        "points": [sample(0, "2"), sample(24, "1"), sample(25, None)],
        "events": [
            exit_order("reduce", side, adverse, "1", 24),
            exit_order("close", side, better, "1", 24.5),
        ],
    }
    issues = set()
    result = retained_metrics(study, 24, issues)
    assert not issues
    assert result["forcedPositions"] == result["forcedCompletions"] == 1
    assert result["forcedExecutions"] == 2
    assert result["forcedFeesUsd"] == D("0.10")
    assert result["forcedShortfallUsd"] == 1
    assert result["forcedExitCostUsd"] == D("1.10")
    assert result["maxExitDelaySeconds"] == 1800
    assert result["retainedPositionHours"] == 25
    assert result["retainedNotionalHoursUsd"] == 4900
    assert result["overdueSamples"] == 1


def test_cutoff_counts_open_positions_without_extending_their_holding_time():
    study = {"points": [sample(0, "1"), sample(2, "2", True), sample(5, "3")], "events": []}
    result = retained_metrics(study, 24, set())
    assert result["retainedPositionHours"] == 2
    assert result["retainedNotionalHoursUsd"] == 200
    assert result["peakRetainedNotionalUsd"] == 300
    assert result["retainedAtCutoff"] == 1
    assert result["forcedExecutions"] == 0


def test_missing_selection_or_mid_is_not_zero_cost_evidence():
    row = exit_order("close", "long", "100", "1", 24)
    row["sourcePrice"] = None
    first = sample(0, "1", None)
    issues = set()
    metrics = retained_metrics({"points": [first, sample(25, None)], "events": [row]}, 24, issues)
    assert metrics["forcedExitCostUsd"] is None
    assert metrics["retainedPositionHours"] is None
    assert issues == {"missing_selection", "invalid_timeout_execution"}
