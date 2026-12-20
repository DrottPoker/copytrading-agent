"""The registry of differences between paper and live copy trading."""

from datetime import date

import pytest

from app.services import copy_parity
from app.services.copy_parity import (
    PARITY_GAPS,
    PARITY_REVIEWED_ENGINE_VERSION,
    UNREVIEWED_ENGINE_GAP_KEY,
    current_parity_gaps,
    unacknowledged_parity_gaps,
)
from app.services.copy_policy import COPY_ENGINE_VERSION


def test_live_parity_was_reviewed_against_the_running_copy_engine() -> None:
    # Bumping COPY_ENGINE_VERSION means paper changed. Before this passes again,
    # check the change against live: add a PARITY_GAPS entry for every rule live
    # does not share, then set PARITY_REVIEWED_ENGINE_VERSION to the new version.
    assert PARITY_REVIEWED_ENGINE_VERSION == COPY_ENGINE_VERSION


def version_key(version: str) -> tuple[date, int]:
    day, separator, revision = version.partition(".")
    assert not separator or int(revision) >= 2
    return date.fromisoformat(day), int(revision) if separator else 1


def test_engine_revisions_sort_numerically_within_a_day() -> None:
    versions = ["2026-12-20", "2026-12-20.2", "2026-12-20.9", "2026-12-20.10", "2026-12-21"]
    assert sorted(reversed(versions), key=version_key) == versions


def test_every_gap_has_a_unique_key_and_an_explanation() -> None:
    keys = [gap.key for gap in PARITY_GAPS]

    assert len(keys) == len(set(keys))
    assert UNREVIEWED_ENGINE_GAP_KEY not in keys
    for gap in PARITY_GAPS:
        assert gap.title.strip()
        assert gap.detail.strip()
        assert version_key(gap.since_engine_version) <= version_key(COPY_ENGINE_VERSION)


def test_an_unreviewed_engine_version_is_a_gap_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(copy_parity, "PARITY_REVIEWED_ENGINE_VERSION", "2000-01-01")

    gaps = current_parity_gaps()

    assert gaps[: len(PARITY_GAPS)] == PARITY_GAPS
    assert gaps[-1].key == UNREVIEWED_ENGINE_GAP_KEY
    assert COPY_ENGINE_VERSION in gaps[-1].detail
    assert "2000-01-01" in gaps[-1].detail


def test_a_start_must_acknowledge_every_current_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(copy_parity, "PARITY_REVIEWED_ENGINE_VERSION", COPY_ENGINE_VERSION)
    keys = [gap.key for gap in PARITY_GAPS]

    assert unacknowledged_parity_gaps(keys) == []
    assert unacknowledged_parity_gaps([*keys, "retired_gap"]) == []
    assert unacknowledged_parity_gaps([]) == list(PARITY_GAPS)
