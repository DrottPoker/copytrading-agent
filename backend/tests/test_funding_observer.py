from dataclasses import replace
from datetime import UTC, datetime, timedelta

from app.services.paper_funding import observation_boundary
from app.services.paper_funding_observer import next_sample
from app.services.risk_quotes import parse_contexts

HOUR = datetime(2026, 12, 14, tzinfo=UTC)


def before(seconds):
    return HOUR - timedelta(seconds=seconds)


def test_sampling_schedule_skips_missed_ticks_and_rolls_over():
    at, boundary = next_sample(before(500), None)
    for seconds in (30, 22, 14, 6):
        assert (at, boundary) == (before(seconds), HOUR)
        at, boundary = next_sample(at, at)
    assert boundary == HOUR + timedelta(hours=1)
    assert at == boundary - timedelta(seconds=30)
    assert next_sample(before(11), None) == (before(11), HOUR)
    assert next_sample(before(10), before(28)) == (before(10), HOUR)
    assert next_sample(HOUR, before(6)) == (at, boundary)


def test_observation_requires_an_oracle_received_by_the_boundary():
    quote = parse_contexts(
        [{"universe": [{"name": "BTC"}]}, [{"oraclePx": "10"}]],
        dex="",
        dex_index=None,
        received_at=before(30),
        requested_at=before(30),
    )["BTC"]
    assert observation_boundary(quote) == HOUR
    assert observation_boundary(replace(quote, oracle=None)) is None
    assert observation_boundary(replace(quote, source_at=before(30.001))) is None
    assert observation_boundary(replace(quote, received_at=HOUR)) == HOUR
    late = replace(quote, source_at=before(1), received_at=before(-0.001))
    assert observation_boundary(late) is None
