from datetime import UTC, datetime, timedelta

import pytest

from app.services.research_quality import category, compare, summary


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("decision_deadline_exceeded", "technical"),
        ("paper_valuation_unavailable", "technical"),
        ("recovery_entry_expired", "technical"),
        ("price_drift_too_high", "market"),
        ("paper_ioc_unfilled", "market"),
        ("below_min_order_notional", "minimum"),
        ("waiting_for_minimum", "minimum"),
        ("source_loss_limit", "policy"),
        ("no_matching_paper_position", "noAction"),
        ("future_reason", "unknown"),
        (None, "unknown"),
    ],
)
def test_skip_outcomes(reason, expected):
    assert category("skip", reason) == expected
    assert category("open", reason) == "executed"


def test_realtime_nearest_rank_excludes_bad_clocks_and_replays():
    at = datetime(2026, 1, 1, tzinfo=UTC)
    rows = [
        dict(
            source_wallet="a",
            source_fill_id=str(i),
            filled_at=at,
            category="executed",
            path="realtime",
            received=at.isoformat(),
            decided=(at + timedelta(milliseconds=i)).isoformat(),
        )
        for i in range(1, 21)
    ]
    rows += [
        dict(rows[0], path="recovery"),
        dict(rows[0], received=None),
        dict(rows[0], decided=at.replace(tzinfo=None).isoformat()),
        dict(rows[0], decided=(at - timedelta(minutes=2)).isoformat()),
    ]
    stats = summary(rows)
    assert (stats["p95Ms"], stats["timed"], stats["realtime"]) == (19, 20, 23)
    assert summary(rows[-4:])["p95Ms"] is None


def test_disjoint_sources_and_inputs_never_count_as_matched():
    row = dict(
        source_wallet="a",
        source_fill_id="1",
        sequence_index=0,
        engine="v1",
        filled_at=datetime(2026, 1, 1, tzinfo=UTC),
        coin="BTC",
        side="long",
        source_price=1,
        source_size=1,
    )
    result = compare([row], [dict(row, source_wallet="b"), dict(row, source_price=2)])
    assert result["rightOnly"] == 1
    assert result["excluded"] == {"inputMismatch": 1}
    assert result["versions"] == []
