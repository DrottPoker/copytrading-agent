"""Protocol timing, matched stress paths, uncertainty and review decisions."""

import json
from copy import deepcopy
from decimal import Decimal as D

import pytest

from app.db.models import ResearchTrial
from app.services.decision_history import canonical
from app.services.ranking_study import WEEK
from app.services.research_diagnostics import arm, summarize, weekly
from app.services.research_replay import evaluate, weights
from app.services.research_review import GAP, SCENARIOS, TOTAL, intervals, review, stage
from app.services.research_trials import public

from .test_diversification_study import frozen as diversified
from .test_ranking_study import POOL, START, header
from .test_selection_study import frozen as screened
from .test_selection_study import trades


def schedule():
    return [
        {
            "start": START + i * WEEK,
            "end": START + (i + 1) * WEEK,
            "candidate": "0.02",
            "control": "0.01",
            "regime": "up" if i % 2 else "down",
            "closed": 9,
            "excluded": "0",
            "passive": "0.005",
            "contributions": {key: "0.002" for key in POOL[:10]},
            "controlContributions": {},
            "stress": {
                key: {
                    "candidate": "0.018",
                    "control": "0.01",
                    "drawdown": "0.02",
                    "low": "-0.01",
                    "high": "0.025",
                }
                for key in SCENARIOS
            },
        }
        for i in range(TOTAL)
    ]


def plan():
    return {
        "kind": "A",
        "trialNumber": 1,
        "lossBudgetUsd": "50",
        "capitalUsd": "1000",
        "primary": "frozen",
        "registered": START,
    }


def test_walk_forward_preserves_holdout_and_corrects_for_repeated_trials():
    data = schedule()
    for i in (0, GAP):
        data[i]["candidate"] = "-1"
    result = review(plan(), data)
    assert result["verdict"] == "engineering_review" and result["closed"] == 108
    assert stage(GAP) == "gap" and stage(GAP + 1) == "holdout"
    assert result["difference"] == result["holdoutDifference"] == D("0.01")
    assert result["intervals"]["2"]["low"] == D("0.01")
    assert result["lossesUsd"]["base"] == 20
    data[-1]["candidate"] = "-0.5"
    assert "failed_holdout" in review(plan(), data)["reasons"]
    data[-1]["start"] -= 1
    with pytest.raises(ValueError, match="overlapping"):
        review(plan(), data)
    with pytest.raises(ValueError):
        review(plan(), data[:-1])


def test_dependence_missing_risk_and_stress_prevent_advancement():
    data = schedule()
    for row in data:
        row.update(regime="up", closed=1, contributions={"one": "0.02"})
        row["stress"]["delay"]["candidate"] = "0"
    data[1].update(passive=None, excluded="0.5")
    result = review(dict(plan(), lossBudgetUsd="10"), data)
    assert result["verdict"] == "simplify"
    assert set(result["reasons"]) >= {
        "too_few_closed_lifecycles",
        "limited_market_regimes",
        "best_wallet_dependency",
        "delay_failed",
        "loss_budget_exceeded",
        "unmatched_passive_risk",
        "low_coverage",
    }
    sample = data[1:GAP]
    sample[2]["candidate"] = "-0.14"
    original = intervals(sample, worst=False, trials=1)
    adjusted = intervals(sample, worst=False, trials=4)
    for k in ("1", "2", "4"):
        assert adjusted[k]["low"] <= original[k]["low"] <= 0
        assert adjusted[k]["high"] >= original[k]["high"]


def test_replay_counts_source_closures_once_and_stresses_both_arms():
    row = evaluate(
        header(), lambda: trades(START), [{"marketVariance": "0.04", "variance": "0.01"}]
    )
    assert row["closed"] == 10
    assert row["passiveWeight"] == D("0.5")
    assert row["candidate"] == D("-0.06126")
    assert row["stress"]["doubleSlippage"]["candidate"] < row["candidate"]
    assert row["stress"]["doubleSlippage"]["control"] < row["control"]
    assert row["stress"]["delay"]["candidate"] != row["candidate"]
    assert row["p95ReceiptMs"] == 5009
    assert weights(diversified())[0][POOL[0]] < D("0.1")
    assert set(weights(screened())[0]) == set(POOL[10:20])
    bad = list(trades(START))
    bad[4]["marks"].clear()
    with pytest.raises(ValueError, match="benchmark"):
        evaluate(header(), lambda: iter(bad), [])


