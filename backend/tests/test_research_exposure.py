from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from app.services.research_exposure import breakdown, exposure_summary

NOW = datetime(2026, 12, 20, tzinfo=UTC)


def point(equity, pnl, *items, realized=0, fees=0, funding=0):
    return dict(
        equity=equity,
        unrealized=pnl,
        inventory=list(items),
        realized=realized,
        fees=fees,
        funding=funding,
    )


def movement(identity, *, opened=False, realized=0, fees=0, funding=0):
    return dict(
        position=identity, opened=opened, realized=D(realized), fees=D(fees), funding=D(funding)
    )


def test_liquidation_and_closed_round_trip_are_counted_once_with_signed_funding():
    old = dict(id="old", entry="100", mark="95", size="2", side="short")
    start = point(1010, 10, old)
    end = point(987, 0, realized=-20, fees=3, funding=-2)
    result = breakdown(
        start,
        end,
        [
            movement("old", realized=-24, fees=2, funding=-3),
            movement("round-trip", opened=True, realized=4, fees=1, funding=1),
        ],
        D(12),
    )
    assert result["carried"] == -39
    assert result["new"] == 4
    assert result["equityChange"] == -23
    assert result["netTradingReturn"] == D(-35) / 1010
    assert result["residual"] == result["unassigned"] == 0
    assert not result["partial"]


def test_unexplained_equity_changes_and_zero_bases_have_no_return():
    for base in (1000, 0):
        result = breakdown(point(base, 0), point(0, 0), [], D(0))
        assert result["netTradingReturn"] is None


def test_legacy_or_delayed_cash_stays_unassigned_and_conflicting_totals_hide_the_split():
    start = point(1000, 0)
    end = point(990, 0, realized=-7, fees=1, funding=-2)
    result = breakdown(
        start,
        end,
        [
            movement(None, realized=-7, fees=1),
            movement("closed-before-window", funding=-2),
        ],
        D(0),
    )
    assert result["partial"] and result["unassigned"] == -10
    assert result["residual"] == 0
    conflict = breakdown(start, end, [movement("unknown", opened=True, realized=-8)], D(0))
    assert conflict["carried"] is None and conflict["new"] is None
    assert conflict["partial"] and conflict["unassigned"] == -10
    assert breakdown(start, point(None, None), [], D(0)) is None


def test_selection_time_excludes_unknown_windows_gaps_and_unobserved_tail():
    inactive = dict(outside="200", outsideCount=1, unknownCount=0, intervalSeconds=300)
    active = dict(inactive, outside="0", outsideCount=0)
    samples = [
        (NOW + timedelta(minutes=i), state)
        for i, state in [
            (0, inactive),
            (5, inactive),
            (10, None),
            (15, inactive),
            (20, dict(inactive, unknownCount=1)),
            (25, inactive),
            (45, active),
            (50, inactive),
        ]
    ]
    exposure = exposure_summary(samples)
    assert exposure["coveredHours"] == D(10) / 60
    assert exposure["outsideHours"] == D(5) / 60
    assert exposure["notionalHours"] == D(200) / 12
    assert exposure["sampleHours"] == D(50) / 60
    assert exposure_summary([(NOW, inactive)])["outsideHours"] is None
    assert exposure_summary([]) is None
