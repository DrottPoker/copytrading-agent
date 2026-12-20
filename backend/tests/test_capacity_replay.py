import json
from decimal import Decimal as D
from pathlib import Path

import pytest

from app.services.capacity_replay import Tape, compare

SYNTHETIC = Path(__file__).parent / "fixtures" / "capacity-synthetic.json"


def test_identical_tape_uses_independent_depth_and_never_reuses_an_exchange_tick():
    tape = Tape.model_validate_json(SYNTHETIC.read_bytes())
    report = compare(tape)
    assert report == compare(tape)
    small, medium, large, stress = report["tiers"]
    assert report["evidence"] == "synthetic"
    assert small["filled"] == D("2.5") and small["markedPnlUsd"] == D("-0.325")
    assert medium["exited"] == 10 and medium["timeToFlatMs"] == 0
    assert large["entryVwap"] == D("100.035") and large["exitVwap"] == D("99.9755")
    assert large["timeToFlatMs"] == 1000 and large["exitAttempts"] == 3
    assert large["marginUsd"] == D("666.9")
    assert stress["filled"] == 40 and stress["unfilledEntry"] == 60
    assert stress["exited"] == 22 and stress["residual"] == 18 and stress["timeToFlatMs"] is None
    limited = compare(tape, D(1000))
    assert limited["inputHash"] == report["inputHash"]
    assert limited["tiers"][-1]["filled"] == 10 and not limited["tiers"][-1]["residual"]


def test_short_and_liquidation_use_correct_sides_and_cannot_create_extra_depth():
    data = json.loads(SYNTHETIC.read_text())
    data["side"] = "short"
    data["leverage"] = "10"
    for row in data["observations"][1:]:
        row["mid"] = row["mark"] = "120"
        row["book"]["bids"] = [["119.95", "5"]]
        row["book"]["asks"] = [["120.01", "2"]]
    result = compare(Tape.model_validate(data))
    small = result["tiers"][0]
    assert small["entryVwap"] == D("99.98") and small["exitVwap"] == D("120.01")
    assert small["liquidationFills"] == 2
    assert small["markedPnlUsd"] == -small["marginUsd"] - small["feesUsd"]
    assert result["tiers"][-1]["residual"] == 6


@pytest.mark.parametrize(
    "problem", ["missing", "future", "stale", "crossed", "duplicate", "lot", "hour"]
)
def test_unusable_depth_is_never_replaced_by_synthetic_liquidity(problem):
    data = json.loads(SYNTHETIC.read_text())
    row = data["observations"][2]
    book = row["book"]
    if problem == "missing":
        del row["book"]
    elif problem == "future":
        book["received"] = "2026-01-01T00:00:02Z"
    elif problem == "stale":
        data["max_age_ms"] = 100
    elif problem == "crossed":
        data["observations"][0]["book"]["bids"][0][0] = "101"
    elif problem == "duplicate":
        book["bids"][0][1] = "9"
    elif problem == "lot":
        data["observations"][0]["book"]["bids"][0][1] = "0.00001"
    else:
        data["observations"][-1]["at"] = "2026-01-01T01:00:00Z"
    with pytest.raises(ValueError):
        Tape.model_validate(data)
