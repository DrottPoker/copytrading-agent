from datetime import UTC, datetime, timedelta

import pytest

from app.services.research_execution import metrics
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


def test_source_reconstruction_is_distinct_from_what_was_seen_at_execution():
    at = datetime(2026, 1, 1, tzinfo=UTC)
    row = dict(
        action="open",
        side="long",
        evidence="open",
        matches=1,
        closed_ms=int(at.timestamp() * 1000) + 100,
        filled_at=at,
        received=at.isoformat(),
        decided=(at + timedelta(milliseconds=500)).isoformat(),
        simulated=(at + timedelta(seconds=2)).isoformat(),
        price=101,
        source_price=100,
        size=2,
        request="3",
        skipped_reason=None,
    )
    result = metrics(
        [
            row,
            dict(row, action="add", matches=2, evidence=None, price=None, request="bad"),
            dict(row, action="close", ratio="1", price=99, request="2"),
            dict(row, action="skip", skipped_reason="source_lifecycle_unknown", received=None),
            dict(row, action="skip", skipped_reason="source_position_already_closed"),
        ]
    )
    assert result["late"] == result["classified"] == result["verifiedOpen"] == 1
    assert result["entries"] == 2 and result["closedEvidence"] == 0
    assert result["prevented"] == result["uncertain"] == result["partial"] == 1
    assert result["requested"] == result["priced"] == 2 and result["executed"] == 3
    assert result["shortfallUsd"] == 4 and result["flatP95Ms"] == 2000
    assert result["timed"] == 4 and result["p99Ms"] == 500
    assert metrics([dict(row, side="short")])["shortfallUsd"] == -2