def test_running_view_never_discloses_interim_or_reserved_returns():
    state = {"history": schedule()[:-1], "index": TOTAL - 1, "sequence": 5, "due": 100}
    trial = ResearchTrial(status="running", protocol=plan(), progress=state, fingerprint="digest")
    view = public(trial)
    assert view["closed"] == 108 and view["stage"] == "holdout"
    assert "history" not in view and "candidate" not in str(view) and view["result"] is None
    trial.result = {"verdict": "incomplete", "reasons": [], "diagnostics": {"reserve": "hidden"}}
    assert public(trial)["result"] is None
    trial.status = "failed"
    assert "diagnostics" not in public(trial)["result"]


@pytest.mark.parametrize(
    ("make", "candidate", "control"),
    [(header, "top", "next"), (diversified, "capped", "equal"), (screened, "shrunk", "cost")],
)
def test_full_universe_matches_primary_without_charging_costs_twice(make, candidate, control):
    row = evaluate(make(), lambda: trades(START), [])
    data = summarize([json.loads(canonical(row))])
    assert POOL[0] not in str(data)
    tier = data["1000"]
    assert tier["eligible"] == tier["covered"] == 21
    assert tier["unselected"] == tier["unselectedCovered"] == 11
    assert tier["arms"][candidate]["net"] == row["candidate"]
    assert tier["arms"][control]["net"] == row["control"]
    if candidate == "top":
        assert tier["random"] == {"valid": 1000, "planned": 1000, "net": D("-0.020047906")}
    elif candidate == "capped":
        assert tier["arms"]["cashMatched"]["cash"] == tier["arms"]["capped"]["cash"] == D("0.15")
    else:
        assert data["250"]["screened"] == 10 and tier["screened"] == 20
        assert data["250"]["arms"]["shrunk"]["net"] != row["candidate"]
        assert tier["arms"]["score"]["net"] == D("-0.06126")
        assert data["10000"]["arms"]["cost"]["costUsd"] == D("4.2")


def test_missing_control_invalidates_seeded_reference_without_resampling():
    tape = list(trades(START))
    del tape[0]["wallets"][POOL[-1]]
    row = evaluate(header(), lambda: iter(tape), [])
    tier = summarize([row])["1000"]
    assert tier["unselectedCovered"] == 10 and tier["unselected"] == 11
    assert 0 < tier["random"]["valid"] < 1000 and tier["random"]["net"] is None
    assert tier["arms"]["top"]["net"] == row["candidate"]
    with pytest.raises(ValueError, match="Inconsistent diagnostic"):
        weekly(header(), trades(START), row["observations"])


def test_coverage_and_churn_are_separate_for_validation_and_holdout():
    observed = evaluate(header(), lambda: trades(START), [])["diagnostics"]
    rows = schedule()
    before = review(plan(), rows)
    for i, row in enumerate(rows):
        if i not in (0, GAP):
            row["diagnostics"] = deepcopy(observed)
    rows[1]["diagnostics"]["1000"]["arms"]["top"]["members"][0] = POOL[-1]
    del rows[2]["diagnostics"]["1000"]["arms"]["next"]["net"]
    result = review(plan(), rows)
    assert result["verdict"] == before["verdict"]
    validation = result["diagnostics"]["validation"]["1000"]["arms"]
    assert validation["top"]["transitions"] == 11 and validation["top"]["replacements"] == 1
    assert validation["next"]["complete"] == 11 and validation["next"]["net"] is None
    assert result["diagnostics"]["holdout"]["1000"]["arms"]["top"]["transitions"] == 3
    state = {"history": rows, "index": TOTAL - 1, "sequence": 5, "due": 100}
    trial = ResearchTrial(status="complete", protocol=plan(), progress=state, result=result)
    assert public(trial)["result"]["diagnostics"] == result["diagnostics"]
    assert POOL[0] not in str(public(trial))
    assert summarize([rows[0], rows[1]]) is None


def test_inactivity_and_signed_funding_require_a_complete_observation():
    details = {
        "known": {"issues": [], "return": D(0), "funding": D(0), "cost": D(0), "traded": 0},
        "paid": {
            "issues": [],
            "return": D("-0.01"),
            "funding": D("-0.01"),
            "cost": D(0),
            "traded": 1,
        },
        "unknown": {"issues": ["missing_wallet"]},
    }
    arm_data = arm(details, {"known": D("0.5"), "paid": D("0.5")}, D(1000))
    assert arm_data["inactive"] == 1 and arm_data["fundingUsd"] == -5
    assert arm_data["net"] == D("-0.005")
    assert "net" not in arm(details, {"unknown": D(1)}, D(1000))
    assert "net" not in arm(details, {}, D(1000))
